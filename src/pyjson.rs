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

/// str() of the value: a str is itself, everything else its repr().
pub fn py_str(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        other => py_repr(other),
    }
}
