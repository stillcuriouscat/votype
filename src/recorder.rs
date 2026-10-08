//! Recorder (votype/recorder.py): one subprocess per Recording: pw-record, or arecord when PipeWire is not
//! installed, chosen at each Recording. Both finish the WAV header and exit 1 on SIGTERM.
//!
//! The recorder must never outlive the daemon: each child gets PR_SET_PDEATHSIG, so the kernel sends it SIGTERM
//! when the daemon dies, even by SIGKILL. PDEATHSIG fires when the *thread* that forked the child exits, so all
//! children are forked from one long-lived spawner thread.
//!
//! The recorder's stderr goes to an anonymous temporary file, read when the recorder fails to start or stops on
//! its own, so the failure is reported in the recorder's own words. A stop is normal only when the recorder
//! answers SIGTERM with exit code 1.
//!
//! start() returns, and the daemon says "recording", once the recorder has lived START_CHECK and captures the
//! microphone: the file holds more than the recorder's first buffer (PipeWire fills a stream's first buffer with
//! zeros). A recorder that delivers no audio within FIRST_AUDIO_TIMEOUT is still taken as recording.

use std::io::{Read, Seek, SeekFrom};
use std::os::unix::process::CommandExt;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc;
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use crate::tempfile::temporary_file;
use crate::error::Error;
use crate::py::{self, OsError};
use crate::subprocess;

const PW_RECORD_ARGV: [&str; 4] = ["pw-record", "--format=s16", "--rate=16000", "--channels=1"];
const ARECORD_ARGV: [&str; 9] = ["arecord", "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "wav"];
/// A recorder that cannot open the microphone exits within this time.
const START_CHECK: Duration = Duration::from_millis(300);
/// The longest wait for the microphone's audio; below the clients' 5 s reply timeout.
const FIRST_AUDIO_TIMEOUT: Duration = Duration::from_secs(2);
const START_POLL: Duration = Duration::from_millis(10);
/// A WAV header with no audio: what pw-record and arecord write first.
pub const WAV_HEADER_BYTES: u64 = 44;
const STOP_TIMEOUT: Duration = Duration::from_secs(3);
/// After SIGTERM: pw-record 1.0.5 silently, arecord 1.2.9 too (measured 2026-10-05).
const STOPPED_RETURNCODE: i32 = 1;
const STDERR_LIMIT: u64 = 500;

/// The recorder could not start, or it stopped on its own while recording (Python's RecorderError).
#[derive(Debug)]
pub struct RecorderError(pub String);

/// shutil.which: the first PATH entry holding an executable file of that name.
fn which(name: &str) -> bool {
    let path = std::env::var("PATH").unwrap_or_else(|_| "/bin:/usr/bin".to_string());
    if path.is_empty() {
        return false;
    }
    path.split(':').any(|dir| {
        let candidate = if dir.is_empty() { name.to_string() } else { format!("{dir}/{name}") };
        let Ok(c) = std::ffi::CString::new(candidate.clone()) else { return false };
        // SAFETY: access() with a valid NUL-terminated path.
        let executable = unsafe { libc::access(c.as_ptr(), libc::X_OK) } == 0;
        executable && !std::path::Path::new(&candidate).is_dir()
    })
}

/// The argv of the first recorder on PATH: pw-record, else arecord.
fn installed_recorder() -> Result<Vec<&'static str>, RecorderError> {
    for argv in [&PW_RECORD_ARGV[..], &ARECORD_ARGV[..]] {
        if which(argv[0]) {
            return Ok(argv.to_vec());
        }
    }
    Err(RecorderError(
        "no recorder installed: neither pw-record (PipeWire) nor arecord (ALSA) is on PATH".to_string()))
}

/// The last STDERR_LIMIT bytes the recorder wrote (its final error), or a placeholder.
fn stderr_tail(stderr: &mut std::fs::File) -> String {
    let size = stderr.seek(SeekFrom::End(0)).unwrap_or(0);
    let _ = stderr.seek(SeekFrom::Start(size.saturating_sub(STDERR_LIMIT)));
    let mut bytes = Vec::new();
    let _ = stderr.read_to_end(&mut bytes);
    let text = String::from_utf8_lossy(&bytes);
    let text = py::strip(&text);
    if text.is_empty() { "no error output".to_string() } else { text.to_string() }
}

/// The Recording file's size; 0 before the recorder made it.
fn size(output: &str) -> Result<u64, Error> {
    match std::fs::metadata(output) {
        Ok(meta) => Ok(meta.len()),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(0),
        Err(err) => Err(Error::Os(OsError::from_io(&err, Some(output)))),
    }
}

type SpawnJob = (Vec<String>, std::fs::File, mpsc::Sender<std::io::Result<Child>>);

/// The thread that forks every recorder; it lives as long as the process.
fn spawner() -> &'static Mutex<mpsc::Sender<SpawnJob>> {
    static SPAWNER: OnceLock<Mutex<mpsc::Sender<SpawnJob>>> = OnceLock::new();
    SPAWNER.get_or_init(|| {
        let (jobs, receiver) = mpsc::channel::<SpawnJob>();
        std::thread::Builder::new()
            .name("recorder-spawner".to_string())
            .spawn(move || {
                for (argv, stderr, done) in receiver {
                    let _ = done.send(spawn(&argv, stderr));
                }
            })
            .expect("a thread starts");
        Mutex::new(jobs)
    })
}

fn spawn(argv: &[String], stderr: std::fs::File) -> std::io::Result<Child> {
    // SAFETY: getpid is async-signal-safe and runs before the fork.
    let parent = unsafe { libc::getpid() };
    let mut command = Command::new(&argv[0]);
    command.args(&argv[1..]).stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::from(stderr));
    // SAFETY: only async-signal-safe calls (prctl, getppid, _exit) between fork and exec.
    unsafe {
        command.pre_exec(move || {
            libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGTERM);
            if libc::getppid() != parent {
                libc::_exit(1); // the parent died before prctl took effect
            }
            Ok(())
        });
    }
    command.spawn()
}

pub struct ActiveRecording {
    child: Child,
    name: String,
    stderr: std::fs::File,
}

impl ActiveRecording {
    pub fn pid(&self) -> u32 {
        self.child.id()
    }

    /// SIGTERM (the recorder then finalizes the WAV header), SIGKILL if it does not exit within STOP_TIMEOUT.
    ///
    /// Fails unless the recorder exits with STOPPED_RETURNCODE after SIGTERM: it had already exited, exited with an
    /// error as it was stopped, or had to be killed.
    pub fn stop(mut self) -> Result<(), RecorderError> {
        let mut returncode = self.child.try_wait().ok().flatten().map(subprocess::returncode);
        if returncode.is_none() {
            // SAFETY: kill on the child's pid, which is not reaped yet.
            unsafe { libc::kill(self.child.id() as libc::pid_t, libc::SIGTERM) };
            match subprocess::wait_timeout(&mut self.child, STOP_TIMEOUT) {
                Some(code) if code == STOPPED_RETURNCODE => return Ok(()),
                Some(code) => returncode = Some(code),
                None => {
                    let _ = self.child.kill();
                    let _ = self.child.wait();
                    return Err(RecorderError(format!(
                        "{} did not stop within {} s of SIGTERM and was killed: {}",
                        self.name, py::format_g(STOP_TIMEOUT.as_secs_f64()), stderr_tail(&mut self.stderr))));
                }
            }
        }
        Err(RecorderError(format!("{} stopped while recording (exit code {}): {}", self.name,
                                  returncode.unwrap_or(0), stderr_tail(&mut self.stderr))))
    }
}

/// Starts the installed recorder of the moment with the output path as its last argument.
pub struct SubprocessRecorder;

pub enum StartError {
    Recorder(RecorderError),
    /// An error Python does not catch as a RecorderError (the stderr file cannot be made, ...).
    Other(Error),
}

impl SubprocessRecorder {
    pub fn new() -> SubprocessRecorder {
        spawner();
        SubprocessRecorder
    }

    pub fn start(&self, output: &str) -> Result<ActiveRecording, StartError> {
        let mut argv: Vec<String> = installed_recorder().map_err(StartError::Recorder)?
            .into_iter().map(String::from).collect();
        argv.push(output.to_string());
        let mut stderr = temporary_file().map_err(StartError::Other)?;
        let child_stderr = stderr.try_clone().map_err(|err| StartError::Other(Error::Os(OsError::from_io(&err, None))))?;
        let (done, result) = mpsc::channel();
        spawner().lock().expect("spawner").send((argv.clone(), child_stderr, done)).expect("the spawner runs");
        let mut child = match result.recv().expect("the spawner answers") {
            Ok(child) => child,
            Err(err) if err.raw_os_error() == Some(libc::ENOENT) => {
                return Err(StartError::Recorder(RecorderError(format!("recorder not found: {}", argv[0]))));
            }
            Err(err) => {
                return Err(StartError::Recorder(RecorderError(format!(
                    "recorder could not start: {}", subprocess::spawn_error(&err, &argv[0])))));
            }
        };
        let started = Instant::now();
        let mut first_buffer_end: Option<u64> = None; // the file's size once the recorder's first buffer is in it
        let returncode = loop {
            if let Some(code) = subprocess::wait_timeout(&mut child, START_POLL) {
                break code;
            }
            let size = match size(output) {
                Ok(size) => size,
                Err(err) => return Err(StartError::Other(err)), // as in Python, the recorder is left running
            };
            if first_buffer_end.is_none() && size > WAV_HEADER_BYTES {
                first_buffer_end = Some(size);
            }
            let waited = started.elapsed();
            let captures = first_buffer_end.is_some_and(|end| size > end);
            if (captures && waited >= START_CHECK) || waited >= FIRST_AUDIO_TIMEOUT {
                return Ok(ActiveRecording { child, name: argv[0].clone(), stderr });
            }
        };
        Err(StartError::Recorder(RecorderError(format!("{} exited with code {returncode}: {}", argv[0],
                                                       stderr_tail(&mut stderr)))))
    }
}
