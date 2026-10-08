//! Python's tempfile module as votype uses it: gettempdir(), mkstemp() and TemporaryFile().

use std::ffi::CString;
use std::fs::File;
use std::os::fd::FromRawFd;
use std::os::unix::fs::OpenOptionsExt;
use std::sync::OnceLock;

use crate::error::Error;
use crate::py::{self, OsError};

const NAME_CHARACTERS: &[u8] = b"abcdefghijklmnopqrstuvwxyz0123456789_";
/// TMP_MAX: how many names mkstemp tries.
const ATTEMPTS: usize = 10000;

fn writable_dir(dir: &str) -> bool {
    let Ok(path) = CString::new(dir) else { return false };
    // SAFETY: access() with a valid NUL-terminated path.
    let accessible = unsafe { libc::access(path.as_ptr(), libc::W_OK | libc::X_OK) == 0 };
    accessible && std::path::Path::new(dir).is_dir()
}

/// tempfile.gettempdir(): $TMPDIR, $TEMP, $TMP, /tmp, /var/tmp, /usr/tmp, then the current directory; the first
/// one that can be written, found once per process.
pub fn gettempdir() -> String {
    static DIR: OnceLock<String> = OnceLock::new();
    DIR.get_or_init(|| {
        let from_env = ["TMPDIR", "TEMP", "TMP"].into_iter().filter_map(|name| std::env::var(name).ok());
        let fixed = ["/tmp", "/var/tmp", "/usr/tmp"].into_iter().map(String::from);
        let cwd = std::env::current_dir().map(|p| p.to_string_lossy().into_owned()).unwrap_or_else(|_| ".".into());
        from_env.filter(|dir| !dir.is_empty()).chain(fixed).chain([cwd.clone()])
            .find(|dir| writable_dir(dir))
            .map(|dir| py::abspath(&dir))
            .unwrap_or(cwd)
    }).clone()
}

fn random_name() -> String {
    let mut random = [0u8; 8];
    // SAFETY: getrandom into a valid buffer of its length.
    unsafe { libc::getrandom(random.as_mut_ptr().cast(), random.len(), 0) };
    random.iter().map(|b| NAME_CHARACTERS[*b as usize % NAME_CHARACTERS.len()] as char).collect()
}

/// tempfile.mkstemp(prefix, suffix, dir): a new file only this user can read, created exclusively.
pub fn mkstemp(prefix: &str, suffix: &str, dir: Option<&str>) -> Result<(String, File), Error> {
    let dir = dir.map(String::from).unwrap_or_else(gettempdir);
    for _ in 0..ATTEMPTS {
        let path = crate::config::join(&dir, &format!("{prefix}{}{suffix}", random_name()));
        match std::fs::OpenOptions::new().read(true).write(true).create_new(true).mode(0o600).open(&path) {
            Ok(file) => return Ok((path, file)),
            Err(err) if err.kind() == std::io::ErrorKind::AlreadyExists => {}
            Err(err) => return Err(Error::Os(OsError::from_io(&err, Some(&path)))),
        }
    }
    Err(Error::Os(OsError { errno: Some(libc::EEXIST), message: "No usable temporary file name found".into(),
                            filename: None }))
}

/// tempfile.TemporaryFile(): an anonymous file (O_TMPFILE), or a mkstemp file unlinked at once where the file
/// system cannot do O_TMPFILE.
pub fn temporary_file() -> Result<File, Error> {
    let dir = gettempdir();
    if let Ok(path) = CString::new(dir.clone()) {
        // SAFETY: open with a valid NUL-terminated path; a descriptor >= 0 is owned by the File.
        let fd = unsafe { libc::open(path.as_ptr(), libc::O_TMPFILE | libc::O_RDWR | libc::O_CLOEXEC, 0o600) };
        if fd >= 0 {
            // SAFETY: fd is a fresh descriptor this function owns.
            return Ok(unsafe { File::from_raw_fd(fd) });
        }
    }
    let (path, file) = mkstemp("tmp", "", Some(&dir))?;
    std::fs::remove_file(&path).map_err(|err| Error::Os(OsError::from_io(&err, Some(&path))))?;
    Ok(file)
}
