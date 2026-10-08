//! The daemon (votype/daemon.py): single instance, hotkey toggle state machine, Recording state in memory only.
//!
//! Single instance: the daemon binds an abstract Unix socket "\0votype-" + the first 16 hex characters of
//! sha256(realpath(root)). A second daemon on the same root fails to bind; the kernel drops the name the moment the
//! daemon dies (even by SIGKILL). A client sends one JSON line {"command": X} and reads one JSON line back.

use std::io::{Read, Write};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::net::{UnixListener, UnixStream};
use std::os::unix::process::CommandExt;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicI32, Ordering};
use std::sync::{mpsc, Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use crate::config::{self, ConfigRoot};
use crate::desktop::{NotifySendNotifier, XdotoolTyper};
use crate::error::Error;
use crate::logging;
use crate::py::{self, OsError};
use crate::recorder::{ActiveRecording, StartError, SubprocessRecorder, WAV_HEADER_BYTES};
use crate::reporting::{self, Reporter};
use crate::subprocess::{self, Input, Output, RunError};
use crate::{pipeline, pyjson, recordings, settings};

const LOGGER: &str = "votype.daemon";
const SOCKET_PREFIX: &str = "votype-";
const SOCKET_HASH_CHARS: usize = 16;
pub const CLIENT_TIMEOUT_S: f64 = 5.0;
/// `votype kill` waits this long for the daemon to exit after SIGTERM.
const KILL_TIMEOUT_S: f64 = 5.0;
const KILL_POLL: Duration = Duration::from_millis(50);
const MAX_REQUEST_BYTES: usize = 4096;
const ACCEPT_POLL_MS: i32 = 200;
const MAX_RECORDING_BYTES: u64 = 10 * 1024 * 1024 * 1024;
pub const SYSTEMD_UNIT: &str = "votype";
const SYSTEMD_SERVICE: &str = "votype.service";
/// The old version's toggle waited as long for its daemon.
const DAEMON_START_TIMEOUT_S: f64 = 30.0;
const DAEMON_START_POLL: Duration = Duration::from_millis(200);
const DAEMON_LOG_NAME: &str = "daemon.log";
/// The ConnectionError send_command raises when the daemon hangs up without a reply.
const CLOSED_WITHOUT_REPLY: &str = "daemon closed the connection without a reply";

fn client_timeout() -> Duration {
    Duration::from_secs_f64(CLIENT_TIMEOUT_S)
}

fn io_error(err: &std::io::Error) -> Error {
    Error::Os(OsError::from_io(err, None))
}

fn last_os_error() -> Error {
    io_error(&std::io::Error::last_os_error())
}

// --- socket ---------------------------------------------------------------------------------------------------

/// The abstract socket name, without its leading NUL.
pub fn socket_name(root: &str) -> Result<String, Error> {
    let real = py::realpath(root)?;
    let digest: String = Sha256::digest(real.as_bytes()).iter().map(|b| format!("{b:02x}")).collect();
    Ok(format!("{SOCKET_PREFIX}{}", &digest[..SOCKET_HASH_CHARS]))
}

pub fn printable_socket_name(root: &str) -> Result<String, Error> {
    Ok(format!("@{}", socket_name(root)?))
}

fn socket_address(name: &str) -> (libc::sockaddr_un, libc::socklen_t) {
    // SAFETY: sockaddr_un is plain data; all zeros is a valid value.
    let mut address: libc::sockaddr_un = unsafe { std::mem::zeroed() };
    address.sun_family = libc::AF_UNIX as libc::sa_family_t;
    for (slot, byte) in address.sun_path[1..].iter_mut().zip(name.as_bytes()) {
        *slot = *byte as libc::c_char;
    }
    let length = (std::mem::size_of::<libc::sa_family_t>() + 1 + name.len()) as libc::socklen_t;
    (address, length)
}

fn new_socket(nonblocking: bool) -> Result<OwnedFd, Error> {
    let flags = libc::SOCK_STREAM | libc::SOCK_CLOEXEC | if nonblocking { libc::SOCK_NONBLOCK } else { 0 };
    // SAFETY: socket() returns a fresh descriptor or -1.
    let fd = unsafe { libc::socket(libc::AF_UNIX, flags, 0) };
    if fd < 0 {
        return Err(last_os_error());
    }
    // SAFETY: fd is a fresh descriptor this function owns.
    Ok(unsafe { OwnedFd::from_raw_fd(fd) })
}

/// What a client connect found: no daemon (ECONNREFUSED / ENOENT), or another OSError.
fn connect_error(root: &str, err: std::io::Error) -> Error {
    match err.raw_os_error() {
        Some(libc::ECONNREFUSED) | Some(libc::ENOENT) => Error::DaemonNotRunning(format!(
            "daemon not running for config root {root} (start it with `votype daemon`)")),
        _ => io_error(&err),
    }
}

/// socket.connect; with a timeout set (`nonblocking`) a full listen queue fails at once (EAGAIN) as in Python.
fn connect(root: &str, nonblocking: bool) -> Result<UnixStream, Error> {
    let name = socket_name(root)?;
    let fd = new_socket(nonblocking)?;
    let (address, length) = socket_address(&name);
    // SAFETY: connect with a valid address of `length` bytes.
    let status = unsafe { libc::connect(fd.as_raw_fd(), (&address as *const libc::sockaddr_un).cast(), length) };
    if status != 0 {
        return Err(connect_error(root, std::io::Error::last_os_error()));
    }
    let stream = UnixStream::from(fd);
    stream.set_nonblocking(false).map_err(|err| io_error(&err))?;
    Ok(stream)
}

/// The first line received (at most about MAX_REQUEST_BYTES); None when the peer hung up without a byte.
fn read_line(stream: &mut UnixStream) -> std::io::Result<Option<Vec<u8>>> {
    let mut data = Vec::new();
    while !data.contains(&b'\n') && data.len() < MAX_REQUEST_BYTES {
        let mut chunk = [0u8; MAX_REQUEST_BYTES];
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => data.extend_from_slice(&chunk[..n]),
            Err(err) if err.kind() == std::io::ErrorKind::Interrupted => {}
            Err(err) => return Err(err),
        }
    }
    if data.is_empty() {
        return Ok(None);
    }
    Ok(Some(data.split(|b| *b == b'\n').next().unwrap_or_default().to_vec()))
}

fn is_timeout(err: &std::io::Error) -> bool {
    matches!(err.kind(), std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut)
}

/// (pid, uid) of the process at the other end of a connected Unix socket.
fn peer_credentials(stream: &UnixStream) -> Result<(i32, u32), Error> {
    // SAFETY: getsockopt SO_PEERCRED into a ucred of the given size.
    unsafe {
        let mut credentials: libc::ucred = std::mem::zeroed();
        let mut size = std::mem::size_of::<libc::ucred>() as libc::socklen_t;
        let status = libc::getsockopt(stream.as_raw_fd(), libc::SOL_SOCKET, libc::SO_PEERCRED,
                                      (&mut credentials as *mut libc::ucred).cast(), &mut size);
        if status != 0 {
            return Err(last_os_error());
        }
        Ok((credentials.pid, credentials.uid))
    }
}

fn getuid() -> u32 {
    // SAFETY: getuid never fails.
    unsafe { libc::getuid() }
}

fn getpid() -> i32 {
    // SAFETY: getpid never fails.
    unsafe { libc::getpid() }
}

/// The process holding the daemon socket a client is connected to: this user's, never this process.
fn hung_daemon_pid(stream: &UnixStream) -> Option<i32> {
    let (pid, uid) = peer_credentials(stream).ok()?;
    (uid == getuid() && pid > 0 && pid != getpid()).then_some(pid)
}

/// Send one command to the daemon for this root and return its reply.
pub fn send_command(root: &str, command: &str) -> Result<Value, Error> {
    send_command_or_hung(root, command).map_err(|(err, _pid)| err)
}

/// send_command; a DaemonNotResponding comes with the PID of the process holding the socket, if it is this
/// user's and not us.
pub fn send_command_or_hung(root: &str, command: &str) -> Result<Value, (Error, Option<i32>)> {
    let mut client = connect(root, true).map_err(|err| (err, None))?;
    let io = |err: std::io::Error| (io_error(&err), None);
    client.set_read_timeout(Some(client_timeout())).map_err(io)?;
    client.set_write_timeout(Some(client_timeout())).map_err(io)?;
    let not_responding = |client: &UnixStream| {
        (Error::DaemonNotResponding(format!(
            "daemon for config root {root} is not responding (no reply within {} s)", py::format_g(CLIENT_TIMEOUT_S))),
         hung_daemon_pid(client))
    };
    let request = format!("{}\n", pyjson::dumps(&json!({"command": command})));
    if let Err(err) = client.write_all(request.as_bytes()) {
        return Err(if is_timeout(&err) { not_responding(&client) } else { io(err) });
    }
    let reply = match read_line(&mut client) {
        Ok(reply) => reply,
        Err(err) if is_timeout(&err) => return Err(not_responding(&client)),
        Err(err) => return Err(io(err)),
    };
    let reply = reply.filter(|line| !line.is_empty())
        .ok_or_else(|| (Error::Os(OsError::plain(CLOSED_WITHOUT_REPLY)), None))?;
    crate::pyjson::loads(&reply).ok_or_else(|| (Error::value("Expecting value: line 1 column 1 (char 0)"), None))
}

/// Python's ConnectionError: refused, reset, broken pipe, aborted, or the daemon hung up without a reply.
fn is_connection_error(err: &Error) -> bool {
    match err {
        Error::Os(os) => match os.errno {
            Some(errno) => [libc::EPIPE, libc::ESHUTDOWN, libc::ECONNABORTED, libc::ECONNREFUSED, libc::ECONNRESET]
                .contains(&errno),
            None => os.message == CLOSED_WITHOUT_REPLY,
        },
        _ => false,
    }
}

/// PID of the daemon holding this root's socket, from the kernel (SO_PEERCRED): a hung daemon is found too.
pub fn daemon_pid(root: &str) -> Result<i32, Error> {
    let client = connect(root, false)?;
    let (pid, uid) = peer_credentials(&client)?;
    if uid != getuid() {
        return Err(Error::Os(OsError::plain(format!(
            "the socket of config root {root} belongs to another user (uid {uid})"))));
    }
    Ok(pid)
}

/// The single-instance socket for this root could not be claimed.
pub enum BindError {
    AlreadyRunning(String),
    Other(Error),
}

/// Claim the single-instance socket for this root.
pub fn bind_socket(root: &str) -> Result<UnixListener, BindError> {
    let name = socket_name(root).map_err(BindError::Other)?;
    let fd = new_socket(false).map_err(BindError::Other)?;
    let (address, length) = socket_address(&name);
    // SAFETY: bind and listen on a descriptor this function owns, with a valid address.
    unsafe {
        if libc::bind(fd.as_raw_fd(), (&address as *const libc::sockaddr_un).cast(), length) != 0 {
            let err = std::io::Error::last_os_error();
            if err.raw_os_error() == Some(libc::EADDRINUSE) {
                return Err(BindError::AlreadyRunning(format!(
                    "a daemon is already running for config root {root} (@{name})")));
            }
            return Err(BindError::Other(io_error(&err)));
        }
        if libc::listen(fd.as_raw_fd(), 128) != 0 {
            return Err(BindError::Other(last_os_error()));
        }
    }
    Ok(UnixListener::from(fd))
}

/// SIGTERM the daemon and wait until its socket is free; DaemonNotResponding if it outlives KILL_TIMEOUT_S.
pub fn terminate(root: &str, pid: i32) -> Result<(), Error> {
    // SAFETY: kill with a pid and a signal number.
    if unsafe { libc::kill(pid, libc::SIGTERM) } != 0 {
        let err = std::io::Error::last_os_error();
        if err.raw_os_error() == Some(libc::ESRCH) {
            return Ok(());
        }
        return Err(io_error(&err));
    }
    let deadline = Instant::now() + Duration::from_secs_f64(KILL_TIMEOUT_S);
    while Instant::now() < deadline {
        match bind_socket(root) {
            Ok(_listener) => return Ok(()),
            Err(BindError::AlreadyRunning(_)) => std::thread::sleep(KILL_POLL),
            Err(BindError::Other(err)) => return Err(err),
        }
    }
    Err(Error::DaemonNotResponding(format!(
        "daemon (PID {pid}) for config root {root} did not stop within {} s of SIGTERM", py::format_g(KILL_TIMEOUT_S))))
}

// --- systemd and starting a daemon (the hotkey with no daemon, or a hung one) ---------------------------------
//
// The installed package's votype.service runs `votype daemon` on the default root. A running (or hung) daemon is
// systemd's when its process is in votype.service's cgroup; then `votype kill` stops the unit first and a hung one
// is restarted through the unit. With no daemon running, systemd starts the daemon when the root is the default
// root and votype.service is installed. Otherwise the hotkey runs `votype --root ROOT daemon` itself.

/// Whether the process runs in votype.service's cgroup: a /proc/PID/cgroup line whose path ends in the unit.
pub fn managed_by_systemd(pid: i32) -> bool {
    let Ok(bytes) = std::fs::read(format!("/proc/{pid}/cgroup")) else { return false };
    let text = String::from_utf8_lossy(&bytes);
    splitlines(&text).into_iter().any(|line| {
        let path = line.splitn(3, ':').last().unwrap_or("");
        path.rsplit('/').next() == Some(SYSTEMD_SERVICE)
    })
}

/// str.splitlines().
fn splitlines(text: &str) -> Vec<&str> {
    let is_break = |c: char| matches!(c, '\n' | '\r' | '\u{b}' | '\u{c}' | '\u{1c}' | '\u{1d}' | '\u{1e}' | '\u{85}'
        | '\u{2028}' | '\u{2029}');
    let mut lines = Vec::new();
    let mut rest = text;
    while let Some(at) = rest.find(is_break) {
        lines.push(&rest[..at]);
        let after = &rest[at..];
        let skip = if after.starts_with("\r\n") { 2 } else { after.chars().next().map_or(1, char::len_utf8) };
        rest = &after[skip..];
    }
    if !rest.is_empty() {
        lines.push(rest);
    }
    lines
}

fn realpath_text(path: &str) -> String {
    py::realpath(path).unwrap_or_else(|_| py::abspath(path))
}

/// Whether systemd starts this root's daemon: the default root, and votype.service is installed.
pub fn systemd_starts(root: &ConfigRoot) -> Result<bool, Error> {
    let default = py::expanduser(config::DEFAULT_CONFIG_ROOT)
        .map_err(|err| Error::unexpected("RuntimeError", err.to_string()))?;
    if realpath_text(&root.path) != realpath_text(&default) {
        return Ok(false);
    }
    let found = subprocess::run(&["systemctl", "--user", "cat", SYSTEMD_SERVICE], Input::Null, Output::Capture,
                                Output::Capture, Some(client_timeout()));
    Ok(matches!(found, Ok(done) if done.returncode == 0))
}

/// The command line this build runs to start its own daemon: this executable.
fn own_executable() -> String {
    std::env::current_exe().map(|p| p.to_string_lossy().into_owned()).unwrap_or_else(|_| "votype".to_string())
}

/// How to start the daemon for this root: the systemd user unit when systemd starts it, `votype daemon` on the
/// root otherwise.
fn start_command(root: &ConfigRoot) -> Result<Vec<String>, Error> {
    if systemd_starts(root)? {
        return Ok(["systemctl", "--user", "start", SYSTEMD_UNIT].map(String::from).to_vec());
    }
    Ok(vec![own_executable(), "--root".to_string(), py::path_str(&root.path), "daemon".to_string()])
}

/// A daemon started in the background exited or did not answer in time.
pub struct DaemonStartFailed(pub String);

pub enum StartFailure {
    Failed(DaemonStartFailed),
    Other(Error),
}

impl From<Error> for StartFailure {
    fn from(err: Error) -> StartFailure {
        StartFailure::Other(err)
    }
}

/// subprocess.run(argv, stdin=DEVNULL, capture_output=True, timeout=5, check=False), whose failures (the
/// program missing, the timeout) Python lets through.
fn run_systemctl(argv: &[&str]) -> Result<(), Error> {
    match subprocess::run(argv, Input::Null, Output::Capture, Output::Capture, Some(client_timeout())) {
        Ok(_) => Ok(()),
        Err(RunError::Spawn(err)) => Err(Error::Os(subprocess::spawn_error(&err, argv[0]))),
        Err(RunError::Timeout) => Err(Error::unexpected(
            "subprocess.TimeoutExpired", subprocess::timeout_text(argv, &py::float_repr(CLIENT_TIMEOUT_S)))),
    }
}

/// Replace a daemon that does not answer (it is broken) and wait until the new one answers.
pub fn restart_in_background(root: &ConfigRoot, hung_pid: Option<i32>) -> Result<(), StartFailure> {
    if hung_pid.is_some_and(managed_by_systemd) {
        // a hung daemon may never finish a SIGTERM shutdown (systemd would wait TimeoutStopSec, 90 s)
        run_systemctl(&["systemctl", "--user", "kill", "--signal=SIGKILL", SYSTEMD_UNIT])?;
        let restart = ["systemctl", "--user", "restart", SYSTEMD_UNIT].map(String::from).to_vec();
        return start_in_background(root, Some(restart));
    }
    let Some(hung_pid) = hung_pid else {
        return Err(StartFailure::Failed(DaemonStartFailed(
            "cannot tell which process holds the daemon socket; stop it by hand".to_string())));
    };
    // SAFETY: kill with a pid and a signal number.
    if unsafe { libc::kill(hung_pid, libc::SIGKILL) } != 0 {
        let err = std::io::Error::last_os_error();
        if err.raw_os_error() != Some(libc::ESRCH) {
            return Err(io_error(&err).into());
        }
    }
    let deadline = Instant::now() + client_timeout();
    while Instant::now() < deadline {
        // the kernel frees the socket name as the process dies
        match send_command(&root.path, "status") {
            Err(Error::DaemonNotRunning(_)) => return start_in_background(root, None),
            Err(Error::DaemonNotResponding(_)) | Err(Error::Os(_)) => {}
            Ok(_) => {}
            Err(other) => return Err(other.into()),
        }
        std::thread::sleep(DAEMON_START_POLL);
    }
    Err(StartFailure::Failed(DaemonStartFailed(format!(
        "process {hung_pid} still holds the daemon socket after SIGKILL"))))
}

/// Start the daemon for this root, detached, and wait until it answers. Its output goes to <root>/daemon.log (a
/// systemd unit logs to the journal instead).
pub fn start_in_background(root: &ConfigRoot, argv: Option<Vec<String>>) -> Result<(), StartFailure> {
    let argv = match argv {
        Some(argv) => argv,
        None => start_command(root)?,
    };
    let log_path = config::join(&root.path, DAEMON_LOG_NAME);
    let mut place =
        if argv[0] == "systemctl" { format!("`journalctl --user -u {SYSTEMD_UNIT}`") } else { log_path.clone() };
    let output = py::mkdir_parents(&root.path).and_then(|()| {
        std::fs::OpenOptions::new().append(true).create(true).open(&log_path)
            .map_err(|err| OsError::from_io(&err, Some(&log_path)))
    });
    let (stdout, stderr) = match output {
        Ok(file) => match file.try_clone() {
            Ok(copy) => (Stdio::from(file), Stdio::from(copy)),
            Err(err) => return Err(io_error(&err).into()),
        },
        Err(err) => {
            place = format!("no log: {log_path}: {}", reporting::strerror_or_text(&err));
            (Stdio::null(), Stdio::null())
        }
    };
    let mut command = Command::new(&argv[0]);
    command.args(&argv[1..]).stdin(Stdio::null()).stdout(stdout).stderr(stderr);
    // SAFETY: setsid is async-signal-safe (start_new_session=True).
    unsafe {
        command.pre_exec(|| {
            libc::setsid();
            Ok(())
        });
    }
    let mut process = match command.spawn() {
        Ok(process) => process,
        Err(err) => {
            let os = subprocess::spawn_error(&err, &argv[0]);
            return Err(StartFailure::Failed(DaemonStartFailed(format!(
                "cannot run {}: {}", argv[0], reporting::strerror_or_text(&os)))));
        }
    };
    let deadline = Instant::now() + Duration::from_secs_f64(DAEMON_START_TIMEOUT_S);
    while Instant::now() < deadline {
        match send_command(&root.path, "status") {
            Ok(_) => return Ok(()),
            Err(Error::DaemonNotRunning(_)) | Err(Error::DaemonNotResponding(_)) => {}
            // it bound its socket, then died before replying; its exit code says why
            Err(err) if is_connection_error(&err) => {}
            Err(err) => return Err(err.into()),
        }
        if let Ok(Some(status)) = process.try_wait() {
            let code = subprocess::returncode(status);
            if code != 0 {
                // `systemctl start` exits 0 once the unit is started
                return Err(StartFailure::Failed(DaemonStartFailed(format!(
                    "`{}` exited with code {code}; see {place}", argv.join(" ")))));
            }
        }
        std::thread::sleep(DAEMON_START_POLL);
    }
    Err(StartFailure::Failed(DaemonStartFailed(format!(
        "no answer within {} s; see {place}", py::format_g(DAEMON_START_TIMEOUT_S)))))
}

// --- state machine --------------------------------------------------------------------------------------------

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Status {
    Idle,
    Recording,
    Processing,
    Polishing,
}

impl Status {
    pub fn value(self) -> &'static str {
        match self {
            Status::Idle => "idle",
            Status::Recording => "recording",
            Status::Processing => "processing",
            Status::Polishing => "polishing",
        }
    }

    fn busy(self) -> bool {
        matches!(self, Status::Processing | Status::Polishing)
    }
}

/// Everything the daemon talks to.
pub struct Components {
    pub recorder: SubprocessRecorder,
    /// `votype daemon --api-key-file`: replaces the stored key file.
    pub api_key_file: Option<String>,
    pub typer: XdotoolTyper,
    pub notifier: NotifySendNotifier,
    /// Served by the settings page; None when not running.
    pub settings_page_url: Option<String>,
}

struct State {
    status: Status,
    active: Option<ActiveRecording>,
    recording_path: Option<String>,
    /// Why the Recording could not go into the config root.
    recording_unsaved: Option<String>,
}

type Listener = Box<dyn Fn(Status) + Send + Sync>;

/// Toggle state machine: idle -> recording -> processing -> polishing -> idle.
pub struct Daemon {
    pub root: ConfigRoot,
    components: Components,
    max_recording_bytes: u64,
    state: Mutex<State>,
    listeners: Mutex<Vec<Listener>>,
}

/// The pipeline's Reporter (log file + notification), notifying through the daemon's notifier.
pub fn failure_reporter(root: &ConfigRoot, notifier: &NotifySendNotifier, secrets: Vec<String>) -> Reporter {
    Reporter { log_path: root.error_log(), secrets, notifier: Some(notifier.clone()) }
}

/// True if the Recording file exists and has more than a WAV header.
fn holds_audio(path: &str) -> bool {
    std::fs::metadata(path).is_ok_and(|meta| meta.len() > WAV_HEADER_BYTES)
}

fn base_name(path: &str) -> &str {
    path.rsplit('/').next().unwrap_or(path)
}

fn unlink_missing_ok(path: &str) {
    let _ = std::fs::remove_file(path);
}

/// A failure the Python code catches as `(OSError, ValueError, wave.Error, sqlite3.Error)`.
fn is_processing_error(err: &Error) -> bool {
    match err {
        Error::Os(_) | Error::Value(_) | Error::NotSaved(_) | Error::Sqlite(_) | Error::Damaged(_) => true,
        Error::Unexpected { class, .. } => class == "wave.Error",
        _ => false,
    }
}

/// mkstemp(prefix="votype-recording-", suffix=".wav", dir=$XDG_RUNTIME_DIR or the temporary directory).
fn temporary_recording() -> Result<String, Error> {
    let dir = std::env::var("XDG_RUNTIME_DIR").ok().filter(|d| !d.is_empty());
    Ok(crate::tempfile::mkstemp("votype-recording-", ".wav", dir.as_deref())?.0)
}

impl Daemon {
    pub fn new(root: ConfigRoot, components: Components) -> Daemon {
        Daemon {
            root,
            components,
            max_recording_bytes: MAX_RECORDING_BYTES,
            state: Mutex::new(State { status: Status::Idle, active: None, recording_path: None,
                                      recording_unsaved: None }),
            listeners: Mutex::new(Vec::new()),
        }
    }

    /// The tray observes the status through this (a later slice).
    #[allow(dead_code)]
    pub fn add_status_listener(&self, listener: Listener) {
        let state = self.lock();
        listener(state.status);
        self.listeners.lock().expect("listeners").push(listener);
    }

    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    fn reporter(&self) -> Reporter {
        failure_reporter(&self.root, &self.components.notifier, Vec::new())
    }

    fn load_settings(&self) -> Result<Option<settings::Settings>, Error> {
        settings::load(&self.root)
    }

    /// One request: its reply, or an error the server turns into "bad request" (OSError, ValueError) or lets
    /// end the connection's thread (anything else).
    pub fn handle(self: &Arc<Self>, request: &Value) -> Result<Value, Error> {
        let command = request.as_object().and_then(|o| o.get("command")).cloned().unwrap_or(Value::Null);
        match command.as_str() {
            Some("toggle") => self.toggle(),
            Some("start") => self.start(),
            Some("stop") => self.stop(),
            Some("status") => self.status(),
            Some("settings-page") => Ok(self.settings_page()),
            _ => Ok(json!({"ok": false, "message": format!("unknown command: {}", pyjson::py_repr(&command))})),
        }
    }

    fn status(&self) -> Result<Value, Error> {
        let (status, recorder_pid) = {
            let state = self.lock();
            (state.status, state.active.as_ref().map(ActiveRecording::pid))
        };
        let model = match self.load_settings() {
            Ok(current) => settings::polishing_model_text(current.as_ref()),
            Err(err @ (Error::Sqlite(_) | Error::Damaged(_) | Error::Os(_))) => format!("unknown ({err})"),
            Err(other) => return Err(other),
        };
        Ok(json!({
            "ok": true,
            "status": status.value(),
            "version": crate::cli::VERSION,
            "recorder_pid": recorder_pid,
            "polishing_model": model,
            "root": py::path_str(&self.root.path),
            "systemd_managed": managed_by_systemd(getpid()),
        }))
    }

    fn settings_page(&self) -> Value {
        match &self.components.settings_page_url {
            None => json!({"ok": false, "message": "this daemon does not serve the settings page"}),
            Some(url) => json!({"ok": true, "url": url}),
        }
    }

    fn toggle(self: &Arc<Self>) -> Result<Value, Error> {
        let mut state = self.lock();
        if state.status.busy() {
            return Ok(self.refuse_busy(&state));
        }
        if state.status == Status::Recording {
            return Ok(self.stop_locked(&mut state));
        }
        self.start_locked(&mut state)
    }

    /// `votype start`: start a Recording; refused while one is running or being processed.
    fn start(self: &Arc<Self>) -> Result<Value, Error> {
        let mut state = self.lock();
        if state.status.busy() {
            return Ok(self.refuse_busy(&state));
        }
        if state.status == Status::Recording {
            return Ok(self.refuse(&state, "Already recording; stop it with `votype stop` or the hotkey"));
        }
        self.start_locked(&mut state)
    }

    /// `votype stop`: stop the Recording and type its text; refused when nothing is being recorded.
    fn stop(self: &Arc<Self>) -> Result<Value, Error> {
        let mut state = self.lock();
        if state.status != Status::Recording {
            return Ok(self.refuse(&state, "No Recording in progress; start one with `votype start` or the hotkey"));
        }
        Ok(self.stop_locked(&mut state))
    }

    fn refuse_busy(&self, state: &State) -> Value {
        let message = "Still processing the previous Recording; not starting a new one";
        self.components.notifier.notify(message, false);
        json!({"ok": false, "status": state.status.value(), "message": message})
    }

    fn refuse(&self, state: &State, message: &str) -> Value {
        logging::warning(LOGGER, message);
        self.components.notifier.notify(message, true);
        json!({"ok": false, "status": state.status.value(), "message": message})
    }

    /// Why nothing can be recorded, already told to the user: no Settings yet (before Setup), or a settings
    /// database that cannot be read (reported). None to record.
    fn settings_refusal(&self) -> Result<Option<String>, Error> {
        match self.load_settings() {
            Ok(Some(_)) => Ok(None),
            Ok(None) => {
                self.components.notifier.notify(settings::SETUP_HINT, true);
                Ok(Some(settings::SETUP_HINT.to_string()))
            }
            Err(err @ (Error::Sqlite(_) | Error::Damaged(_) | Error::Os(_))) => {
                Ok(Some(self.reporter().report(&format!("{err}. Not recording."))))
            }
            Err(other) => Err(other),
        }
    }

    /// Stop a running recorder so it never outlives the daemon.
    pub fn shutdown(&self) {
        let mut state = self.lock();
        if let Some(active) = state.active.take() {
            if let Err(err) = active.stop() {
                logging::error(LOGGER, &format!("recorder at shutdown: {}", err.0));
            }
        }
    }

    fn set_status_locked(&self, state: &mut State, status: Status) {
        state.status = status;
        logging::info(LOGGER, &format!("status: {}", status.value()));
        for listener in self.listeners.lock().expect("listeners").iter() {
            listener(status);
        }
    }

    fn set_status(&self, status: Status) {
        let mut state = self.lock();
        self.set_status_locked(&mut state, status);
    }

    fn start_locked(&self, state: &mut State) -> Result<Value, Error> {
        if let Some(refusal) = self.settings_refusal()? {
            return Ok(json!({"ok": false, "status": state.status.value(), "message": refusal}));
        }
        let (path, unsaved) = self.new_recording_file()?;
        let active = match self.components.recorder.start(&path) {
            Ok(active) => active,
            Err(StartError::Other(err)) => return Err(err),
            Err(StartError::Recorder(err)) => {
                if std::fs::metadata(&path).is_ok_and(|meta| meta.len() == 0) {
                    unlink_missing_ok(&path); // nothing was recorded into the file made for it
                }
                let message = format!("Recording failed to start: {}", err.0);
                logging::error(LOGGER, &message);
                self.components.notifier.notify(&message, true);
                return Ok(json!({"ok": false, "status": state.status.value(), "message": message}));
            }
        };
        state.active = Some(active);
        state.recording_path = Some(path.clone());
        state.recording_unsaved = unsaved;
        self.set_status_locked(state, Status::Recording);
        Ok(json!({"ok": true, "status": "recording", "message": format!("recording to {path}")}))
    }

    /// (a new Recording file in the config root, None), or a temporary file and why the root cannot be written
    /// (full disk, permissions): the text is still typed (decision 2026-10-05, 7a).
    fn new_recording_file(&self) -> Result<(String, Option<String>), Error> {
        let made = py::mkdir_parents(&self.root.path).and_then(|()| {
            let path = recordings::new_recording_path(&self.root.path);
            let mut options = std::fs::OpenOptions::new();
            std::os::unix::fs::OpenOptionsExt::mode(options.write(true).create_new(true), 0o666);
            options.open(&path).map(|_| path.clone()).map_err(|err| OsError::from_io(&err, Some(&path)))
        });
        match made {
            Ok(path) => Ok((path, None)),
            Err(err) => Ok((temporary_recording()?, Some(reporting::strerror_or_text(&err)))),
        }
    }

    fn stop_locked(self: &Arc<Self>, state: &mut State) -> Value {
        let active = state.active.take().expect("a Recording runs");
        let path = state.recording_path.take().expect("a Recording runs");
        let unsaved = state.recording_unsaved.take();
        if let Err(err) = active.stop() {
            // the Recording ended early (decision 2026-10-05, 8a): type what it holds
            let reporter = self.reporter();
            if !holds_audio(&path) {
                let message = reporter.report(&format!("Recording failed: {}. Nothing was typed.", err.0));
                if unsaved.is_some() {
                    unlink_missing_ok(&path);
                }
                self.set_status_locked(state, Status::Idle);
                return json!({"ok": false, "status": "idle", "message": message});
            }
            reporter.report(&format!("Recording interrupted: {}. Typing what was recorded.", err.0));
        }
        self.set_status_locked(state, Status::Processing);
        let core = Arc::clone(self);
        std::thread::Builder::new()
            .name("pipeline".to_string())
            .spawn(move || core.process(&path, unsaved))
            .expect("a thread starts");
        json!({"ok": true, "status": "processing", "message": "recording stopped, processing"})
    }

    fn process(&self, path: &str, unsaved: Option<String>) {
        if let Err(err) = self.transcribe_and_type(path) {
            // thread boundary: always report and return to idle
            let (class, message) = match &err {
                Error::Unexpected { class, message } => (class.clone(), message.clone()),
                other => (error_class(other).to_string(), other.to_string()),
            };
            logging::error(LOGGER, &format!("pipeline crashed\n{}", crate::error::crash_text(&class, &message)));
            self.reporter().report(&format!("Internal error: {err}"));
        }
        if let Some(unsaved) = unsaved {
            unlink_missing_ok(path);
            self.reporter().report(&format!("Recording not saved in {}: {unsaved}.", py::path_str(&self.root.path)));
        }
        self.set_status(Status::Idle);
        recordings::enforce_retention(&self.root.path, self.max_recording_bytes);
    }

    /// Run the pipeline, which types its text. Service failures are reported by the pipeline itself; only failures
    /// around it (empty Recording, unreadable settings or API key, typing) are reported here. An Err is a failure
    /// Python does not catch here.
    fn transcribe_and_type(&self, path: &str) -> Result<(), Error> {
        let reporter = self.reporter();
        if !holds_audio(path) {
            reporter.report(&format!("Recording is empty: {path}. Nothing was typed."));
            return Ok(());
        }
        let mut typed = false;
        let mut type_text = |text: &str| -> Result<(), Error> {
            typed = true;
            match self.components.typer.type_text(text) {
                Ok(()) => Ok(()),
                Err(Error::Os(err)) => {
                    reporter.report(&format!("Could not type the text ({err}): {text}"));
                    Ok(())
                }
                Err(other) => Err(other),
            }
        };
        let on_polishing = || self.set_status(Status::Polishing);
        match self.transcribe(path, &on_polishing, &mut type_text) {
            Ok(()) => Ok(()),
            Err(err) if is_processing_error(&err) => {
                let consequence = if typed { "The text was typed." } else { "Nothing was typed." };
                reporter.report(&format!("Could not process {}: {err}. {consequence}", base_name(path)));
                Ok(())
            }
            Err(err) => Err(err),
        }
    }

    /// The real pipeline. Settings and the API key are read per Recording, so changes apply to the next one.
    fn transcribe(&self, recording: &str, on_polishing: &dyn Fn(),
                  type_text: pipeline::TypeText) -> Result<(), Error> {
        let Some(mut current) = self.load_settings()? else {
            return Err(Error::value(settings::SETUP_HINT));
        };
        if let Some(key_file) = self.components.api_key_file.as_ref().filter(|f| !f.is_empty()) {
            current.api_key_file = key_file.clone();
        }
        let pipeline_settings = pipeline::settings_from(&current)?;
        let reporter = failure_reporter(&self.root, &self.components.notifier,
                                        vec![pipeline_settings.polishing.api_key.clone()]);
        pipeline::run_with(recording, &pipeline_settings, &self.root, &reporter, Some(on_polishing),
                           Some(type_text))?;
        Ok(())
    }
}

/// The Python class name of an error that is not Unexpected (for the log of an internal error).
fn error_class(err: &Error) -> &'static str {
    match err {
        Error::Service(_) => "votype.http_client.ServiceError",
        Error::Os(_) => "OSError",
        Error::Value(_) => "ValueError",
        Error::NotSaved(_) => "votype.settings.NotSaved",
        Error::Sqlite(_) => "sqlite3.OperationalError",
        Error::Damaged(_) => "votype.settings.SettingsDamaged",
        Error::DaemonNotRunning(_) => "votype.daemon.DaemonNotRunning",
        Error::DaemonNotResponding(_) => "votype.daemon.DaemonNotResponding",
        Error::Unexpected { .. } => "Exception",
    }
}

// --- server ---------------------------------------------------------------------------------------------------

/// json.loads of a request line: the value, or ValueError's text.
fn parse_request(line: &[u8]) -> Result<Value, String> {
    let line: &[u8] = if line.is_empty() { b"null" } else { line };
    let body = line.strip_prefix(b"\xef\xbb\xbf").unwrap_or(line);
    if let Err(err) = std::str::from_utf8(body) {
        return Err(py::utf8_error_text(body, &err));
    }
    serde_json::from_slice(body).map_err(|_| "Expecting value: line 1 column 1 (char 0)".to_string())
}

fn serve_connection(mut stream: UnixStream, core: &Arc<Daemon>) {
    let _ = stream.set_read_timeout(Some(client_timeout()));
    let _ = stream.set_write_timeout(Some(client_timeout()));
    let reply = (|| -> Result<Option<Value>, Error> {
        let (_pid, uid) = peer_credentials(&stream)?;
        if uid != getuid() {
            logging::warning(LOGGER, "rejected a connection from another user");
            return Ok(None);
        }
        let line = match read_line(&mut stream) {
            Ok(Some(line)) => line,
            Ok(None) => return Ok(None), // the client hung up without a request (`votype kill` reading our PID)
            Err(err) if is_timeout(&err) => return Err(Error::Os(OsError::plain("timed out"))),
            Err(err) => return Err(io_error(&err)),
        };
        let request = parse_request(&line).map_err(Error::Value)?;
        core.handle(&request).map(Some)
    })();
    let reply = match reply {
        Ok(None) => return,
        Ok(Some(reply)) => reply,
        Err(err @ (Error::Os(_) | Error::Value(_) | Error::NotSaved(_))) => json!({"ok": false, "message": format!("bad request: {err}")}),
        Err(err) => {
            // an exception in a client thread: Python's threading.excepthook prints it, the client gets no reply
            let class = match &err {
                Error::Unexpected { class, .. } => class.clone(),
                other => error_class(other).to_string(),
            };
            logging::log_raw(&format!("Exception in thread client:\n{}\n", crate::error::crash_text(&class,
                                                                                                  &err.to_string())));
            return;
        }
    };
    let line = format!("{}\n", pyjson::dumps_unicode(&reply));
    if let Err(err) = stream.write_all(line.as_bytes()) {
        let text = if is_timeout(&err) { "timed out".to_string() } else { OsError::from_io(&err, None).to_string() };
        logging::warning(LOGGER, &format!("could not reply to client: {text}"));
    }
}

fn accept_loop(listener: &UnixListener, core: &Arc<Daemon>, stopping: &AtomicBool) {
    while !stopping.load(Ordering::SeqCst) {
        let mut poll = libc::pollfd { fd: listener.as_raw_fd(), events: libc::POLLIN, revents: 0 };
        // SAFETY: one valid pollfd.
        let ready = unsafe { libc::poll(&mut poll, 1, ACCEPT_POLL_MS) };
        if ready <= 0 {
            continue;
        }
        match listener.accept() {
            Ok((stream, _)) => {
                let core = Arc::clone(core);
                let _ = std::thread::Builder::new()
                    .name("client".to_string())
                    .spawn(move || serve_connection(stream, &core));
            }
            Err(_) if stopping.load(Ordering::SeqCst) => return,
            Err(_) => {}
        }
    }
}

// --- signals --------------------------------------------------------------------------------------------------

static TERMINATION: AtomicBool = AtomicBool::new(false);
static WAKE_FD: AtomicI32 = AtomicI32::new(-1);

extern "C" fn on_termination_signal(_signum: libc::c_int) {
    TERMINATION.store(true, Ordering::SeqCst);
    let fd = WAKE_FD.load(Ordering::SeqCst);
    if fd >= 0 {
        // SAFETY: write is async-signal-safe; one byte from a static buffer.
        unsafe { libc::write(fd, b"x".as_ptr().cast(), 1) };
    }
}

/// Catch SIGTERM and SIGINT from the very start: the socket accepts `votype kill` as soon as it is bound, and a stop
/// that arrives during the rest of the startup is honoured by the main loop.
pub fn catch_termination_signals() {
    let mut fds = [0 as libc::c_int; 2];
    // SAFETY: pipe2 into a valid array; sigaction with a valid handler.
    unsafe {
        if libc::pipe2(fds.as_mut_ptr(), libc::O_CLOEXEC | libc::O_NONBLOCK) == 0 {
            WAKE_FD.store(fds[1], Ordering::SeqCst);
            WAKE_READ_FD.store(fds[0], Ordering::SeqCst);
        }
        for signum in [libc::SIGTERM, libc::SIGINT] {
            let mut action: libc::sigaction = std::mem::zeroed();
            action.sa_sigaction = on_termination_signal as *const () as libc::sighandler_t;
            libc::sigemptyset(&mut action.sa_mask);
            action.sa_flags = libc::SA_RESTART;
            libc::sigaction(signum, &action, std::ptr::null_mut());
        }
    }
}

static WAKE_READ_FD: AtomicI32 = AtomicI32::new(-1);

/// Headless main loop: block until SIGTERM or SIGINT.
pub fn wait_for_termination_signal() {
    while !TERMINATION.load(Ordering::SeqCst) {
        let fd = WAKE_READ_FD.load(Ordering::SeqCst);
        let mut poll = libc::pollfd { fd, events: libc::POLLIN, revents: 0 };
        // SAFETY: one valid pollfd (fd -1 is ignored by poll).
        unsafe { libc::poll(&mut poll, 1, 500) };
    }
}

/// Answer clients until `main_loop` returns, then stop any recorder and release the socket.
pub fn serve(listener: UnixListener, core: &Arc<Daemon>, main_loop: impl FnOnce()) -> i32 {
    let stopping = Arc::new(AtomicBool::new(false));
    let (finished, server_done) = mpsc::channel::<()>();
    let listener = Arc::new(listener);
    {
        let (listener, core, stopping) = (Arc::clone(&listener), Arc::clone(core), Arc::clone(&stopping));
        std::thread::Builder::new()
            .name("server".to_string())
            .spawn(move || {
                accept_loop(&listener, &core, &stopping);
                let _ = finished.send(());
            })
            .expect("a thread starts");
    }
    let socket = printable_socket_name(&core.root.path).unwrap_or_default();
    logging::info(LOGGER, &format!("daemon ready: root={} socket={socket}", py::path_str(&core.root.path)));
    main_loop();
    stopping.store(true, Ordering::SeqCst);
    let _ = server_done.recv_timeout(Duration::from_secs(2));
    core.shutdown();
    // SAFETY: shutting down the listening socket so no further client connects; the descriptor stays owned.
    unsafe { libc::shutdown(listener.as_raw_fd(), libc::SHUT_RDWR) };
    drop(listener);
    0
}

/// End the daemon process now; call it after serve() stopped the recorder and released the socket. A stop drops
/// the Recording being processed: its pipeline thread and the requests in flight are abandoned, never awaited.
pub fn exit_at_once(code: i32) -> ! {
    let _ = std::io::stdout().flush();
    let _ = std::io::stderr().flush();
    // SAFETY: _exit ends the process without running destructors of other threads' state.
    unsafe { libc::_exit(code) }
}
