//! Config root (votype/config.py). Every file Votype writes lives under one config root: `--root`, else
//! $VOTYPE_ROOT, else ~/.config/voice-input.

use std::os::unix::ffi::OsStrExt;

use crate::error::Error;
use crate::py::{self, OsError};

pub const CONFIG_ROOT_ENV: &str = "VOTYPE_ROOT";
pub const DEFAULT_CONFIG_ROOT: &str = "~/.config/voice-input";
#[allow(dead_code)] // the notifications' app name, used by the daemon slice
pub const PRODUCT_NAME: &str = "Votype";

fn expanded(text: &str) -> Result<String, Error> {
    py::expanduser(text).map_err(|err| Error::unexpected("RuntimeError", err.to_string()))
}

/// Explicit root (--root), else $VOTYPE_ROOT, else the default root.
pub fn resolve_config_root(explicit: Option<&str>) -> Result<String, Error> {
    if let Some(explicit) = explicit {
        return expanded(explicit);
    }
    if let Some(from_env) = std::env::var_os(CONFIG_ROOT_ENV).filter(|v| !v.is_empty()) {
        return expanded(&String::from_utf8_lossy(from_env.as_bytes()));
    }
    expanded(DEFAULT_CONFIG_ROOT)
}

/// All paths under one config root.
#[derive(Debug, Clone)]
pub struct ConfigRoot {
    pub path: String,
}

impl ConfigRoot {
    pub fn settings_db(&self) -> String {
        join(&self.path, "settings.db")
    }
}

/// Path(base) / name as str.
pub fn join(base: &str, name: &str) -> String {
    if name.starts_with('/') {
        py::path_str(name)
    } else if base.ends_with('/') {
        py::path_str(&format!("{base}{name}"))
    } else {
        py::path_str(&format!("{base}/{name}"))
    }
}

/// The Polishing endpoint API key from its file. Never print it.
pub fn read_api_key(path: &str) -> Result<String, Error> {
    let file = expanded(path)?;
    let bytes = std::fs::read(&file).map_err(|err| Error::Os(OsError::from_io(&err, Some(&file))))?;
    let text = std::str::from_utf8(&bytes).map_err(|err| Error::value(py::utf8_error_text(&bytes, &err)))?;
    // read_text() opens in text mode: "\r\n" and "\r" read as "\n".
    let text = text.replace("\r\n", "\n").replace('\r', "\n");
    let key = py::strip(&text);
    if key.is_empty() {
        return Err(Error::value(format!("API key file is empty: {path}")));
    }
    Ok(key.to_string())
}
