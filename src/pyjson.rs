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

/// bool() of the value.
pub fn truthy(value: Option<&Value>) -> bool {
    match value {
        None | Some(Value::Null) | Some(Value::Bool(false)) => false,
        Some(Value::Bool(true)) => true,
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(items)) => !items.is_empty(),
        Some(Value::Object(map)) => !map.is_empty(),
        Some(Value::Number(n)) => n.as_f64().is_some_and(|f| f != 0.0),
    }
}

/// str() of the value: a str is itself, everything else its repr().
pub fn py_str(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        other => py_repr(other),
    }
}
