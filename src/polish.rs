//! The Polishing endpoint (votype/polish.py). This slice has only the names and default timeouts the settings use.

/// The timeout of a Recording that needed no cutting.
pub const POLISH_TIMEOUT_S: f64 = 30.0;
/// A long Recording's Polish: this + LONG_POLISH_S_PER_CHAR per primary character.
pub const LONG_POLISH_BASE_S: f64 = 60.0;
pub const LONG_POLISH_S_PER_CHAR: f64 = 0.03;
pub const SERVICE_NAME: &str = "Polishing endpoint";
