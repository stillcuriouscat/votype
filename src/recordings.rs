//! Recording files: naming and retention (votype/recordings.py).
//!
//! Recordings are Training data, kept flat in the config root as recording_YYYYMMDD_HHMMSS.wav until their total
//! size exceeds a cap.

use std::os::unix::fs::MetadataExt;

use crate::config;

const PREFIX: &str = "recording_";
const SUFFIX: &str = ".wav";

/// datetime.now().strftime("%Y%m%d_%H%M%S"), local time.
fn stamp() -> String {
    let now = crate::reporting::now_text(); // "YYYY-MM-DD HH:MM:SS"
    now.replace(['-', ':'], "").replace(' ', "_")
}

/// A fresh timestamped path under root; never an existing file.
pub fn new_recording_path(root: &str) -> String {
    let stem = format!("{PREFIX}{}", stamp());
    let mut path = config::join(root, &format!("{stem}{SUFFIX}"));
    let mut suffix = 1;
    while std::fs::metadata(&path).is_ok() {
        path = config::join(root, &format!("{stem}_{suffix}{SUFFIX}"));
        suffix += 1;
    }
    path
}

/// The logging module's line for the daemon's stderr (logging.basicConfig in votype/cli.py).
fn log(level: &str, message: &str) {
    eprintln!("{} {level} votype.recordings: {message}", crate::reporting::now_text());
}

/// Keep every Recording until their total exceeds max_total_bytes, then delete the oldest first.
pub fn enforce_retention(root: &str, max_total_bytes: u64) {
    let mut files = Vec::new();
    if let Ok(entries) = std::fs::read_dir(root) {
        for entry in entries.flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            if !(name.starts_with(PREFIX) && name.ends_with(SUFFIX) && name.len() >= PREFIX.len() + SUFFIX.len()) {
                continue;
            }
            let path = config::join(root, &name);
            let Ok(meta) = std::fs::metadata(&path) else { continue };
            let mtime = meta.mtime() as f64 + meta.mtime_nsec() as f64 * 1e-9; // os.stat's st_mtime
            files.push((mtime, meta.size(), name, path));
        }
    }
    let mut total: u64 = files.iter().map(|(_, size, _, _)| size).sum();
    files.sort_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)).then_with(|| a.2.chars().cmp(b.2.chars())));
    for (_, size, name, path) in files {
        if total <= max_total_bytes {
            break;
        }
        match std::fs::remove_file(&path) {
            Ok(()) => {}
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
            Err(err) => {
                let err = crate::py::OsError::from_io(&err, Some(&path));
                log("WARNING", &format!("could not delete old Recording {path}: {err}"));
                continue;
            }
        }
        total -= size;
        log("INFO", &format!("deleted oldest Recording (total over cap): {name}"));
    }
}
