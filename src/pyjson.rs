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

/// A JSON string as json.dumps writes it. ensure_ascii: control and non-ASCII characters as \uXXXX (surrogate
/// pairs above U+FFFF); otherwise only the control characters below U+0020.
fn dumps_str(text: &str, out: &mut String, ensure_ascii: bool) {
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
            ' '..='~' => out.push(ch), // DEL (0x7f) is escaped too
            _ if !ensure_ascii && ch >= ' ' => out.push(ch),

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

fn dumps_into(value: &Value, out: &mut String, ensure_ascii: bool) {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(true) => out.push_str("true"),
        Value::Bool(false) => out.push_str("false"),
        Value::Number(number) => out.push_str(&number_repr(number)),
        Value::String(text) => dumps_str(text, out, ensure_ascii),
        Value::Array(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                dumps_into(item, out, ensure_ascii);
            }
            out.push(']');
        }
        Value::Object(map) => {
            out.push('{');
            for (i, (key, item)) in map.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                dumps_str(key, out, ensure_ascii);
                out.push_str(": ");
                dumps_into(item, out, ensure_ascii);
            }
            out.push('}');
        }
    }
}

/// json.dumps(value) with the defaults: ", " and ": " separators, ASCII only, keys in insertion order.
pub fn dumps(value: &Value) -> String {
    let mut out = String::new();
    dumps_into(value, &mut out, true);
    out
}

/// json.dumps(value, ensure_ascii=False): characters from U+0020 up are written as they are.
pub fn dumps_unicode(value: &Value) -> String {
    let mut out = String::new();
    dumps_into(value, &mut out, false);
    out
}

/// type(value).__name__ of the value json.loads returns.
pub fn type_name(value: &Value) -> &'static str {
    match value {
        Value::Null => "NoneType",
        Value::Bool(_) => "bool",
        Value::Number(n) if !n.to_string().contains(['.', 'e', 'E']) => "int",
        Value::Number(_) => "float",
        Value::String(_) => "str",
        Value::Array(_) => "list",
        Value::Object(_) => "dict",
    }
}

/// The error of `value.get(...)` on a value that is not a dict (AttributeError).
pub fn check_get(value: &Value) -> Result<(), crate::error::Error> {
    if value.is_object() {
        return Ok(());
    }
    Err(crate::error::Error::unexpected(
        "AttributeError", format!("'{}' object has no attribute 'get'", type_name(value))))
}

/// The error of `value["key"]` on a value that is not a dict (TypeError).
pub fn check_index(value: &Value) -> Result<(), crate::error::Error> {
    let message = match value {
        Value::Object(_) => return Ok(()),
        Value::Array(_) => "list indices must be integers or slices, not str".to_string(),
        Value::String(_) => "string indices must be integers, not 'str'".to_string(),
        other => format!("'{}' object is not subscriptable", type_name(other)),
    };
    Err(crate::error::Error::unexpected("TypeError", message))
}

/// str() of the value: a str is itself, everything else its repr().
pub fn py_str(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        other => py_repr(other),
    }
}
