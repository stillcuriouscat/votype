//! Training data (votype/training_data.py): one CSV row per Recording, append-only, compatible with
//! transcriptions.csv, written as Python's csv module writes it (excel dialect: "\r\n" line ends, a field with a
//! comma, a quote or a line break in quotes).

use std::io::Write;

use crate::py::{self, OsError};

const LEGACY_CSV_HEADER: [&str; 6] = ["timestamp", "audio_path", "primary_asr", "secondary_asr", "polished", "post_processor"];
const FAILED_STEP_COLUMN: &str = "failed_step";
const POLISH_COLUMNS: [&str; 3] = ["polish", "asr_service", "asr_model"];
const STEP_TIME_COLUMNS: [&str; 4] = ["primary_asr_s", "secondary_asr_s", "polish_s", "typing_s"];
pub const POLISH_ON: &str = "on";
pub const POLISH_OFF: &str = "off";
/// Polish on, but a Short Transcript: the primary text typed without Polish.
pub const POLISH_SHORT: &str = "short";

/// Seconds each step of one Recording took; None for a step that did not run.
///
/// An ASR step lasts until the service had answered every piece, Polish until its reply or failure, typing until
/// the text was handed to the window.
#[derive(Debug, Clone, Copy, Default)]
pub struct StepTimes {
    pub primary_asr: Option<f64>,
    pub secondary_asr: Option<f64>,
    pub polish: Option<f64>,
    pub typing: Option<f64>,
}

impl StepTimes {
    fn columns(&self) -> [String; 4] {
        [self.primary_asr, self.secondary_asr, self.polish, self.typing]
            .map(|value| value.map(|seconds| format!("{seconds:.2}")).unwrap_or_default())
    }
}

/// One row as csv.writer writes it (QUOTE_MINIMAL), without the line end.
fn csv_line<S: AsRef<str>>(fields: &[S]) -> String {
    fields
        .iter()
        .map(|field| {
            let field = field.as_ref();
            if field.contains([',', '"', '\r', '\n']) {
                format!("\"{}\"", field.replace('"', "\"\""))
            } else {
                field.to_string()
            }
        })
        .collect::<Vec<_>>()
        .join(",")
}

/// The headers of the CSV's versions, oldest first; the last is the current one.
fn headers() -> [Vec<&'static str>; 4] {
    let legacy = LEGACY_CSV_HEADER.to_vec();
    let failed_step = [legacy.clone(), vec![FAILED_STEP_COLUMN]].concat();
    let polish = [failed_step.clone(), POLISH_COLUMNS.to_vec()].concat();
    let current = [polish.clone(), STEP_TIME_COLUMNS.to_vec()].concat();
    [legacy, failed_step, polish, current]
}

fn os_error(err: &std::io::Error, path: &str) -> OsError {
    OsError::from_io(err, Some(path))
}

/// Path.exists(): False for a path that is missing (or under a non-directory, or a symlink loop); any other
/// failure to stat it is raised.
fn exists(path: &str) -> Result<bool, OsError> {
    match std::fs::metadata(path) {
        Ok(_) => Ok(true),
        Err(err) if matches!(err.raw_os_error(), Some(libc::ENOENT | libc::ENOTDIR | libc::EBADF | libc::ELOOP)) => Ok(false),
        Err(err) => Err(os_error(&err, path)),
    }
}

/// Append the missing columns to an older header; data rows are left byte for byte as they are. Older rows simply
/// have no value for the new last columns. The file is replaced atomically.
fn upgrade_older_header(csv_path: &str) -> Result<(), OsError> {
    let content = std::fs::read(csv_path).map_err(|err| os_error(&err, csv_path))?;
    let first_line = match content.iter().position(|&b| b == b'\n') {
        Some(end) => &content[..end],
        None => &content[..],
    };
    let mut first_line = first_line;
    while let Some(shorter) = first_line.strip_suffix(b"\r") {
        first_line = shorter; // .rstrip(b"\r")
    }
    let [older @ .., current] = headers();
    if !older.iter().any(|header| csv_line(header).as_bytes() == first_line) {
        return Ok(());
    }
    let rest = &content[first_line.len()..];
    let temp_path = format!("{csv_path}.tmp");
    let mut upgraded = csv_line(&current).into_bytes();
    upgraded.extend_from_slice(rest);
    std::fs::write(&temp_path, upgraded).map_err(|err| os_error(&err, &temp_path))?;
    // os.replace; its error is reported by its strerror only (pipeline.rs), so the second file name is left out.
    std::fs::rename(&temp_path, csv_path).map_err(|err| os_error(&err, &temp_path))
}

/// One Training data row's values after the timestamp.
pub struct Row<'a> {
    pub recording: &'a str,
    pub primary: &'a str,
    pub secondary: &'a str,
    pub polished: &'a str,
    pub polishing_model: &'a str,
    pub failed_step: &'a str,
    pub polish: &'a str,
    pub asr_service: &'a str,
    pub asr_model: &'a str,
    pub times: StepTimes,
}

/// Append one row; write the header only when the file is new.
///
/// The legacy column name `post_processor` is kept for compatibility; it holds the Polishing model (empty with
/// Polish off, for a Short Transcript and for silence). `failed_step` names the failed steps joined by "+", or is
/// empty when every step succeeded. `polish` is "on", "off" or "short"; with Polish off, `asr_service` and
/// `asr_model` name the single ASR service (base URL) and model that produced the text. The last four columns are
/// the step times in seconds with two decimals, empty for a step that did not run.
pub fn append_row(csv_path: &str, row: &Row) -> Result<(), OsError> {
    py::mkdir_parents(&py::parent(csv_path))?;
    let is_new = !exists(csv_path)?;
    if !is_new {
        upgrade_older_header(csv_path)?;
    }
    let mut text = String::new();
    if is_new {
        let [.., current] = headers();
        text.push_str(&csv_line(&current));
        text.push_str("\r\n");
    }
    let [primary_s, secondary_s, polish_s, typing_s] = row.times.columns();
    let fields = [
        crate::reporting::now_text(),
        row.recording.to_string(),
        row.primary.to_string(),
        row.secondary.to_string(),
        row.polished.to_string(),
        row.polishing_model.to_string(),
        row.failed_step.to_string(),
        row.polish.to_string(),
        row.asr_service.to_string(),
        row.asr_model.to_string(),
        primary_s,
        secondary_s,
        polish_s,
        typing_s,
    ];
    text.push_str(&csv_line(&fields));
    text.push_str("\r\n");
    let mut file = std::fs::OpenOptions::new()
        .append(true)
        .create(true)
        .open(csv_path)
        .map_err(|err| os_error(&err, csv_path))?;
    file.write_all(text.as_bytes()).map_err(|err| OsError::from_io(&err, None))
}
