//! Desktop side effects (votype/desktop.py): typing text into the focused window, and notifications (X11).
//!
//! Typing: when the focused window is a Kitty window whose instance has a remote-control socket, the text goes
//! through `kitty @ send-text` (exact, no clipboard involved), as a bracketed paste if the program enabled it, in
//! pieces cut between characters (see kitty_chunks). Otherwise the text is pasted through the clipboard with an
//! xdotool key press (ctrl+shift+v in terminals, ctrl+v elsewhere) and the previous clipboard is restored.

use std::os::unix::fs::FileTypeExt;
use std::time::{Duration, Instant};

use serde_json::Value;

use crate::error::Error;
use crate::logging;
use crate::py::{self, OsError};
use crate::py_unicode::MARKS;
use crate::pyjson::{self, type_name};
use crate::subprocess::{self, Input, Output, RunError};

const LOGGER: &str = "votype.desktop";
const COMMAND_TIMEOUT: Duration = Duration::from_secs(5);
/// How often set_clipboard reads the clipboard back.
const CLIPBOARD_POLL: Duration = Duration::from_millis(10);
const PASTE_SETTLE: Duration = Duration::from_millis(200);
const NOTIFY_EXPIRE_MS: &str = "4000";
/// `kitty @ send-text --stdin` cuts its input every 2048 bytes (1024 in older clients) wherever that falls, and
/// kitty wraps each cut in its own bracketed paste. Pieces no longer than this are never cut again.
pub const KITTY_CHUNK_BYTES: usize = 1024;
const ZERO_WIDTH_JOINER: char = '\u{200d}';
const TERMINAL_WM_CLASSES: [&str; 13] = [
    "kitty", "gnome-terminal", "konsole", "xterm", "alacritty", "tilix", "terminator", "urxvt", "rxvt",
    "xfce4-terminal", "mate-terminal", "wezterm", "foot",
];

/// TypingError (an OSError subclass): the text could not be typed into the focused window. It is the only
/// OSError here without an errno.
fn typing_error(message: String) -> Error {
    Error::Os(OsError::plain(message))
}

/// Run a tool and return its stdout (UTF-8, bad bytes replaced). Python's desktop._run.
fn run(argv: &[&str], input: Option<&[u8]>) -> Result<String, Error> {
    let stdin = match input {
        Some(bytes) => Input::Bytes(bytes),
        None => Input::Inherit,
    };
    match subprocess::run(argv, stdin, Output::Capture, Output::Capture, Some(COMMAND_TIMEOUT)) {
        Ok(done) if done.returncode == 0 => Ok(String::from_utf8_lossy(&done.stdout).into_owned()),
        Ok(done) => {
            let stderr = String::from_utf8_lossy(&done.stderr);
            let detail = py::strip(&stderr);
            let detail = if detail.is_empty() { done.returncode.to_string() } else { detail.to_string() };
            let head = argv[..argv.len().min(3)].join(" ");
            Err(typing_error(format!("{head} failed: {detail}")))
        }
        Err(RunError::Spawn(err)) if err.raw_os_error() == Some(libc::ENOENT) => {
            Err(typing_error(format!("{} is not installed", argv[0])))
        }
        Err(RunError::Spawn(err)) => Err(Error::Os(subprocess::spawn_error(&err, argv[0]))),
        Err(RunError::Timeout) => Err(typing_error(format!("{} timed out", argv[0]))),
    }
}

/// True if the clipboard serves exactly `wanted` now (`xclip -o` waits at most `timeout` for its owner).
fn clipboard_holds(wanted: &[u8], timeout: Duration) -> Result<bool, Error> {
    let argv = ["xclip", "-selection", "clipboard", "-o"];
    match subprocess::run(&argv, Input::Null, Output::Capture, Output::Capture, Some(timeout)) {
        Ok(done) => Ok(done.returncode == 0 && done.stdout == wanted),
        Err(RunError::Spawn(err)) if err.raw_os_error() == Some(libc::ENOENT) => {
            Err(typing_error("xclip is not installed".to_string()))
        }
        Err(RunError::Spawn(err)) => Err(Error::Os(subprocess::spawn_error(&err, argv[0]))),
        Err(RunError::Timeout) => Ok(false),
    }
}

/// Put `text` on the clipboard; returns once the clipboard holds it.
///
/// xclip's parent exits before its child has taken the clipboard (xclip 0.13): on a busy CPU a paste right after
/// xclip returned found no clipboard and pasted nothing (bd voice_input-dhw.8). So the clipboard is read back until
/// it serves exactly these bytes.
fn set_clipboard(text: &str) -> Result<(), Error> {
    let wanted = text.as_bytes();
    hand_to_xclip(wanted)?;
    let deadline = Instant::now() + COMMAND_TIMEOUT;
    while !clipboard_holds(wanted, deadline.saturating_duration_since(Instant::now()))? {
        if Instant::now() >= deadline {
            return Err(typing_error("xclip did not take the clipboard".to_string()));
        }
        std::thread::sleep(CLIPBOARD_POLL);
    }
    Ok(())
}

/// Hand `data` to xclip, which forks a child that keeps serving the clipboard after we return. Its stdout and
/// stderr must not be pipes (we would wait until the next clipboard owner replaces the child): stderr goes to a
/// file that is read only on failure.
fn hand_to_xclip(data: &[u8]) -> Result<(), Error> {
    use std::io::{Read, Seek};
    let argv = ["xclip", "-selection", "clipboard"];
    let mut stderr = crate::tempfile::temporary_file()?;
    let child_stderr = stderr.try_clone().map_err(|err| Error::Os(OsError::from_io(&err, None)))?;
    let result = subprocess::run(&argv, Input::Bytes(data), Output::Null, Output::File(child_stderr),
                                 Some(COMMAND_TIMEOUT));
    match result {
        Ok(done) if done.returncode == 0 => Ok(()),
        Ok(done) => {
            let mut bytes = Vec::new();
            let _ = stderr.seek(std::io::SeekFrom::Start(0));
            let _ = stderr.read_to_end(&mut bytes);
            let text = String::from_utf8_lossy(&bytes);
            let detail = py::strip(&text);
            let detail = if detail.is_empty() { done.returncode.to_string() } else { detail.to_string() };
            Err(typing_error(format!("xclip failed: {detail}")))
        }
        Err(RunError::Spawn(err)) if err.raw_os_error() == Some(libc::ENOENT) => {
            Err(typing_error("xclip is not installed".to_string()))
        }
        Err(RunError::Spawn(err)) => Err(Error::Os(subprocess::spawn_error(&err, argv[0]))),
        Err(RunError::Timeout) => Err(typing_error("xclip timed out".to_string())),
    }
}

fn in_ranges(ch: char, ranges: &[(u32, u32)]) -> bool {
    let cp = ch as u32;
    ranges
        .binary_search_by(|&(lo, hi)| {
            if hi < cp {
                std::cmp::Ordering::Less
            } else if lo > cp {
                std::cmp::Ordering::Greater
            } else {
                std::cmp::Ordering::Equal
            }
        })
        .is_ok()
}

/// True if `ch` belongs to the same user-perceived character as `before`: CRLF, a combining mark or variation
/// selector, an emoji skin tone, or either side of a zero-width joiner.
fn joins_previous(before: char, ch: char) -> bool {
    (before, ch) == ('\r', '\n')
        || before == ZERO_WIDTH_JOINER
        || ch == ZERO_WIDTH_JOINER
        || in_ranges(ch, MARKS)
        || ('\u{1f3fb}'..='\u{1f3ff}').contains(&ch)
}

fn user_perceived_characters(text: &str) -> Vec<&str> {
    let mut sequences = Vec::new();
    let mut start = 0;
    let mut previous: Option<char> = None;
    for (i, ch) in text.char_indices() {
        if let Some(before) = previous {
            if !joins_previous(before, ch) {
                sequences.push(&text[start..i]);
                start = i;
            }
        }
        previous = Some(ch);
    }
    if !text.is_empty() {
        sequences.push(&text[start..]);
    }
    sequences
}

/// `text` in pieces of at most `limit` UTF-8 bytes, cut only between characters and, where possible, not inside a
/// user-perceived character (CRLF, combining sequence, emoji sequence).
pub fn kitty_chunks(text: &str, limit: usize) -> Vec<String> {
    let mut pieces = Vec::new();
    let mut piece = String::new();
    for sequence in user_perceived_characters(text) {
        if !piece.is_empty() && piece.len() + sequence.len() > limit {
            pieces.push(std::mem::take(&mut piece));
        }
        if sequence.len() <= limit {
            piece.push_str(sequence);
            continue;
        }
        for ch in sequence.chars() {
            // one sequence longer than a piece: cut it between its characters
            if piece.len() + ch.len_utf8() > limit {
                pieces.push(std::mem::take(&mut piece));
            }
            piece.push(ch);
        }
    }
    if !piece.is_empty() {
        pieces.push(piece);
    }
    pieces
}

fn no_get(value: &Value) -> Error {
    Error::unexpected("AttributeError", format!("'{}' object has no attribute 'get'", type_name(value)))
}

/// Iterating a JSON value as Python does: a list's items, a dict's keys, a str's characters; others raise.
fn py_iter(value: &Value) -> Result<Vec<Value>, Error> {
    match value {
        Value::Array(items) => Ok(items.clone()),
        Value::Object(map) => Ok(map.keys().map(|k| Value::String(k.clone())).collect()),
        Value::String(text) => Ok(text.chars().map(|c| Value::String(c.to_string())).collect()),
        other => Err(Error::unexpected("TypeError", format!("'{}' object is not iterable", type_name(other)))),
    }
}

/// dict.get(key) on a JSON value that must be a dict (AttributeError otherwise).
fn get<'a>(value: &'a Value, key: &str) -> Result<Option<&'a Value>, Error> {
    match value {
        Value::Object(map) => Ok(map.get(key)),
        other => Err(no_get(other)),
    }
}


/// A Python int in canonical decimal form ("-12", "0").
fn canonical_int(negative: bool, digits: &str) -> String {
    let digits = digits.trim_start_matches('0');
    match (digits.is_empty(), negative) {
        (true, _) => "0".to_string(),
        (false, true) => format!("-{digits}"),
        (false, false) => digits.to_string(),
    }
}

/// int(text) for a window id: sign, decimal digits (any script), single underscores between digits, surrounding
/// whitespace. None where Python raises ValueError.
fn py_int(text: &str) -> Option<String> {
    let text = py::strip(text);
    let (negative, body) = match text.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, text.strip_prefix('+').unwrap_or(text)),
    };
    let mut digits = String::new();
    let mut last_underscore = true; // no leading underscore
    for ch in body.chars() {
        if ch == '_' {
            if last_underscore {
                return None;
            }
            last_underscore = true;
        } else {
            digits.push(char::from_digit(py::decimal_value(ch)?, 10)?);
            last_underscore = false;
        }
    }
    if digits.is_empty() || last_underscore {
        return None;
    }
    Some(canonical_int(negative, &digits))
}

/// value == x_window_id (an int, canonical text) as Python compares them: equal ints, an integral float of the
/// same value, True == 1 and False == 0.
fn equals_int(value: Option<&Value>, x_window_id: &str) -> bool {
    match value {
        Some(Value::Bool(b)) => x_window_id == if *b { "1" } else { "0" },
        Some(number @ Value::Number(n)) if type_name(number) == "float" => {
            let f: f64 = n.to_string().parse().unwrap_or(f64::NAN);
            f.is_finite() && f.fract() == 0.0 && canonical_float_int(f) == x_window_id
        }
        Some(Value::Number(n)) => {
            let text = n.to_string();
            match text.strip_prefix('-') {
                Some(digits) => canonical_int(true, digits) == x_window_id,
                None => canonical_int(false, &text) == x_window_id,
            }
        }
        _ => false,
    }
}

/// An integral float as its exact int text.
fn canonical_float_int(f: f64) -> String {
    let text = format!("{:.0}", f.abs());
    canonical_int(f < 0.0, &text)
}

/// The Kitty window id to type into: the active window of the active tab in the OS window whose X11 id is
/// `x_window_id` (from `kitty @ ls`), as `id:` text; None when there is none.
fn kitty_window_for(kitty_ls: &Value, x_window_id: &str) -> Result<Option<String>, Error> {
    let Value::Array(os_windows) = kitty_ls else { return Ok(None) };
    for os_window in os_windows {
        if !os_window.is_object() || !equals_int(os_window.get("platform_window_id"), x_window_id) {
            continue;
        }
        let tabs = os_window.get("tabs").cloned().unwrap_or(Value::Array(Vec::new()));
        for tab in py_iter(&tabs)? {
            if !pyjson::truthy(get(&tab, "is_active")?) {
                continue;
            }
            let windows = get(&tab, "windows")?.cloned().unwrap_or(Value::Array(Vec::new()));
            for window in py_iter(&windows)? {
                if !pyjson::truthy(get(&window, "is_active")?) {
                    continue;
                }
                // isinstance(id, int): an int, or a bool (f"id:{True}" is "id:True")
                match get(&window, "id")? {
                    Some(Value::Bool(b)) => return Ok(Some(if *b { "True" } else { "False" }.to_string())),
                    Some(id @ Value::Number(n)) if type_name(id) == "int" => return Ok(Some(int_text(n))),
                    _ => {}
                }
            }
        }
    }
    Ok(None)
}

/// str() of a JSON int ("-0" and "007" do not occur in JSON, but "-0" does: Python prints 0).
fn int_text(n: &serde_json::Number) -> String {
    let text = n.to_string();
    match text.strip_prefix('-') {
        Some(digits) => canonical_int(true, digits),
        None => canonical_int(false, &text),
    }
}

/// Types text into the focused window (Python's XdotoolTyper).
pub struct XdotoolTyper;

impl XdotoolTyper {
    pub fn type_text(&self, text: &str) -> Result<(), Error> {
        let output = run(&["xdotool", "getactivewindow"], None)?;
        let window = py::strip(&output).to_string();
        let wm_class = wm_class(&window)?;
        if wm_class.contains("kitty") && kitty_send_text(&window, text)? {
            return Ok(());
        }
        paste(text, TERMINAL_WM_CLASSES.iter().any(|name| wm_class.contains(name)))
    }
}

fn wm_class(window: &str) -> Result<String, Error> {
    match run(&["xprop", "-id", window, "WM_CLASS"], None) {
        Ok(text) => Ok(text.to_lowercase()),
        Err(Error::Os(err)) if err.errno.is_none() => {
            logging::warning(LOGGER, &format!("could not read WM_CLASS: {err}"));
            Ok(String::new())
        }
        Err(other) => Err(other),
    }
}

/// Send to the Kitty window inside the X-focused OS window; false if that is not possible.
fn kitty_send_text(window: &str, text: &str) -> Result<bool, Error> {
    let pid = match run(&["xdotool", "getwindowpid", window], None) {
        Ok(output) => py::strip(&output).to_string(),
        Err(Error::Os(err)) if err.errno.is_none() => {
            logging::warning(LOGGER, &format!("could not get the Kitty window's PID: {err}"));
            return Ok(false);
        }
        Err(other) => return Err(other),
    };
    let kitty_socket = py::path_str(&format!("/tmp/kitty-socket-{pid}"));
    let is_socket = std::fs::metadata(&kitty_socket).is_ok_and(|meta| meta.file_type().is_socket());
    if !is_socket {
        return Ok(false);
    }
    let to = format!("unix:{kitty_socket}");
    let remote = ["kitty", "@", "--to", to.as_str()];
    let listed = match run(&[&remote[..], &["ls"]].concat(), None) {
        Ok(output) => output,
        Err(Error::Os(err)) if err.errno.is_none() => {
            logging::warning(LOGGER, &format!("kitty ls failed, falling back to paste: {err}"));
            return Ok(false);
        }
        Err(other) => return Err(other),
    };
    // json.loads of a str: a leading BOM is an error there
    let Some(parsed) = pyjson::loads(listed.as_bytes()).filter(|_| !listed.starts_with('\u{feff}')) else {
        logging::warning(LOGGER, "kitty ls failed, falling back to paste: kitty ls printed no JSON");
        return Ok(false);
    };
    let Some(x_window_id) = py_int(window) else {
        logging::warning(LOGGER, &format!(
            "kitty ls failed, falling back to paste: invalid literal for int() with base 10: {}", py::repr(window)));
        return Ok(false);
    };
    let Some(target) = kitty_window_for(&parsed, &x_window_id)? else {
        logging::warning(LOGGER, &format!("no Kitty window matches X window {window}, falling back to paste"));
        return Ok(false);
    };
    // --stdin sends the text as is, with no escape interpretation. --bracketed-paste=auto wraps each piece in paste
    // brackets when the program asked for them, so its newlines are pasted text, not Enter.
    let matcher = format!("id:{target}");
    let send = [&remote[..], &["send-text", "--match", matcher.as_str(), "--bracketed-paste=auto", "--stdin"]].concat();
    let pieces = kitty_chunks(text, KITTY_CHUNK_BYTES);
    for (sent, piece) in pieces.iter().enumerate() {
        match run(&send, Some(piece.as_bytes())) {
            Ok(_) => {}
            Err(Error::Os(err)) if err.errno.is_none() => {
                if sent == 0 {
                    logging::warning(LOGGER, &format!("kitty send-text failed, falling back to paste: {err}"));
                    return Ok(false);
                }
                // Pasting now would type the pieces already sent a second time.
                return Err(typing_error(format!(
                    "kitty send-text failed after {sent} of {} pieces: {err}", pieces.len())));
            }
            Err(other) => return Err(other),
        }
    }
    logging::info(LOGGER, &format!("typed via kitty send-text ({kitty_socket}, window id:{target})"));
    Ok(true)
}

fn paste(text: &str, terminal: bool) -> Result<(), Error> {
    let previous = match run(&["xclip", "-selection", "clipboard", "-o"], None) {
        Ok(previous) => Some(previous),
        // empty or non-text clipboard: nothing to restore
        Err(Error::Os(err)) if err.errno.is_none() => None,
        Err(other) => return Err(other),
    };
    set_clipboard(text)?;
    run(&["xdotool", "key", "--clearmodifiers", if terminal { "ctrl+shift+v" } else { "ctrl+v" }], None)?;
    std::thread::sleep(PASTE_SETTLE);
    if let Some(previous) = previous.filter(|p| !p.is_empty()) {
        set_clipboard(&previous)?;
    }
    logging::info(LOGGER, &format!("typed via clipboard paste ({})", if terminal { "terminal" } else { "GUI" }));
    Ok(())
}

/// Desktop notification plus a log line with the same full text (Python's NotifySendNotifier).
#[derive(Clone)]
pub struct NotifySendNotifier {
    pub title: String,
}

impl NotifySendNotifier {
    pub fn notify(&self, message: &str, urgent: bool) {
        let level = if urgent { logging::Level::Error } else { logging::Level::Info };
        logging::log(level, LOGGER, &format!("notify: {message}"));
        let argv = ["notify-send", "-a", &self.title, "-u", if urgent { "critical" } else { "normal" }, "-t",
                    NOTIFY_EXPIRE_MS, &self.title, message];
        match subprocess::run(&argv, Input::Inherit, Output::Capture, Output::Capture, Some(COMMAND_TIMEOUT)) {
            Ok(_) => {}
            Err(RunError::Spawn(err)) => {
                logging::warning(LOGGER, &format!("notify-send failed: {}", subprocess::spawn_error(&err, argv[0])));
            }
            Err(RunError::Timeout) => logging::warning(LOGGER, &format!(
                "notify-send failed: {}", subprocess::timeout_text(&argv, "5.0"))),
        }
    }
}
