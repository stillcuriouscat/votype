//! json.loads of bytes with Python 3.12's error texts (the C scanner's): the daemon answers a malformed request
//! with "bad request: <the text>", and a client prints it for a malformed reply.
//!
//! Known gaps, all for input no votype client sends: a lone surrogate (from \ud800 or UTF-16/32 input) is read as
//! U+FFFD; NaN, Infinity and -Infinity are read as null; the texts of UTF-16/32 decoding errors are approximate.

use serde_json::{Map, Number, Value};

const MAX_INT_DIGITS: usize = 4300;

/// json.detect_encoding.
fn detect_encoding(b: &[u8]) -> &'static str {
    if b.starts_with(b"\x00\x00\xfe\xff") || b.starts_with(b"\xff\xfe\x00\x00") {
        return "utf-32";
    }
    if b.starts_with(b"\xfe\xff") || b.starts_with(b"\xff\xfe") {
        return "utf-16";
    }
    if b.starts_with(b"\xef\xbb\xbf") {
        return "utf-8-sig";
    }
    if b.len() >= 4 {
        if b[0] == 0 {
            return if b[1] != 0 { "utf-16-be" } else { "utf-32-be" };
        }
        if b[1] == 0 {
            return if b[2] != 0 || b[3] != 0 { "utf-16-le" } else { "utf-32-le" };
        }
    } else if b.len() == 2 {
        if b[0] == 0 {
            return "utf-16-be";
        }
        if b[1] == 0 {
            return "utf-16-le";
        }
    }
    "utf-8"
}

fn truncated(codec: &str, bytes: &[u8], start: usize) -> String {
    if bytes.len() - start == 1 {
        format!("'{codec}' codec can't decode byte 0x{:02x} in position {start}: truncated data", bytes[start])
    } else {
        format!("'{codec}' codec can't decode bytes in position {start}-{}: truncated data", bytes.len() - 1)
    }
}

/// bytes.decode(encoding, "surrogatepass") as json.loads does.
fn decode(raw: &[u8]) -> Result<Vec<char>, String> {
    let encoding = detect_encoding(raw);
    let utf8 = |bytes: &[u8], offset: usize| -> Result<Vec<char>, String> {
        match std::str::from_utf8(bytes) {
            Ok(text) => Ok(text.chars().collect()),
            Err(err) => {
                let text = crate::py::utf8_error_text(bytes, &err);
                Err(if offset == 0 { text } else { text.replace("'utf-8'", "'utf-8-sig'") })
            }
        }
    };
    let units16 = |codec: &str, big: bool, bytes: &[u8]| -> Result<Vec<char>, String> {
        let whole = bytes.len() / 2 * 2;
        let units = bytes[..whole].chunks(2)
            .map(|c| if big { u16::from_be_bytes([c[0], c[1]]) } else { u16::from_le_bytes([c[0], c[1]]) });
        let text: Vec<char> = char::decode_utf16(units).map(|r| r.unwrap_or('\u{fffd}')).collect();
        if whole != bytes.len() {
            return Err(truncated(codec, bytes, whole));
        }
        Ok(text)
    };
    let units32 = |codec: &str, big: bool, bytes: &[u8]| -> Result<Vec<char>, String> {
        let whole = bytes.len() / 4 * 4;
        let mut text = Vec::new();
        for (i, c) in bytes[..whole].chunks(4).enumerate() {
            let word = [c[0], c[1], c[2], c[3]];
            let code = if big { u32::from_be_bytes(word) } else { u32::from_le_bytes(word) };
            if code > 0x10ffff {
                return Err(format!("'{codec}' codec can't decode bytes in position {}-{}: code point not in range(0x110000)",
                                   i * 4, i * 4 + 3));
            }
            text.push(char::from_u32(code).unwrap_or('\u{fffd}'));
        }
        if whole != bytes.len() {
            return Err(truncated(codec, bytes, whole));
        }
        Ok(text)
    };
    match encoding {
        "utf-32" => units32("utf-32", raw.starts_with(b"\x00\x00\xfe\xff"), &raw[4..]),
        "utf-16" => units16("utf-16", raw.starts_with(b"\xfe\xff"), &raw[2..]),
        "utf-8-sig" => utf8(&raw[3..], 3),
        "utf-16-be" => units16("utf-16-be", true, raw),
        "utf-16-le" => units16("utf-16-le", false, raw),
        "utf-32-be" => units32("utf-32-be", true, raw),
        "utf-32-le" => units32("utf-32-le", false, raw),
        _ => utf8(raw, 0),
    }
}

enum Fail {
    /// JSONDecodeError(msg, doc, pos).
    At(&'static str, usize),
    /// StopIteration(idx): becomes "Expecting value" at idx.
    Stop(usize),
    /// Another ValueError (an int over the digit limit).
    Other(String),
}

struct Scanner {
    s: Vec<char>,
}

fn is_ws(c: char) -> bool {
    matches!(c, ' ' | '\t' | '\n' | '\r')
}

impl Scanner {
    fn at(&self, i: usize) -> Option<char> {
        self.s.get(i).copied()
    }

    fn skip_ws(&self, mut i: usize) -> usize {
        while self.at(i).is_some_and(is_ws) {
            i += 1;
        }
        i
    }

    fn starts(&self, i: usize, word: &str) -> bool {
        word.chars().enumerate().all(|(k, c)| self.at(i + k) == Some(c))
    }

    fn scan_once(&self, idx: usize) -> Result<(Value, usize), Fail> {
        let Some(c) = self.at(idx) else { return Err(Fail::Stop(idx)) };
        match c {
            '"' => return self.string(idx + 1).map(|(s, end)| (Value::String(s), end)),
            '{' => return self.object(idx + 1),
            '[' => return self.array(idx + 1),
            'n' if self.starts(idx, "null") => return Ok((Value::Null, idx + 4)),
            't' if self.starts(idx, "true") => return Ok((Value::Bool(true), idx + 4)),
            'f' if self.starts(idx, "false") => return Ok((Value::Bool(false), idx + 5)),
            'N' if self.starts(idx, "NaN") => return Ok((Value::Null, idx + 3)),
            'I' if self.starts(idx, "Infinity") => return Ok((Value::Null, idx + 8)),
            '-' if self.starts(idx, "-Infinity") => return Ok((Value::Null, idx + 9)),
            _ => {}
        }
        self.number(idx)
    }

    fn digits(&self, mut i: usize) -> usize {
        while self.at(i).is_some_and(|c| c.is_ascii_digit()) {
            i += 1;
        }
        i
    }

    fn number(&self, start: usize) -> Result<(Value, usize), Fail> {
        let mut i = start;
        if self.at(i) == Some('-') {
            i += 1;
        }
        match self.at(i) {
            Some('1'..='9') => i = self.digits(i + 1),
            Some('0') => i += 1,
            _ => return Err(Fail::Stop(start)),
        }
        let int_end = i;
        let mut is_float = false;
        if self.at(i) == Some('.') && self.at(i + 1).is_some_and(|c| c.is_ascii_digit()) {
            i = self.digits(i + 1);
            is_float = true;
        }
        if matches!(self.at(i), Some('e' | 'E')) {
            let mut j = i + 1;
            if matches!(self.at(j), Some('+' | '-')) {
                j += 1;
            }
            if self.at(j).is_some_and(|c| c.is_ascii_digit()) {
                i = self.digits(j);
                is_float = true;
            }
        }
        let text: String = self.s[start..i].iter().collect();
        if !is_float {
            let count = int_end - start - usize::from(self.at(start) == Some('-'));
            if count > MAX_INT_DIGITS {
                return Err(Fail::Other(format!(
                    "Exceeds the limit ({MAX_INT_DIGITS} digits) for integer string conversion: value has {count} \
                     digits; use sys.set_int_max_str_digits() to increase the limit")));
            }
        }
        let number: Number = text.parse().map_err(|_| Fail::Stop(start))?;
        Ok((Value::Number(number), i))
    }

    fn hex4(&self, from: usize) -> Option<u32> {
        let mut value = 0;
        for k in 0..4 {
            value = value * 16 + self.at(from + k)?.to_digit(16)?;
        }
        Some(value)
    }

    /// scanstring_unicode: `end` is the index after the opening quote.
    fn string(&self, end: usize) -> Result<(String, usize), Fail> {
        let begin = end - 1;
        let len = self.s.len();
        let mut out = String::new();
        let mut next = end;
        loop {
            let mut c = None;
            while next < len {
                let ch = self.s[next];
                if ch == '"' || ch == '\\' {
                    c = Some(ch);
                    break;
                }
                if (ch as u32) <= 0x1f {
                    return Err(Fail::At("Invalid control character at", next));
                }
                out.push(ch);
                next += 1;
            }
            let Some(c) = c else { return Err(Fail::At("Unterminated string starting at", begin)) };
            next += 1;
            if c == '"' {
                return Ok((out, next));
            }
            if next == len {
                return Err(Fail::At("Unterminated string starting at", begin));
            }
            let esc = self.s[next];
            if esc != 'u' {
                let decoded = match esc {
                    '"' => '"',
                    '\\' => '\\',
                    '/' => '/',
                    'b' => '\u{8}',
                    'f' => '\u{c}',
                    'n' => '\n',
                    'r' => '\r',
                    't' => '\t',
                    _ => return Err(Fail::At("Invalid \\escape", next - 1)),
                };
                out.push(decoded);
                next += 1;
                continue;
            }
            next += 1; // the first hex digit
            if next + 4 >= len {
                // the C scanner's `end >= len`: no room for the four digits and a closing quote
                return Err(Fail::At("Invalid \\uXXXX escape", next - 1));
            }
            let Some(mut code) = self.hex4(next) else { return Err(Fail::At("Invalid \\uXXXX escape", next - 1)) };
            next += 4;
            if (0xd800..0xdc00).contains(&code) && next + 6 < len && self.at(next) == Some('\\')
                && self.at(next + 1) == Some('u') {
                let Some(low) = self.hex4(next + 2) else {
                    return Err(Fail::At("Invalid \\uXXXX escape", next + 1));
                };
                if (0xdc00..0xe000).contains(&low) {
                    code = 0x10000 + ((code - 0xd800) << 10) + (low - 0xdc00);
                    next += 6;
                }
            }
            out.push(char::from_u32(code).unwrap_or('\u{fffd}'));
        }
    }

    fn object(&self, start: usize) -> Result<(Value, usize), Fail> {
        let mut map = Map::new();
        let mut idx = self.skip_ws(start);
        if self.at(idx) != Some('}') {
            loop {
                if self.at(idx) != Some('"') {
                    return Err(Fail::At("Expecting property name enclosed in double quotes", idx));
                }
                let (key, next) = self.string(idx + 1)?;
                idx = self.skip_ws(next);
                if self.at(idx) != Some(':') {
                    return Err(Fail::At("Expecting ':' delimiter", idx));
                }
                idx = self.skip_ws(idx + 1);
                let (value, next) = self.scan_once(idx)?;
                map.insert(key, value);
                idx = self.skip_ws(next);
                if self.at(idx) == Some('}') {
                    break;
                }
                if self.at(idx) != Some(',') {
                    return Err(Fail::At("Expecting ',' delimiter", idx));
                }
                idx = self.skip_ws(idx + 1);
            }
        }
        Ok((Value::Object(map), idx + 1))
    }

    fn array(&self, start: usize) -> Result<(Value, usize), Fail> {
        let mut items = Vec::new();
        let mut idx = self.skip_ws(start);
        if self.at(idx) != Some(']') {
            loop {
                let (value, next) = self.scan_once(idx)?;
                items.push(value);
                idx = self.skip_ws(next);
                if self.at(idx) == Some(']') {
                    break;
                }
                if self.at(idx) != Some(',') {
                    return Err(Fail::At("Expecting ',' delimiter", idx));
                }
                idx = self.skip_ws(idx + 1);
            }
        }
        Ok((Value::Array(items), idx + 1))
    }
}

/// JSONDecodeError's text: "<msg>: line L column C (char P)".
fn error_text(s: &[char], msg: &str, pos: usize) -> String {
    let before = &s[..pos.min(s.len())];
    let lineno = before.iter().filter(|c| **c == '\n').count() + 1;
    let colno = match before.iter().rposition(|c| *c == '\n') {
        Some(newline) => pos - newline,
        None => pos + 1,
    };
    format!("{msg}: line {lineno} column {colno} (char {pos})")
}

/// json.loads(raw): the value, or the text of the ValueError Python raises.
pub fn loads(raw: &[u8]) -> Result<Value, String> {
    let scanner = Scanner { s: decode(raw)? };
    let start = scanner.skip_ws(0);
    let fail = |f: Fail| match f {
        Fail::At(msg, pos) => error_text(&scanner.s, msg, pos),
        Fail::Stop(pos) => error_text(&scanner.s, "Expecting value", pos),
        Fail::Other(text) => text,
    };
    let (value, end) = scanner.scan_once(start).map_err(fail)?;
    let end = scanner.skip_ws(end);
    if end != scanner.s.len() {
        return Err(error_text(&scanner.s, "Extra data", end));
    }
    Ok(value)
}
