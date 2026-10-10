//! The package's resource files (votype/resources: the prompts, the Term list, the settings page, the setup
//! suggestions, the silent WAV, the tray icons), read at runtime as the Python package reads them with
//! `importlib.resources.files("votype.resources")`, so an installed file can be changed without a new build.
//!
//! They are installed next to the program: /usr/bin/votype -> /usr/share/votype/resources (scripts/build-deb.sh);
//! the Python build has them in its package directory, /usr/share/votype/votype/resources.

use crate::error::Error;
use crate::py::{self, OsError};

/// The resource directory, relative to the directory of the program.
const DIR_FROM_BINARY: &str = "../share/votype/resources";

/// The resource directory of this program (the absolute path of the running executable, symlinks resolved).
pub fn dir() -> String {
    let binary = std::env::current_exe().map(|path| path.to_string_lossy().into_owned()).unwrap_or_default();
    py::normpath(&format!("{}/{DIR_FROM_BINARY}", py::parent(&binary)))
}

/// The path of the resource file NAME.
pub fn path(name: &str) -> String {
    format!("{}/{name}", dir())
}

/// Traversable.read_bytes(): an OSError (with the file name) when the file cannot be read.
pub fn read_bytes(name: &str) -> Result<Vec<u8>, Error> {
    let file = path(name);
    std::fs::read(&file).map_err(|err| Error::Os(OsError::from_io(&err, Some(&file))))
}

/// Traversable.read_text(encoding="utf-8"): universal newlines; a UnicodeDecodeError (a ValueError) when the file
/// is not UTF-8.
pub fn read_text(name: &str) -> Result<String, Error> {
    let bytes = read_bytes(name)?;
    let text = std::str::from_utf8(&bytes).map_err(|err| Error::value(py::utf8_error_text(&bytes, &err)))?;
    Ok(text.replace("\r\n", "\n").replace('\r', "\n"))
}
