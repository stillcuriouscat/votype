//! One line of terminal input with pre-filled text: Python's `input(prompt)` with `readline.set_pre_input_hook`
//! (`readline.insert_text` + `readline.redisplay`), as votype/setup.py uses it.
//!
//! The line editor is the system GNU Readline (libreadline.so.8), the library Python's readline module links, and
//! it is driven with the calls CPython 3.12 makes (Modules/readline.c: setup_readline, call_readline,
//! readline_until_enter_or_signal; Python/bltinmodule.c: builtin_input), so editing keys, the bytes written to the
//! terminal, Ctrl-C and Ctrl-D behave as in the Python package. As in Python, Readline is used only when stdin
//! and stdout are both terminals; otherwise the prompt is written and a plain line is read (no pre-fill).

use std::ffi::{CStr, CString, c_char, c_int, c_void};
use std::io::Write;
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, Ordering};

use crate::error::Error;
use crate::py::{self, OsError};

#[repr(C)]
struct KeymapEntry {
    kind: c_char,
    function: *mut c_void,
}

#[repr(C)]
struct HistEntry {
    line: *mut c_char,
    timestamp: *mut c_char,
    data: *mut c_void,
}

type CommandFn = unsafe extern "C" fn(c_int, c_int) -> c_int;

#[link(name = "readline")]
unsafe extern "C" {
    static mut rl_readline_name: *const c_char;
    static mut rl_catch_signals: c_int;
    static mut rl_instream: *mut libc::FILE;
    static mut rl_outstream: *mut libc::FILE;
    static mut rl_pre_input_hook: Option<unsafe extern "C" fn() -> c_int>;
    static mut rl_attempted_completion_function:
        Option<unsafe extern "C" fn(*const c_char, c_int, c_int) -> *mut *mut c_char>;
    static mut rl_completer_word_break_characters: *const c_char;
    static mut rl_completion_append_character: c_int;
    static mut rl_completion_suppress_append: c_int;
    static mut emacs_meta_keymap: KeymapEntry;
    static history_length: c_int;
    fn rl_initialize() -> c_int;
    fn rl_variable_bind(name: *const c_char, value: *const c_char) -> c_int;
    fn rl_bind_key(key: c_int, function: CommandFn) -> c_int;
    fn rl_bind_key_in_map(key: c_int, function: CommandFn, map: *mut KeymapEntry) -> c_int;
    fn rl_insert(count: c_int, key: c_int) -> c_int;
    fn rl_complete(count: c_int, key: c_int) -> c_int;
    fn rl_prep_terminal(meta: c_int);
    fn rl_callback_handler_install(prompt: *const c_char, handler: unsafe extern "C" fn(*mut c_char));
    fn rl_callback_read_char();
    fn rl_callback_handler_remove();
    fn rl_callback_sigcleanup();
    fn rl_free_line_state();
    fn rl_cleanup_after_signal();
    fn rl_resize_terminal();
    fn rl_insert_text(text: *const c_char) -> c_int;
    fn rl_redisplay();
    fn using_history();
    fn add_history(line: *const c_char);
    fn history_get(offset: c_int) -> *mut HistEntry;
}

unsafe extern "C" {
    // glibc's standard streams: Python passes these to its readline function (PyOS_Readline(stdin, stdout, ...)).
    static mut stdin: *mut libc::FILE;
    static mut stdout: *mut libc::FILE;
}

/// What one `input()` call ended with.
pub enum Input {
    Line(String),
    /// EOFError: Ctrl-D on an empty line, or the end of stdin.
    Eof,
    /// KeyboardInterrupt: Ctrl-C while the line was being edited.
    Interrupted,
}

// The pre-filled text the pre-input hook inserts (readline.set_pre_input_hook).
static PREFILL: Mutex<Option<CString>> = Mutex::new(None);
// The line the callback handler received: None while reading, Some(None) at EOF.
static COMPLETED: Mutex<Option<Option<Vec<u8>>>> = Mutex::new(None);
static INITIALIZED: AtomicBool = AtomicBool::new(false);
static STREAMS_SET: AtomicBool = AtomicBool::new(false);
static SIGWINCH_RECEIVED: AtomicBool = AtomicBool::new(false);
// SIGINT handling (catch_interrupt): inside the line editor Ctrl-C sets INTERRUPTED; anywhere else the handler
// writes the text given to catch_interrupt and exits 1, as Python's KeyboardInterrupt ends the caller there.
static IN_LINE: AtomicBool = AtomicBool::new(false);
static INTERRUPTED: AtomicBool = AtomicBool::new(false);
static mut OUTSIDE_TEXT_RAW: (*const u8, usize) = (std::ptr::null(), 0);
// Leftover bytes of a plain (no Readline) read past the end of the line.
static PLAIN_PENDING: Mutex<Vec<u8>> = Mutex::new(Vec::new());

// CPython: completer_word_break_characters, "all nonalphanums except '.'".
const WORD_BREAK: &CStr = c" \t\n`~!@#$%^&*()-=+[{]}\\|;:'\",<>/?";
// PEP 538: a C or POSIX LC_CTYPE is coerced to the first of these that exists.
const COERCION_TARGETS: [&CStr; 3] = [c"C.UTF-8", c"C.utf8", c"UTF-8"];

extern "C" fn on_sigint(_: c_int) {
    if IN_LINE.load(Ordering::SeqCst) {
        INTERRUPTED.store(true, Ordering::SeqCst);
        return;
    }
    // SAFETY: write(2) and _exit(2) are async-signal-safe; OUTSIDE_TEXT_RAW points to 'static bytes.
    unsafe {
        let (text, len) = OUTSIDE_TEXT_RAW;
        if !text.is_null() {
            libc::write(libc::STDOUT_FILENO, text.cast(), len);
        }
        libc::_exit(1);
    }
}

extern "C" fn on_sigwinch(_: c_int) {
    SIGWINCH_RECEIVED.store(true, Ordering::SeqCst);
}

fn set_handler(signal: c_int, handler: libc::sighandler_t, flags: c_int) {
    // SAFETY: a zeroed sigaction with a handler and an empty mask is valid.
    unsafe {
        let mut action: libc::sigaction = std::mem::zeroed();
        action.sa_sigaction = handler;
        action.sa_flags = flags;
        libc::sigemptyset(&mut action.sa_mask);
        libc::sigaction(signal, &action, std::ptr::null_mut());
    }
}

/// Ctrl-C from now on: inside `input` it ends the line with Input::Interrupted; anywhere else `outside` is written
/// to stdout and the process exits 1 (the caller's `except KeyboardInterrupt`, reached from a blocking call).
/// Like Python's handler, it does not restart interrupted system calls.
pub fn catch_interrupt(outside: &'static [u8]) {
    // SAFETY: written before the handler is installed; the handler only reads it.
    unsafe { OUTSIDE_TEXT_RAW = (outside.as_ptr(), outside.len()) };
    INTERRUPTED.store(false, Ordering::SeqCst);
    set_handler(libc::SIGINT, on_sigint as *const () as libc::sighandler_t, 0);
}

/// Ctrl-C kills the process again (the default), as an uncaught KeyboardInterrupt ends Python.
pub fn default_interrupt() {
    set_handler(libc::SIGINT, libc::SIG_DFL, 0);
}

/// setlocale(LC_CTYPE, "") as Python does at start-up, with its C-locale coercion (PEP 538).
fn set_ctype_locale() {
    // SAFETY: setlocale with valid C strings; its result is read before the next setlocale call.
    unsafe {
        let name = libc::setlocale(libc::LC_CTYPE, c"".as_ptr());
        let current = if name.is_null() { c"C" } else { CStr::from_ptr(name) };
        let all_set = std::env::var_os("LC_ALL").is_some_and(|v| !v.is_empty());
        let coerce = std::env::var_os("PYTHONCOERCECLOCALE").is_none_or(|v| v != "0");
        if (current == c"C" || current == c"POSIX") && !all_set && coerce {
            for target in COERCION_TARGETS {
                if !libc::setlocale(libc::LC_CTYPE, target.as_ptr()).is_null() {
                    break;
                }
            }
        }
    }
}

unsafe extern "C" fn flex_complete(_text: *const c_char, _start: c_int, _end: c_int) -> *mut *mut c_char {
    // Python's completer is None: no matches of its own, so Readline falls back to its filename completion.
    // SAFETY: plain writes of Readline's completion globals, on the thread running Readline.
    unsafe {
        rl_completion_append_character = 0;
        rl_completion_suppress_append = 0;
    }
    std::ptr::null_mut()
}

/// CPython's setup_readline (import readline), once.
fn initialize() {
    if INITIALIZED.swap(true, Ordering::SeqCst) {
        return;
    }
    set_ctype_locale();
    // SAFETY: Readline's documented globals and set-up calls, made once, before any line is read.
    unsafe {
        // The name is what `$if` in an inputrc tests; Python's is "python", so a user's settings apply alike.
        rl_readline_name = c"python".as_ptr();
        using_history();
        rl_bind_key(b'\t' as c_int, rl_insert);
        rl_bind_key_in_map(b'\t' as c_int, rl_complete, &raw mut emacs_meta_keymap);
        rl_bind_key_in_map(0x1b, rl_complete, &raw mut emacs_meta_keymap);
        rl_pre_input_hook = Some(pre_input_hook);
        rl_attempted_completion_function = Some(flex_complete);
        rl_completer_word_break_characters = WORD_BREAK.as_ptr();
        rl_initialize();
        rl_variable_bind(c"enable-bracketed-paste".as_ptr(), c"off".as_ptr());
    }
    // SA_RESTART: a resize never interrupts a service check; the line loop wakes up from ppoll regardless.
    set_handler(libc::SIGWINCH, on_sigwinch as *const () as libc::sighandler_t, libc::SA_RESTART);
}

unsafe extern "C" fn pre_input_hook() -> c_int {
    let prefill = PREFILL.lock().unwrap();
    if let Some(text) = prefill.as_ref() {
        // SAFETY: a NUL-terminated string; Readline copies it into its line buffer.
        unsafe {
            rl_insert_text(text.as_ptr());
            rl_redisplay();
        }
    }
    0
}

unsafe extern "C" fn line_handler(text: *mut c_char) {
    let line = if text.is_null() {
        None
    } else {
        // SAFETY: Readline hands over a malloc'ed NUL-terminated line that the handler owns.
        let bytes = unsafe { CStr::from_ptr(text) }.to_bytes().to_vec();
        unsafe { libc::free(text.cast()) };
        Some(bytes)
    };
    *COMPLETED.lock().unwrap() = Some(line);
    // SAFETY: CPython's rlhandler removes the handler from inside it as well.
    unsafe { rl_callback_handler_remove() };
}

fn c_text(text: &str) -> CString {
    // Python passes C strings: the text ends at a NUL.
    let bytes = text.as_bytes();
    let end = bytes.iter().position(|&b| b == 0).unwrap_or(bytes.len());
    CString::new(&bytes[..end]).expect("no NUL before the end")
}

/// readline_until_enter_or_signal: the line, None at EOF, or Interrupted.
fn read_with_readline(prompt: &CStr) -> Result<Option<Vec<u8>>, ()> {
    // SAFETY: Readline is used from this thread only; the signal mask calls get valid sets.
    unsafe {
        if !STREAMS_SET.swap(true, Ordering::SeqCst) {
            rl_instream = stdin;
            rl_outstream = stdout;
            rl_prep_terminal(1);
        }
        // SIGINT is held back except while waiting for a key, so a Ctrl-C is always seen by the poll below.
        let mut sigint: libc::sigset_t = std::mem::zeroed();
        let mut waiting_mask: libc::sigset_t = std::mem::zeroed();
        libc::sigemptyset(&mut sigint);
        libc::sigaddset(&mut sigint, libc::SIGINT);
        libc::sigprocmask(libc::SIG_BLOCK, &sigint, &mut waiting_mask);
        libc::sigdelset(&mut waiting_mask, libc::SIGINT);
        IN_LINE.store(true, Ordering::SeqCst);
        *COMPLETED.lock().unwrap() = None;
        rl_catch_signals = 0;
        rl_callback_handler_install(prompt.as_ptr(), line_handler);
        let result = loop {
            if let Some(line) = COMPLETED.lock().unwrap().take() {
                break Ok(line);
            }
            if SIGWINCH_RECEIVED.swap(false, Ordering::SeqCst) {
                rl_resize_terminal();
            }
            let mut fds = libc::pollfd { fd: libc::fileno(rl_instream), events: libc::POLLIN, revents: 0 };
            let ready = libc::ppoll(&mut fds, 1, std::ptr::null(), &waiting_mask);
            if ready > 0 {
                rl_callback_read_char();
            } else if ready < 0 && INTERRUPTED.swap(false, Ordering::SeqCst) {
                rl_free_line_state();
                rl_callback_sigcleanup();
                rl_cleanup_after_signal();
                rl_callback_handler_remove();
                break Err(());
            }
        };
        IN_LINE.store(false, Ordering::SeqCst);
        libc::sigprocmask(libc::SIG_UNBLOCK, &sigint, std::ptr::null_mut());
        result
    }
}

/// call_readline's history rule: a non-empty line is added unless it repeats the last entry.
fn add_to_history(line: &[u8]) {
    if line.is_empty() {
        return;
    }
    // SAFETY: history_get returns null or a valid entry; the line is NUL-terminated.
    unsafe {
        let length = history_length;
        let last: &[u8] = if length > 0 {
            let entry = history_get(length);
            if entry.is_null() || (*entry).line.is_null() { b"" } else { CStr::from_ptr((*entry).line).to_bytes() }
        } else {
            b""
        };
        if line != last {
            let text = CString::new(line).expect("Readline lines hold no NUL");
            add_history(text.as_ptr());
        }
    }
}

fn is_tty(fd: c_int) -> bool {
    // SAFETY: isatty on a file descriptor number.
    unsafe { libc::isatty(fd) == 1 }
}

/// builtin_input's fallback: the prompt on stdout, then one line from stdin (no editing, no pre-fill).
fn read_plain(prompt: &str) -> Result<Option<Vec<u8>>, Error> {
    let mut out = std::io::stdout();
    let _ = out.write_all(prompt.as_bytes());
    let _ = out.flush();
    let mut pending = PLAIN_PENDING.lock().unwrap();
    loop {
        if let Some(end) = pending.iter().position(|&b| b == b'\n') {
            return Ok(Some(pending.drain(..=end).collect()));
        }
        let mut buffer = [0u8; 8192];
        // SAFETY: read into a buffer of the given size.
        let count = unsafe { libc::read(libc::STDIN_FILENO, buffer.as_mut_ptr().cast(), buffer.len()) };
        if count < 0 {
            let err = std::io::Error::last_os_error();
            if err.kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            return Err(Error::Os(OsError::from_io(&err, None)));
        }
        if count == 0 {
            let rest: Vec<u8> = pending.drain(..).collect();
            return Ok(if rest.is_empty() { None } else { Some(rest) });
        }
        pending.extend_from_slice(&buffer[..count as usize]);
    }
}

/// The bytes read as str: strict UTF-8, else the UnicodeDecodeError (a ValueError) text.
fn decode(bytes: Vec<u8>) -> Result<String, Error> {
    String::from_utf8(bytes).map_err(|err| Error::value(py::utf8_error_text(err.as_bytes(), &err.utf8_error())))
}

/// `input(prompt)` with `prefill` already typed in (when Readline is in use): the line without its newline, as
/// str (UTF-8; other bytes raise UnicodeDecodeError, a ValueError).
pub fn input(prompt: &str, prefill: &str) -> Result<Input, Error> {
    let _ = std::io::stdout().flush();
    let _ = std::io::stderr().flush();
    if !(is_tty(libc::STDIN_FILENO) && is_tty(libc::STDOUT_FILENO)) {
        let Some(line) = read_plain(prompt)? else { return Ok(Input::Eof) };
        let text = decode(line)?;
        return Ok(Input::Line(text.strip_suffix('\n').map(String::from).unwrap_or(text)));
    }
    initialize();
    *PREFILL.lock().unwrap() = Some(c_text(prefill));
    let read = read_with_readline(&c_text(prompt));
    *PREFILL.lock().unwrap() = None;
    match read {
        Err(()) => Ok(Input::Interrupted),
        // call_readline returns "" at EOF, and input() raises EOFError for an empty result
        Ok(None) => Ok(Input::Eof),
        Ok(Some(line)) => {
            add_to_history(&line);
            Ok(Input::Line(decode(line)?))
        }
    }
}
