//! The Super+R hotkey (votype/hotkey.py): a GNOME custom keybinding that runs the installed `votype toggle`.
//!
//! The daemon adds the binding every time it starts, and only when the user has no custom keybinding for votype
//! yet and Super+R is free; it never changes an existing binding. Settings are read and written with the
//! `gsettings` command.

use std::time::Duration;

use crate::py;
use crate::subprocess::{self, Input, Output, RunError};

const MEDIA_KEYS: &str = "org.gnome.settings-daemon.plugins.media-keys";
const CUSTOM_KEYBINDINGS: &str = "custom-keybindings";
const CUSTOM_SCHEMA: &str = "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding";
const VOTYPE_PATH: &str = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/votype/";
const TOGGLE_COMMAND: &str = "/usr/bin/votype toggle";
const TOGGLE_BINDING: &str = "<Super>r";
const TOGGLE_NAME: &str = "Votype";
const GSETTINGS_TIMEOUT: Duration = Duration::from_secs(10);

/// subprocess.run(["gsettings", ...], capture_output=True, text=True, timeout=10): stdout stripped, or the text
/// of the error ensure_toggle_hotkey reports.
fn gsettings(args: &[&str]) -> Result<String, String> {
    let argv: Vec<&str> = std::iter::once("gsettings").chain(args.iter().copied()).collect();
    let done = match subprocess::run(&argv, Input::Inherit, Output::Capture, Output::Capture, Some(GSETTINGS_TIMEOUT)) {
        Ok(done) => done,
        Err(RunError::Spawn(err)) => return Err(subprocess::spawn_error(&err, "gsettings").to_string()),
        Err(RunError::Timeout) => return Err(subprocess::timeout_text(&argv, "10")),
    };
    let text = |bytes: &[u8]| -> Result<String, String> {
        let decoded = std::str::from_utf8(bytes).map_err(|err| py::utf8_error_text(bytes, &err))?;
        Ok(decoded.replace("\r\n", "\n").replace('\r', "\n")) // text mode: universal newlines
    };
    let stdout = text(&done.stdout)?;
    let stderr = text(&done.stderr)?;
    if done.returncode != 0 {
        return Err(format!("gsettings {}: {}", args.join(" "), py::strip(&stderr)));
    }
    Ok(py::strip(&stdout).to_string())
}

/// A value gsettings prints (GVariant text), read as a Python literal: strings and lists of them.
#[derive(Debug, Clone)]
enum Literal {
    Str(String),
    List(Vec<Literal>),
}

const MALFORMED: &str = "malformed node or string on line 1";

struct LiteralParser<'a> {
    chars: std::iter::Peekable<std::str::Chars<'a>>,
}

impl LiteralParser<'_> {
    fn skip_space(&mut self) {
        while self.chars.peek().is_some_and(|c| matches!(c, ' ' | '\t' | '\n' | '\r' | '\x0c')) {
            self.chars.next();
        }
    }

    fn value(&mut self) -> Result<Literal, String> {
        self.skip_space();
        match self.chars.peek() {
            Some('[') => {
                self.chars.next();
                let mut items = Vec::new();
                loop {
                    self.skip_space();
                    if self.chars.peek() == Some(&']') {
                        self.chars.next();
                        return Ok(Literal::List(items));
                    }
                    items.push(self.value()?);
                    self.skip_space();
                    match self.chars.next() {
                        Some(',') => {}
                        Some(']') => return Ok(Literal::List(items)),
                        _ => return Err("invalid syntax (<unknown>, line 1)".to_string()),
                    }
                }
            }
            Some('\'') | Some('"') => {
                let mut text = String::new();
                // adjacent string literals concatenate
                while let Some(&quote @ ('\'' | '"')) = self.chars.peek() {
                    self.chars.next();
                    text.push_str(&self.string(quote)?);
                    self.skip_space();
                }
                Ok(Literal::Str(text))
            }
            _ => Err(MALFORMED.to_string()),
        }
    }

    fn hex(&mut self, digits: usize) -> Result<u32, String> {
        let mut value = 0u32;
        for _ in 0..digits {
            let digit = self.chars.next().and_then(|c| c.to_digit(16)).ok_or_else(|| {
                "(unicode error) 'unicodeescape' codec can't decode bytes: truncated escape".to_string()
            })?;
            value = value * 16 + digit;
        }
        Ok(value)
    }

    fn string(&mut self, quote: char) -> Result<String, String> {
        let mut text = String::new();
        loop {
            let Some(ch) = self.chars.next() else {
                return Err("unterminated string literal (detected at line 1) (<unknown>, line 1)".to_string());
            };
            if ch == quote {
                return Ok(text);
            }
            if ch != '\\' {
                text.push(ch);
                continue;
            }
            let Some(escaped) = self.chars.next() else { continue };
            match escaped {
                '\n' => {}
                '\\' | '\'' | '"' => text.push(escaped),
                'a' => text.push('\x07'),
                'b' => text.push('\x08'),
                'f' => text.push('\x0c'),
                'n' => text.push('\n'),
                'r' => text.push('\r'),
                't' => text.push('\t'),
                'v' => text.push('\x0b'),
                'x' | 'u' | 'U' => {
                    let digits = match escaped { 'x' => 2, 'u' => 4, _ => 8 };
                    let code = self.hex(digits)?;
                    text.push(char::from_u32(code).ok_or_else(|| {
                        "(unicode error) 'unicodeescape' codec can't decode bytes: illegal Unicode character".to_string()
                    })?);
                }
                '0'..='7' => {
                    let mut code = escaped.to_digit(8).unwrap_or(0);
                    for _ in 0..2 {
                        match self.chars.peek().and_then(|c| c.to_digit(8)) {
                            Some(d) => {
                                code = code * 8 + d;
                                self.chars.next();
                            }
                            None => break,
                        }
                    }
                    text.push(char::from_u32(code).unwrap_or('\u{fffd}'));
                }
                other => {
                    text.push('\\');
                    text.push(other);
                }
            }
        }
    }
}

/// ast.literal_eval of gsettings' output.
fn literal_eval(text: &str) -> Result<Literal, String> {
    let mut parser = LiteralParser { chars: text.chars().peekable() };
    let value = parser.value()?;
    parser.skip_space();
    if parser.chars.next().is_some() {
        return Err("invalid syntax (<unknown>, line 1)".to_string());
    }
    Ok(value)
}

/// A setting's value; "@as []" is the empty list.
fn get(schema: &str, key: &str) -> Result<Literal, String> {
    let text = gsettings(&["get", schema, key])?;
    if text == "@as []" {
        return Ok(Literal::List(Vec::new()));
    }
    literal_eval(&text)
}

fn get_str(schema: &str, key: &str) -> Result<String, String> {
    match get(schema, key)? {
        Literal::Str(text) => Ok(text),
        Literal::List(_) => Err(MALFORMED.to_string()), // the schema's keys are strings
    }
}

/// `for path in paths`: a list's items, or a string's characters.
fn items(value: Literal) -> Result<Vec<String>, String> {
    match value {
        Literal::Str(text) => Ok(text.chars().map(String::from).collect()),
        Literal::List(items) => items
            .into_iter()
            .map(|item| match item {
                Literal::Str(text) => Ok(text),
                Literal::List(_) => Err(MALFORMED.to_string()),
            })
            .collect(),
    }
}

fn gvariant_string(value: &str) -> String {
    format!("'{}'", value.replace('\\', "\\\\").replace('\'', "\\'"))
}

/// shlex.split (POSIX mode); None where it raises ValueError (an unclosed quote, a trailing backslash).
fn shlex_split(command: &str) -> Option<Vec<String>> {
    let mut words = Vec::new();
    let mut word: Option<String> = None;
    let mut chars = command.chars();
    while let Some(ch) = chars.next() {
        match ch {
            ' ' | '\t' | '\r' | '\n' => {
                if let Some(w) = word.take() {
                    words.push(w);
                }
            }
            '\\' => word.get_or_insert_with(String::new).push(chars.next()?),
            '\'' => {
                let w = word.get_or_insert_with(String::new);
                loop {
                    match chars.next()? {
                        '\'' => break,
                        c => w.push(c),
                    }
                }
            }
            '"' => {
                let w = word.get_or_insert_with(String::new);
                loop {
                    match chars.next()? {
                        '"' => break,
                        '\\' => {
                            let next = chars.next()?;
                            if !matches!(next, '"' | '\\') {
                                w.push('\\');
                            }
                            w.push(next);
                        }
                        c => w.push(c),
                    }
                }
            }
            c => word.get_or_insert_with(String::new).push(c),
        }
    }
    if let Some(w) = word {
        words.push(w);
    }
    Some(words)
}

fn runs_votype(command: &str) -> bool {
    match shlex_split(command) {
        Some(words) => words.first().is_some_and(|first| first.rsplit('/').next() == Some("votype")),
        None => false,
    }
}

fn ensure(paths_value: Literal) -> Result<String, String> {
    let paths = items(paths_value)?;
    for path in &paths {
        let schema = format!("{CUSTOM_SCHEMA}:{path}");
        let command = get_str(&schema, "command")?;
        let binding = get_str(&schema, "binding")?;
        if runs_votype(&command) {
            let key = if binding.is_empty() { "no key" } else { &binding };
            return Ok(format!("hotkey kept: {key} -> {command} ({path})"));
        }
        if binding.to_lowercase() == TOGGLE_BINDING.to_lowercase() {
            return Ok(format!("hotkey not set: {TOGGLE_BINDING} already runs {} ({path})", py::repr(&command)));
        }
    }
    let schema = format!("{CUSTOM_SCHEMA}:{VOTYPE_PATH}");
    for (key, value) in [("name", TOGGLE_NAME), ("command", TOGGLE_COMMAND), ("binding", TOGGLE_BINDING)] {
        gsettings(&["set", &schema, key, &gvariant_string(value)])?;
    }
    let all: Vec<String> = paths.iter().map(String::as_str).chain([VOTYPE_PATH]).map(gvariant_string).collect();
    gsettings(&["set", MEDIA_KEYS, CUSTOM_KEYBINDINGS, &format!("[{}]", all.join(", "))])?;
    Ok(format!("hotkey set: {TOGGLE_BINDING} -> {TOGGLE_COMMAND} ({VOTYPE_PATH})"))
}

/// Bind Super+R to `/usr/bin/votype toggle` unless a votype binding exists; return what was done.
pub fn ensure_toggle_hotkey() -> String {
    match get(MEDIA_KEYS, CUSTOM_KEYBINDINGS).and_then(ensure) {
        Ok(done) => done,
        Err(reason) => format!("hotkey not set: {reason}"),
    }
}
