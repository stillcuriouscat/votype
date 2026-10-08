//! The Python behaviour votype's text and paths depend on, done the way Python 3.12 does it, so every string the
//! user reads (repr() in messages, stored timeouts, `{:g}` numbers, OSError texts, paths) is the same.

use std::ffi::{CStr, CString, OsString};
use std::fmt;
use std::os::unix::ffi::{OsStrExt, OsStringExt};

use crate::py_unicode::{DECIMAL_RUNS, NON_PRINTABLE, SPACES};

/// str.isspace() for one character.
pub fn is_space(ch: char) -> bool {
    SPACES.contains(&ch)
}

/// str.strip() without arguments.
pub fn strip(text: &str) -> &str {
    text.trim_matches(is_space)
}

fn is_printable(ch: char) -> bool {
    let cp = ch as u32;
    NON_PRINTABLE.binary_search_by(|&(lo, hi)| {
        if hi < cp {
            std::cmp::Ordering::Less
        } else if lo > cp {
            std::cmp::Ordering::Greater
        } else {
            std::cmp::Ordering::Equal
        }
    }).is_err()
}

/// repr() of a str.
pub fn repr(text: &str) -> String {
    let quote = if text.contains('\'') && !text.contains('"') { '"' } else { '\'' };
    let mut out = String::with_capacity(text.len() + 2);
    out.push(quote);
    for ch in text.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\t' => out.push_str("\\t"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            _ if ch == quote => {
                out.push('\\');
                out.push(ch);
            }
            _ if (ch as u32) < 0x20 || ch as u32 == 0x7f => out.push_str(&format!("\\x{:02x}", ch as u32)),
            _ if ch.is_ascii() || is_printable(ch) => out.push(ch),
            _ if (ch as u32) <= 0xff => out.push_str(&format!("\\x{:02x}", ch as u32)),
            _ if (ch as u32) <= 0xffff => out.push_str(&format!("\\u{:04x}", ch as u32)),
            _ => out.push_str(&format!("\\U{:08x}", ch as u32)),
        }
    }
    out.push(quote);
    out
}

/// The sign, the shortest round-trip digits and the decimal point position (digits "15", point 1 = 1.5).
fn shortest_digits(value: f64) -> (bool, String, i32) {
    let text = format!("{:e}", value.abs());
    let (mantissa, exponent) = text.split_once('e').expect("{:e} has an exponent");
    let digits: String = mantissa.chars().filter(|c| *c != '.').collect();
    (value.is_sign_negative(), digits, exponent.parse::<i32>().expect("{:e} exponent") + 1)
}

fn special(value: f64) -> Option<&'static str> {
    if value.is_nan() {
        Some("nan")
    } else if value.is_infinite() {
        Some(if value > 0.0 { "inf" } else { "-inf" })
    } else {
        None
    }
}

fn exponent_form(digits: &str, point: i32) -> String {
    let mut out = digits[..1].to_string();
    if digits.len() > 1 {
        out.push('.');
        out.push_str(&digits[1..]);
    }
    let exponent = point - 1;
    out.push_str(&format!("e{}{:02}", if exponent < 0 { '-' } else { '+' }, exponent.abs()));
    out
}

fn fixed_form(digits: &str, point: i32, add_dot_zero: bool) -> String {
    let len = digits.len() as i32;
    if point <= 0 {
        format!("0.{}{}", "0".repeat((-point) as usize), digits)
    } else if point >= len {
        format!("{}{}{}", digits, "0".repeat((point - len) as usize), if add_dot_zero { ".0" } else { "" })
    } else {
        format!("{}.{}", &digits[..point as usize], &digits[point as usize..])
    }
}

/// repr() of a float: 30.0 -> "30.0", 1e16 -> "1e+16", 1e-05 -> "1e-05".
pub fn float_repr(value: f64) -> String {
    if let Some(text) = special(value) {
        return text.to_string();
    }
    let (negative, digits, point) = shortest_digits(value);
    let body = if point <= -4 || point > 16 { exponent_form(&digits, point) } else { fixed_form(&digits, point, true) };
    format!("{}{}", if negative { "-" } else { "" }, body)
}

/// format(value, "g"): six significant digits, trailing zeros removed (5.0 -> "5", 1234567.0 -> "1.23457e+06").
pub fn format_g(value: f64) -> String {
    if let Some(text) = special(value) {
        return text.to_string();
    }
    let text = format!("{:.5e}", value.abs());
    let (mantissa, exponent) = text.split_once('e').expect("{:e} has an exponent");
    let exponent: i32 = exponent.parse().expect("{:e} exponent");
    let all: String = mantissa.chars().filter(|c| *c != '.').collect();
    let digits = all.trim_end_matches('0');
    let digits = if digits.is_empty() { "0" } else { digits };
    let body = if (-4..6).contains(&exponent) {
        fixed_form(digits, exponent + 1, false)
    } else {
        exponent_form(digits, exponent + 1)
    };
    format!("{}{}", if value.is_sign_negative() { "-" } else { "" }, body)
}

/// The value of a decimal digit (Unicode category Nd), as Python's float() and \d see it.
pub fn decimal_value(ch: char) -> Option<u32> {
    if ch.is_ascii_digit() {
        return ch.to_digit(10);
    }
    let cp = ch as u32;
    DECIMAL_RUNS.iter().find(|&&(lo, hi, _)| lo <= cp && cp <= hi).map(|&(lo, _, first)| first + cp - lo)
}

/// float(text) for a str: Unicode spaces and decimal digits, underscores between digits; None where Python raises
/// ValueError.
pub fn parse_float(text: &str) -> Option<f64> {
    let mut ascii = String::with_capacity(text.len());
    for ch in text.chars() {
        if (ch as u32) < 127 {
            ascii.push(ch);
        } else if is_space(ch) {
            ascii.push(' ');
        } else {
            ascii.push(char::from_digit(decimal_value(ch)?, 10)?);
        }
    }
    let trimmed = ascii.trim_matches(|c| matches!(c, ' ' | '\t' | '\n' | '\x0b' | '\x0c' | '\r'));
    let bytes = trimmed.as_bytes();
    if bytes.contains(&b'_') {
        let between_digits = |i: usize| {
            i > 0 && i + 1 < bytes.len() && bytes[i - 1].is_ascii_digit() && bytes[i + 1].is_ascii_digit()
        };
        if !(0..bytes.len()).all(|i| bytes[i] != b'_' || between_digits(i)) {
            return None;
        }
    }
    let plain: String = trimmed.chars().filter(|c| *c != '_').collect();
    if !python_float_syntax(&plain) {
        return None;
    }
    plain.parse::<f64>().ok()
}

/// The grammar of Python's float(): sign, then inf/infinity/nan or digits with one optional point and exponent.
fn python_float_syntax(text: &str) -> bool {
    let body = text.strip_prefix(['+', '-']).unwrap_or(text);
    let lower = body.to_ascii_lowercase();
    if matches!(lower.as_str(), "inf" | "infinity" | "nan") {
        return true;
    }
    let (mantissa, exponent) = match lower.split_once('e') {
        Some((mantissa, exponent)) => (mantissa, Some(exponent)),
        None => (lower.as_str(), None),
    };
    let (whole, fraction) = mantissa.split_once('.').unwrap_or((mantissa, ""));
    let digits_only = |part: &str| part.bytes().all(|b| b.is_ascii_digit());
    if !digits_only(whole) || !digits_only(fraction) || whole.len() + fraction.len() == 0 {
        return false;
    }
    match exponent {
        None => true,
        Some(exponent) => {
            let digits = exponent.strip_prefix(['+', '-']).unwrap_or(exponent);
            !digits.is_empty() && digits_only(digits)
        }
    }
}

/// strerror(errno), as Python's OSError carries it.
pub fn strerror(errno: i32) -> String {
    let mut buffer = [0 as libc::c_char; 256];
    // SAFETY: the buffer is valid for its length; XSI strerror_r writes a NUL-terminated message into it.
    let status = unsafe { libc::strerror_r(errno, buffer.as_mut_ptr(), buffer.len()) };
    if status != 0 {
        return format!("Unknown error {errno}");
    }
    // SAFETY: strerror_r succeeded, so the buffer holds a NUL-terminated string.
    unsafe { CStr::from_ptr(buffer.as_ptr()) }.to_string_lossy().into_owned()
}

/// An OSError as Python prints it: "[Errno 2] No such file or directory: '/x'", or its plain message when it has
/// no errno (ConnectionError("..."), TimeoutError("timed out")).
#[derive(Debug, Clone)]
pub struct OsError {
    pub errno: Option<i32>,
    pub message: String,
    pub filename: Option<String>,
}

impl OsError {
    pub fn from_io(err: &std::io::Error, filename: Option<&str>) -> OsError {
        match err.raw_os_error() {
            Some(errno) => OsError { errno: Some(errno), message: strerror(errno), filename: filename.map(String::from) },
            None => OsError { errno: None, message: err.to_string(), filename: filename.map(String::from) },
        }
    }

    pub fn plain(message: impl Into<String>) -> OsError {
        OsError { errno: None, message: message.into(), filename: None }
    }
}

impl fmt::Display for OsError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match (self.errno, &self.filename) {
            (Some(errno), Some(name)) => write!(f, "[Errno {errno}] {}: {}", self.message, repr(name)),
            (Some(errno), None) => write!(f, "[Errno {errno}] {}", self.message),
            (None, _) => f.write_str(&self.message),
        }
    }
}

/// The text of a UnicodeDecodeError for bytes that are not UTF-8 (str(exc) of bytes.decode("utf-8")).
pub fn utf8_error_text(bytes: &[u8], err: &std::str::Utf8Error) -> String {
    let start = err.valid_up_to();
    let (end, reason) = match err.error_len() {
        None => (bytes.len(), "unexpected end of data"),
        Some(len) => {
            let first = bytes[start];
            let invalid_start = (0x80..=0xc1).contains(&first) || first >= 0xf5;
            (start + len, if invalid_start { "invalid start byte" } else { "invalid continuation byte" })
        }
    };
    if end - start == 1 {
        format!("'utf-8' codec can't decode byte 0x{:02x} in position {start}: {reason}", bytes[start])
    } else {
        format!("'utf-8' codec can't decode bytes in position {start}-{}: {reason}", end - 1)
    }
}

// --- paths ------------------------------------------------------------------------------------------------

/// str(pathlib.PurePosixPath(text)): "a//b/./c/" -> "a/b/c", "" -> ".", "//x" keeps its two slashes.
pub fn path_str(text: &str) -> String {
    let (root, rest) = split_root(text);
    let parts: Vec<&str> = rest.split('/').filter(|part| !part.is_empty() && *part != ".").collect();
    let joined = format!("{root}{}", parts.join("/"));
    if joined.is_empty() { ".".to_string() } else { joined }
}

fn split_root(text: &str) -> (&str, &str) {
    if !text.starts_with('/') {
        ("", text)
    } else if !text[1..].starts_with('/') || text[2..].starts_with('/') {
        ("/", &text[1..])
    } else {
        ("//", &text[2..])
    }
}

/// The error pathlib raises when `~` or `~user` has no home directory.
#[derive(Debug)]
pub struct NoHomeDirectory;

impl fmt::Display for NoHomeDirectory {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("Could not determine home directory.")
    }
}

fn passwd_home(entry: *mut libc::passwd) -> Option<String> {
    if entry.is_null() {
        return None;
    }
    // SAFETY: a non-null passwd entry from getpw*_r holds a NUL-terminated pw_dir.
    let dir = unsafe { CStr::from_ptr((*entry).pw_dir) };
    Some(String::from_utf8_lossy(dir.to_bytes()).into_owned())
}

fn home_of(user: Option<&str>) -> Option<String> {
    let mut entry: libc::passwd = unsafe { std::mem::zeroed() };
    let mut result: *mut libc::passwd = std::ptr::null_mut();
    let mut buffer = vec![0 as libc::c_char; 16384];
    // SAFETY: every pointer is valid for the call; the strings live in `buffer`, which outlives `entry` here.
    let status = unsafe {
        match user {
            None => libc::getpwuid_r(libc::getuid(), &mut entry, buffer.as_mut_ptr(), buffer.len(), &mut result),
            Some(name) => {
                let name = CString::new(name).ok()?;
                libc::getpwnam_r(name.as_ptr(), &mut entry, buffer.as_mut_ptr(), buffer.len(), &mut result)
            }
        }
    };
    if status != 0 { None } else { passwd_home(result) }
}

/// os.path.expanduser of one path component that starts with "~".
fn expand_tilde(component: &str) -> String {
    let home = if component == "~" {
        match std::env::var_os("HOME") {
            Some(home) => Some(String::from_utf8_lossy(home.as_bytes()).into_owned()),
            None => home_of(None),
        }
    } else {
        home_of(Some(&component[1..]))
    };
    match home {
        None => component.to_string(),
        Some(home) => {
            let home = home.trim_end_matches('/');
            if home.is_empty() { "/".to_string() } else { home.to_string() }
        }
    }
}

/// str(Path(text).expanduser()).
pub fn expanduser(text: &str) -> Result<String, NoHomeDirectory> {
    let normal = path_str(text);
    if normal.starts_with('/') || !normal.starts_with('~') {
        return Ok(normal);
    }
    let (first, rest) = normal.split_once('/').unwrap_or((normal.as_str(), ""));
    let home = expand_tilde(first);
    if home.starts_with('~') {
        return Err(NoHomeDirectory);
    }
    let base = path_str(&home);
    Ok(if rest.is_empty() {
        base
    } else if base.ends_with('/') {
        format!("{base}{rest}")
    } else {
        format!("{base}/{rest}")
    })
}

fn current_dir() -> String {
    let cwd = std::env::current_dir().map(|path| path.into_os_string()).unwrap_or_else(|_| OsString::from("/"));
    String::from_utf8_lossy(&cwd.into_vec()).into_owned()
}

/// os.path.normpath.
pub fn normpath(path: &str) -> String {
    if path.is_empty() {
        return ".".to_string();
    }
    let initial = if path.starts_with("//") && !path.starts_with("///") {
        2
    } else if path.starts_with('/') {
        1
    } else {
        0
    };
    let mut parts: Vec<&str> = Vec::new();
    for part in path.split('/') {
        if part.is_empty() || part == "." {
            continue;
        }
        if part != ".." || (initial == 0 && parts.is_empty()) || parts.last() == Some(&"..") {
            parts.push(part);
        } else if !parts.is_empty() {
            parts.pop();
        }
    }
    let joined = format!("{}{}", "/".repeat(initial), parts.join("/"));
    if joined.is_empty() { ".".to_string() } else { joined }
}

/// os.path.abspath.
pub fn abspath(path: &str) -> String {
    if path.starts_with('/') { normpath(path) } else { normpath(&join(&current_dir(), path)) }
}

fn join(base: &str, name: &str) -> String {
    if name.starts_with('/') || base.is_empty() {
        name.to_string()
    } else if base.ends_with('/') {
        format!("{base}{name}")
    } else {
        format!("{base}/{name}")
    }
}

/// os.path.split.
fn split(path: &str) -> (String, String) {
    let cut = path.rfind('/').map_or(0, |at| at + 1);
    let (head, tail) = path.split_at(cut);
    let trimmed = head.trim_end_matches('/');
    let head = if trimmed.is_empty() { head } else { trimmed };
    (head.to_string(), tail.to_string())
}

fn is_symlink(path: &str) -> bool {
    std::fs::symlink_metadata(path).map(|meta| meta.file_type().is_symlink()).unwrap_or(false)
}

/// os.path.realpath (strict=False): symlinks resolved where the path exists, the rest kept as written.
pub fn realpath(path: &str) -> Result<String, OsError> {
    let mut seen = std::collections::HashMap::new();
    let (joined, _) = join_realpath(String::new(), path, &mut seen)?;
    Ok(abspath(&joined))
}

fn join_realpath(
    mut path: String,
    rest: &str,
    seen: &mut std::collections::HashMap<String, Option<String>>,
) -> Result<(String, bool), OsError> {
    let mut rest = rest.to_string();
    if rest.starts_with('/') {
        rest.remove(0);
        path = "/".to_string();
    }
    while !rest.is_empty() {
        let (name, remaining) = match rest.split_once('/') {
            Some((name, remaining)) => (name.to_string(), remaining.to_string()),
            None => (rest.clone(), String::new()),
        };
        rest = remaining;
        if name.is_empty() || name == "." {
            continue;
        }
        if name == ".." {
            if path.is_empty() {
                path = "..".to_string();
            } else {
                let (head, tail) = split(&path);
                path = if tail == ".." { join(&join(&head, ".."), "..") } else { head };
            }
            continue;
        }
        let new_path = join(&path, &name);
        if !is_symlink(&new_path) {
            path = new_path;
            continue;
        }
        if let Some(cached) = seen.get(&new_path) {
            match cached {
                Some(resolved) => {
                    path = resolved.clone();
                    continue;
                }
                None => return Ok((join(&new_path, &rest), false)),
            }
        }
        seen.insert(new_path.clone(), None);
        let target = std::fs::read_link(&new_path).map_err(|err| OsError::from_io(&err, Some(&new_path)))?;
        let target = String::from_utf8_lossy(target.as_os_str().as_bytes()).into_owned();
        let (resolved, ok) = join_realpath(path, &target, seen)?;
        if !ok {
            return Ok((join(&resolved, &rest), false));
        }
        seen.insert(new_path, Some(resolved.clone()));
        path = resolved;
    }
    Ok((path, true))
}

/// str(Path(path).parent).
pub fn parent(path: &str) -> String {
    match path.rfind('/') {
        None => ".".to_string(),
        Some(at) => {
            let head = path[..at].trim_end_matches('/');
            if head.is_empty() { path[..path.len() - path.trim_start_matches('/').len()].to_string() } else { head.to_string() }
        }
    }
}

/// Path(path).mkdir(parents=True, exist_ok=True).
pub fn mkdir_parents(path: &str) -> Result<(), OsError> {
    let os = |err: &std::io::Error| OsError::from_io(err, Some(path));
    let is_dir = || std::path::Path::new(path).is_dir();
    match std::fs::create_dir(path) {
        Ok(()) => Ok(()),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
            let parent = parent(path);
            if parent == path {
                return Err(os(&err));
            }
            mkdir_parents(&parent)?;
            match std::fs::create_dir(path) {
                Ok(()) => Ok(()),
                Err(err) if err.kind() != std::io::ErrorKind::NotFound && is_dir() => Ok(()),
                Err(err) => Err(os(&err)),
            }
        }
        Err(_) if is_dir() => Ok(()),
        Err(err) => Err(os(&err)),
    }
}
