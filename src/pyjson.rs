//! JSON as Python's json module reads it (dict order kept, ints exact) and as Python prints the result:
//! repr() of the parsed value ("{'text': 1}") and str() of it.

use serde_json::{Number, Value};

use crate::py;

/// json.loads of a reply body; None where Python raises ValueError. A UTF-8 BOM is skipped as Python does.
pub fn loads(raw: &[u8]) -> Option<Value> {
    let body = raw.strip_prefix(b"\xef\xbb\xbf").unwrap_or(raw);
    serde_json::from_slice(body).ok()
}

fn number_repr(number: &Number) -> String {
    let text = number.to_string();
    if text.contains(['.', 'e', 'E']) {
        py::float_repr(text.parse::<f64>().unwrap_or(f64::NAN))
    } else {
        let digits = text.trim_start_matches('-');
        if digits.bytes().all(|b| b == b'0') { "0".to_string() } else { text }
    }
}

/// repr() of the value Python's json.loads returns.
pub fn py_repr(value: &Value) -> String {
    match value {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::Number(number) => number_repr(number),
        Value::String(text) => py::repr(text),
        Value::Array(items) => format!("[{}]", items.iter().map(py_repr).collect::<Vec<_>>().join(", ")),
        Value::Object(map) => format!(
            "{{{}}}",
            map.iter().map(|(k, v)| format!("{}: {}", py::repr(k), py_repr(v))).collect::<Vec<_>>().join(", ")
        ),
    }
}

/// A JSON string as json.dumps writes it: control characters as \uXXXX; with `ascii` (ensure_ascii) also DEL and
/// non-ASCII characters (surrogate pairs above U+FFFF), else those as they are.
fn dumps_str(text: &str, ascii: bool, out: &mut String) {
    out.push('"');
    for ch in text.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            ' '..='~' => out.push(ch), // DEL (0x7f) is escaped too with ensure_ascii
            _ if !ascii && ch >= '\u{7f}' => out.push(ch),

            _ => {
                let mut units = [0u16; 2];
                for unit in ch.encode_utf16(&mut units) {
                    out.push_str(&format!("\\u{unit:04x}"));
                }
            }
        }
    }
    out.push('"');
}

fn dumps_into(value: &Value, ascii: bool, out: &mut String) {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(true) => out.push_str("true"),
        Value::Bool(false) => out.push_str("false"),
        Value::Number(number) => out.push_str(&number_repr(number)),
        Value::String(text) => dumps_str(text, ascii, out),
        Value::Array(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                dumps_into(item, ascii, out);
            }
            out.push(']');
        }
        Value::Object(map) => {
            out.push('{');
            for (i, (key, item)) in map.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                dumps_str(key, ascii, out);
                out.push_str(": ");
                dumps_into(item, ascii, out);
            }
            out.push('}');
        }
    }
}

/// json.dumps(value) with the defaults: ", " and ": " separators, ASCII only, keys in insertion order.
pub fn dumps(value: &Value) -> String {
    let mut out = String::new();
    dumps_into(value, true, &mut out);
    out
}

/// json.dumps(value, ensure_ascii=False): non-ASCII characters (and DEL) as they are.
pub fn dumps_unicode(value: &Value) -> String {
    let mut out = String::new();
    dumps_into(value, false, &mut out);
    out
}

/// str() of the value: a str is itself, everything else its repr().
pub fn py_str(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        other => py_repr(other),
    }
}
