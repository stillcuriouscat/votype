//! Failure reporting (votype/reporting.py): one desktop notification per failure, with the same text appended to
//! a log file. Votype never retries or falls back to another service; it only makes failures visible.

use std::io::Write;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use crate::py::{self, OsError};

const APP_NAME: &str = "Votype";
const NOTIFICATION_SUMMARY: &str = "Votype error";
const NOTIFY_SEND_TIMEOUT: Duration = Duration::from_secs(5);
const REDACTED: &str = "[redacted]";

/// Show a desktop notification: subprocess.run(["notify-send", ...], timeout=5) with stdout and stderr to
/// /dev/null; a child still running after the timeout is killed. Never fails: the failure is already in the log.
pub fn notify_send(summary: &str, body: &str) {
    let child = Command::new("notify-send")
        .arg(format!("--app-name={APP_NAME}"))
        .arg("--urgency=normal")
        .arg(summary)
        .arg(body)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
    let Ok(mut child) = child else { return };
    let started = Instant::now();
    let mut pause = Duration::from_micros(500);
    loop {
        match child.try_wait() {
            Ok(Some(_)) | Err(_) => return,
            Ok(None) if started.elapsed() >= NOTIFY_SEND_TIMEOUT => {
                let _ = child.kill();
                let _ = child.wait();
                return;
            }
            Ok(None) => {
                std::thread::sleep(pause.min(NOTIFY_SEND_TIMEOUT.saturating_sub(started.elapsed())));
                pause = (pause * 2).min(Duration::from_millis(50));
            }
        }
    }
}

/// datetime.now().strftime("%Y-%m-%d %H:%M:%S"), local time.
pub fn now_text() -> String {
    // SAFETY: time(NULL) and localtime_r with valid pointers.
    unsafe {
        let now = libc::time(std::ptr::null_mut());
        let mut tm: libc::tm = std::mem::zeroed();
        libc::localtime_r(&now, &mut tm);
        format!("{:04}-{:02}-{:02} {:02}:{:02}:{:02}", tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday, tm.tm_hour,
                tm.tm_min, tm.tm_sec)
    }
}

/// `exc.strerror or exc`: the bare reason of an OSError.
pub fn strerror_or_text(err: &OsError) -> String {
    if err.errno.is_some() && !err.message.is_empty() { err.message.clone() } else { err.to_string() }
}

/// Reports failures to the user: notification + log line with identical text, secrets redacted.
pub struct Reporter {
    pub log_path: String,
    pub secrets: Vec<String>,
    /// The daemon's notifier (daemon.failure_reporter: an urgent notification with the daemon's title); None:
    /// notify_send with the "Votype error" summary.
    pub notifier: Option<crate::desktop::NotifySendNotifier>,
}

impl Reporter {
    fn redact(&self, text: &str) -> String {
        let mut text = text.to_string();
        for secret in self.secrets.iter().filter(|s| !s.is_empty()) {
            text = text.replace(secret.as_str(), REDACTED);
        }
        text
    }

    fn append_log(&self, message: &str) -> Result<(), OsError> {
        py::mkdir_parents(&py::parent(&self.log_path))?;
        let line = format!("{} {message}\n", now_text());
        let mut file = std::fs::OpenOptions::new()
            .append(true)
            .create(true)
            .open(&self.log_path)
            .map_err(|err| OsError::from_io(&err, Some(&self.log_path)))?;
        file.write_all(line.as_bytes()).map_err(|err| OsError::from_io(&err, None))
    }

    /// Log and notify one failure; return the redacted text that was reported. A log that cannot be written
    /// (full disk, permissions) never hides the failure: the notification says so instead.
    pub fn report(&self, message: &str) -> String {
        let mut text = self.redact(message);
        if let Err(err) = self.append_log(&text) {
            text = format!("{text} (not written to {}: {})", self.log_path, strerror_or_text(&err));
        }
        match &self.notifier {
            Some(notifier) => notifier.notify(&text, true),
            None => notify_send(NOTIFICATION_SUMMARY, &text),
        }
        text
    }
}
