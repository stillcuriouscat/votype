//! subprocess.run as the Python package uses it: optional input, captured or redirected output, a timeout after
//! which the child is killed (SIGKILL) and waited for, and Popen's returncode (negative: killed by that signal).

use std::io::{Read, Write};
use std::os::fd::AsRawFd;
use std::process::{Child, Command, ExitStatus, Stdio};
use std::time::{Duration, Instant};

use crate::py::OsError;

pub enum Input<'a> {
    /// The parent's stdin (no `stdin=`/`input=` given).
    Inherit,
    Null,
    /// `input=`: written to a pipe, which is then closed.
    Bytes(&'a [u8]),
}

pub enum Output {
    Null,
    Capture,
    File(std::fs::File),
}

pub struct Completed {
    pub returncode: i32,
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
}

pub enum RunError {
    /// Popen failed: the program is missing (ENOENT), not executable, ...
    Spawn(std::io::Error),
    /// subprocess.TimeoutExpired: the child was killed and waited for.
    Timeout,
}

/// Popen.returncode: the exit code, or -N when signal N ended the child.
pub fn returncode(status: ExitStatus) -> i32 {
    use std::os::unix::process::ExitStatusExt;
    status.code().unwrap_or_else(|| -status.signal().unwrap_or(0))
}

/// The OSError Popen raises when the program cannot be run: "[Errno 2] No such file or directory: 'xclip'".
pub fn spawn_error(err: &std::io::Error, program: &str) -> OsError {
    OsError::from_io(err, Some(program))
}

fn stdio(output: Output) -> Stdio {
    match output {
        Output::Null => Stdio::null(),
        Output::Capture => Stdio::piped(),
        Output::File(file) => Stdio::from(file),
    }
}

/// Start `command` with these streams.
pub fn spawn(command: &mut Command, input: &Input, stdout: Output, stderr: Output) -> std::io::Result<Child> {
    command.stdin(match input {
        Input::Inherit => Stdio::inherit(),
        Input::Null => Stdio::null(),
        Input::Bytes(_) => Stdio::piped(),
    });
    command.stdout(stdio(stdout)).stderr(stdio(stderr)).spawn()
}

/// subprocess.run(argv, ...): run to its end (or the timeout) and collect the captured output.
pub fn run(argv: &[&str], input: Input, stdout: Output, stderr: Output, timeout: Option<Duration>)
           -> Result<Completed, RunError> {
    let mut command = Command::new(argv[0]);
    command.args(&argv[1..]);
    let child = spawn(&mut command, &input, stdout, stderr).map_err(RunError::Spawn)?;
    communicate(child, &input, timeout)
}

/// Popen.communicate(input, timeout) then the exit status; on the timeout the child is killed and waited for.
pub fn communicate(mut child: Child, input: &Input, timeout: Option<Duration>) -> Result<Completed, RunError> {
    let deadline = timeout.map(|t| Instant::now() + t);
    let file = |fd: std::os::fd::OwnedFd| std::fs::File::from(fd);
    let mut stdin = child.stdin.take().map(|s| file(s.into()));
    let mut stdout = child.stdout.take().map(|s| file(s.into()));
    let mut stderr = child.stderr.take().map(|s| file(s.into()));
    let mut pending: &[u8] = if let Input::Bytes(bytes) = input { bytes } else { &[] };
    if pending.is_empty() {
        stdin = None; // closed at once
    }
    let (mut out, mut err) = (Vec::new(), Vec::new());
    for fd in [stdin.as_ref().map(|s| s.as_raw_fd()), stdout.as_ref().map(|s| s.as_raw_fd()),
               stderr.as_ref().map(|s| s.as_raw_fd())].into_iter().flatten() {
        // SAFETY: fcntl on a descriptor this function owns.
        unsafe {
            let flags = libc::fcntl(fd, libc::F_GETFL);
            libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK);
        }
    }
    while stdin.is_some() || stdout.is_some() || stderr.is_some() {
        let wait_ms = match deadline {
            None => -1,
            Some(deadline) => {
                let left = deadline.saturating_duration_since(Instant::now());
                if left.is_zero() {
                    return Err(kill(child));
                }
                left.as_millis().clamp(1, i32::MAX as u128) as i32
            }
        };
        let mut fds = Vec::new();
        if let Some(s) = &stdin {
            fds.push(libc::pollfd { fd: s.as_raw_fd(), events: libc::POLLOUT, revents: 0 });
        }
        if let Some(s) = &stdout {
            fds.push(libc::pollfd { fd: s.as_raw_fd(), events: libc::POLLIN, revents: 0 });
        }
        if let Some(s) = &stderr {
            fds.push(libc::pollfd { fd: s.as_raw_fd(), events: libc::POLLIN, revents: 0 });
        }
        // SAFETY: fds is a valid array of pollfd for its length.
        let ready = unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as libc::nfds_t, wait_ms) };
        if ready <= 0 {
            continue; // timeout (checked above) or EINTR
        }
        let ready_fd = |fd: i32| fds.iter().any(|p| p.fd == fd && p.revents != 0);
        if let Some(s) = stdin.as_mut().filter(|s| ready_fd(s.as_raw_fd())) {
            match s.write(pending) {
                Ok(n) => pending = &pending[n..],
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock || e.kind() == std::io::ErrorKind::Interrupted => {}
                Err(_) => pending = &[], // EPIPE: the child does not read its input (ignored, as Python does)
            }
            if pending.is_empty() {
                stdin = None;
            }
        }
        for (pipe, buffer) in [(&mut stdout, &mut out), (&mut stderr, &mut err)] {
            if let Some(s) = pipe.as_mut().filter(|s| ready_fd(s.as_raw_fd())) {
                let mut chunk = [0u8; 32768];
                match s.read(&mut chunk) {
                    Ok(0) => *pipe = None,
                    Ok(n) => buffer.extend_from_slice(&chunk[..n]),
                    Err(e) if e.kind() == std::io::ErrorKind::WouldBlock || e.kind() == std::io::ErrorKind::Interrupted => {}
                    Err(_) => *pipe = None,
                }
            }
        }
    }
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) => {}
            Err(_) => return Err(kill(child)),
        }
        if deadline.is_some_and(|d| Instant::now() >= d) {
            return Err(kill(child));
        }
        std::thread::sleep(Duration::from_millis(2));
    };
    Ok(Completed { returncode: returncode(status), stdout: out, stderr: err })
}

fn kill(mut child: Child) -> RunError {
    let _ = child.kill();
    let _ = child.wait();
    RunError::Timeout
}

/// Popen.wait(timeout): the returncode, or None when the child still runs after `timeout`.
pub fn wait_timeout(child: &mut Child, timeout: Duration) -> Option<i32> {
    let deadline = Instant::now() + timeout;
    let mut pause = Duration::from_micros(500);
    loop {
        if let Ok(Some(status)) = child.try_wait() {
            return Some(returncode(status));
        }
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return None;
        }
        std::thread::sleep(pause.min(left));
        pause = (pause * 2).min(Duration::from_millis(50));
    }
}

/// str(subprocess.TimeoutExpired): "Command '['gsettings', 'get', ...]' timed out after 10 seconds".
pub fn timeout_text(argv: &[&str], seconds: &str) -> String {
    let items: Vec<String> = argv.iter().map(|a| crate::py::repr(a)).collect();
    format!("Command '[{}]' timed out after {seconds} seconds", items.join(", "))
}

