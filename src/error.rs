//! The failures votype reports, one variant per Python exception class its messages depend on.

use std::fmt;

use crate::py::OsError;

/// An external service (an ASR service or the Polishing endpoint) failed.
#[derive(Debug, Clone)]
pub struct ServiceError {
    pub service: String,
    pub reason: String,
    /// The HTTP status code, when the service answered with an error.
    pub status: Option<u16>,
}

#[derive(Debug, Clone)]
pub enum Error {
    Service(ServiceError),
    Os(OsError),
    /// ValueError and its subclasses (InvalidSettingError, ...) other than NotSaved.
    Value(String),
    /// settings.NotSaved (and checks.ChecksFailed): Settings rejected as a whole; the problems say why.
    NotSaved(Vec<String>),
    /// sqlite3.Error that is not damage (OperationalError: locked, cannot open, ...).
    Sqlite(String),
    /// SettingsDamaged: the settings database is not readable SQLite.
    Damaged(String),
    DaemonNotRunning(String),
    DaemonNotResponding(String),
    /// An exception the Python package does not handle (it ends in a traceback): its class and message.
    Unexpected { class: String, message: String },
}

impl Error {
    pub fn value(message: impl Into<String>) -> Error {
        Error::Value(message.into())
    }

    pub fn unexpected(class: &str, message: impl Into<String>) -> Error {
        Error::Unexpected { class: class.to_string(), message: message.into() }
    }

    /// One of checks.CHECK_ERRORS (ServiceError, OSError, ValueError): a failed check, not a crash.
    pub fn is_check_error(&self) -> bool {
        matches!(self, Error::Service(_) | Error::Os(_) | Error::Value(_) | Error::NotSaved(_))
    }
}

/// How an uncaught exception ends Python's output, as the Rust build prints it: the traceback header, one line in
/// place of the Python frames, and Python's last line ("Class: message", or "Class" when the message is empty).
/// The test tools recognise a crash by the first line.
pub fn crash_text(class: &str, message: &str) -> String {
    let last = if message.is_empty() { class.to_string() } else { format!("{class}: {message}") };
    format!("Traceback (most recent call last):\n  (Rust build: no Python frames)\n{last}")
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Error::Service(err) => write!(f, "{}: {}", err.service, err.reason),
            Error::Os(err) => err.fmt(f),
            Error::NotSaved(problems) => {
                let listed: Vec<String> = problems.iter().map(|p| format!("  {p}")).collect();
                write!(f, "nothing was saved:\n{}", listed.join("\n"))
            }
            Error::Value(message)
            | Error::Sqlite(message)
            | Error::Damaged(message)
            | Error::DaemonNotRunning(message)
            | Error::DaemonNotResponding(message) => f.write_str(message),
            Error::Unexpected { message, .. } => f.write_str(message),
        }
    }
}

impl From<OsError> for Error {
    fn from(err: OsError) -> Error {
        Error::Os(err)
    }
}

impl From<ServiceError> for Error {
    fn from(err: ServiceError) -> Error {
        Error::Service(err)
    }
}
