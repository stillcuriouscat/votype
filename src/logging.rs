//! Python's logging as votype uses it. `votype daemon` calls configure() (logging.basicConfig: every record from
//! INFO up, "%(asctime)s %(levelname)s %(name)s: %(message)s" on stderr). Before that, as in every other command,
//! only Python's last-resort handler runs: WARNING and up, the bare message, on stderr.

use std::io::Write;
use std::sync::atomic::{AtomicBool, Ordering};

static CONFIGURED: AtomicBool = AtomicBool::new(false);

#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum Level {
    Info,
    Warning,
    Error,
}

impl Level {
    fn name(self) -> &'static str {
        match self {
            Level::Info => "INFO",
            Level::Warning => "WARNING",
            Level::Error => "ERROR",
        }
    }
}

pub fn configure() {
    CONFIGURED.store(true, Ordering::SeqCst);
}

/// Python's time.time(), as seconds and nanoseconds: clock_gettime(CLOCK_REALTIME). Not glibc's time(), which reads
/// the coarse clock: for a few milliseconds after a second starts, it can still say the previous one.
pub fn now() -> libc::timespec {
    // SAFETY: clock_gettime with a valid pointer.
    unsafe {
        let mut now: libc::timespec = std::mem::zeroed();
        libc::clock_gettime(libc::CLOCK_REALTIME, &mut now);
        now
    }
}

/// The local time now and its milliseconds.
pub fn local_now() -> (libc::tm, i64) {
    let now = now();
    // SAFETY: localtime_r with valid pointers.
    let tm = unsafe {
        let mut tm: libc::tm = std::mem::zeroed();
        libc::localtime_r(&now.tv_sec, &mut tm);
        tm
    };
    (tm, now.tv_nsec / 1_000_000)
}

/// asctime: "2026-10-08 12:34:56,789", local time.
fn asctime() -> String {
    let (tm, millis) = local_now();
    format!("{:04}-{:02}-{:02} {:02}:{:02}:{:02},{millis:03}", tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday,
            tm.tm_hour, tm.tm_min, tm.tm_sec)
}

/// One record of logger `name` ("root", "votype.daemon", ...).
pub fn log(level: Level, name: &str, message: &str) {
    let line = if CONFIGURED.load(Ordering::SeqCst) {
        format!("{} {} {name}: {message}\n", asctime(), level.name())
    } else if level >= Level::Warning {
        format!("{message}\n")
    } else {
        return;
    };
    let _ = std::io::stderr().lock().write_all(line.as_bytes());
}

/// Text written to stderr as it is (Python's threading.excepthook, which does not go through logging).
pub fn log_raw(text: &str) {
    let _ = std::io::stderr().lock().write_all(text.as_bytes());
}

pub fn info(name: &str, message: &str) {
    log(Level::Info, name, message);
}

pub fn warning(name: &str, message: &str) {
    log(Level::Warning, name, message);
}

pub fn error(name: &str, message: &str) {
    log(Level::Error, name, message);
}
