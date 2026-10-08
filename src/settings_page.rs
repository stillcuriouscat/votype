//! The settings web page (votype/settings_page.py), served by the daemon on 127.0.0.1 only.
//!
//! The page shows and edits exactly what settings.db holds. Saving goes through checks::save_checked like every
//! other change path, so nothing is saved unless every service that is on passes its check.
//!
//! Other websites must not be able to read or change the Settings, so every request needs the random token
//! created when the server starts (in the page URL's query, and in the X-Votype-Token header for the API, which a
//! cross-site form cannot send), and the Host header must name this server (no DNS rebinding).

use std::collections::HashMap;
use std::net::Ipv4Addr;
use std::sync::Arc;

use serde_json::{Map, Value, json};

use crate::config::ConfigRoot;
use crate::error::Error;
use crate::http_server::{Exchange, Listening, Server};
use crate::settings::{self, Settings};
use crate::{checks, py, pyjson, urlsplit};

const HOST: Ipv4Addr = Ipv4Addr::LOCALHOST;
const TOKEN_HEADER: &str = "X-Votype-Token";
const MAX_BODY_BYTES: i64 = 64 * 1024;
/// votype/resources/settings-page.html, the Python package's own file (built in, not copied).
const PAGE: &str = include_str!("../votype/resources/settings-page.html");
const LOADING_MESSAGE: &str = "Loading models from the ASR services and the Polishing endpoint...";
/// int() of a str refuses more digits than this (sys.int_info.default_max_str_digits); json.loads does too.
const MAX_INT_DIGITS: usize = 4300;

/// The logging module's line for the daemon's stderr (logging.basicConfig in votype/cli.py).
fn log(level: &str, message: &str) {
    eprintln!("{} {level} votype.settings_page: {message}", crate::reporting::now_text());
}

/// secrets.token_urlsafe(n): n random bytes, base64url without padding.
fn token_urlsafe(n: usize) -> String {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    let mut bytes = vec![0u8; n];
    let mut filled = 0;
    while filled < n {
        // SAFETY: the buffer is valid for n - filled bytes from `filled`.
        let got = unsafe { libc::getrandom(bytes[filled..].as_mut_ptr().cast(), n - filled, 0) };
        if got > 0 {
            filled += got as usize;
        } else if std::io::Error::last_os_error().kind() != std::io::ErrorKind::Interrupted {
            panic!("getrandom failed: {}", std::io::Error::last_os_error());
        }
    }
    let mut out = String::new();
    for chunk in bytes.chunks(3) {
        let word = chunk.iter().enumerate().fold(0u32, |acc, (i, b)| acc | (u32::from(*b) << (16 - 8 * i)));
        for i in 0..=chunk.len() {
            out.push(ALPHABET[(word >> (18 - 6 * i) & 63) as usize] as char);
        }
    }
    out
}

fn security_headers(nonce: &str) -> [(&'static str, String); 4] {
    [
        ("Cache-Control", "no-store".to_string()),
        ("Referrer-Policy", "no-referrer".to_string()),
        ("X-Content-Type-Options", "nosniff".to_string()),
        ("Content-Security-Policy", format!(
            "default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; \
             connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")),
    ]
}

/// What every request needs: the config root, the token and the Host header value.
struct Page {
    root: ConfigRoot,
    token: String,
    host: String,
}

/// A running settings page server; `url()` (with the token) is what the tray opens.
pub struct SettingsPage {
    page: Arc<Page>,
    server: Server,
}

impl SettingsPage {
    /// SettingsPage(root).start(): bind 127.0.0.1 on a free port and serve. A failure to bind is Error::Os.
    pub fn start(root: &ConfigRoot) -> Result<SettingsPage, Error> {
        let listening = Listening::bind(HOST)?;
        let page = Arc::new(Page {
            root: root.clone(),
            token: token_urlsafe(32),
            host: format!("{HOST}:{}", listening.port),
        });
        let for_requests = Arc::clone(&page);
        let server = listening.serve(Arc::new(move |exchange: &mut Exchange| handle(&for_requests, exchange)))?;
        log("INFO", &format!("settings page on http://{}/", page.host));
        Ok(SettingsPage { page, server })
    }

    /// The page's address with its token; always Some (None would mean "not served").
    pub fn url(&self) -> Option<String> {
        Some(format!("http://{}/?token={}", self.page.host, self.page.token))
    }

    /// Stop serving: the accept loop ends and the socket is closed; requests in flight finish on their threads.
    pub fn stop(&self) {
        self.server.stop();
    }
}

/// hmac.compare_digest of the UTF-8 bytes.
fn token_matches(page: &Page, candidate: Option<&str>) -> bool {
    let Some(candidate) = candidate else { return false };
    let (a, b) = (candidate.as_bytes(), page.token.as_bytes());
    a.len() == b.len() && a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

// --- the texts and replies (module functions of settings_page.py) ------------------------------------------

/// How the page lists an ASR service: its reported model, or its address.
fn asr_choice_text(choice: &settings::AsrChoice) -> String {
    let text = format!("{} ({})", choice.label, choice.key);
    if choice.error.is_some() { format!("{text} - unreachable") } else { text }
}

fn saved_message(updated: &Settings) -> String {
    if updated.polish_enabled {
        return format!("Saved. The next Recording is polished with {}.", updated.polishing_model);
    }
    format!("Saved. Polish is off: the next Recording uses only {}.", updated.single_asr)
}

fn current_message(current: &Settings) -> String {
    if current.polish_enabled {
        return format!("Current: Polish on, {}", current.polishing_model);
    }
    format!("Current: Polish off, {} only (Polishing model {} kept)", current.single_asr, current.polishing_model)
}

fn rows_json(rows: Vec<(&'static str, String)>) -> Value {
    Value::Object(rows.into_iter().map(|(key, value)| (key.to_string(), Value::String(value))).collect())
}

fn current_rows(root: &ConfigRoot) -> Result<Value, Error> {
    let current = settings::load(root)?;
    let rows = current.as_ref().map_or_else(|| Settings::new(String::new()).as_rows(), Settings::as_rows);
    let defaults: Map<String, Value> = settings::TIMEOUT_KEYS
        .iter()
        .map(|key| (key.to_string(), Value::String(settings::seconds_text(settings::default_seconds(key)))))
        .collect();
    Ok(json!({
        "configured": current.is_some(),
        "rows": rows_json(rows),
        "timeout_defaults": defaults,
        "loading_message": LOADING_MESSAGE,
        "current_message": current.as_ref().map_or_else(String::new, current_message),
    }))
}

/// str(body.get(key, "")).
fn body_text(body: &Map<String, Value>, key: &str) -> String {
    body.get(key).map_or_else(String::new, pyjson::py_str)
}

/// The ASR services that are on in the form, labelled by what they report (GET /models).
fn asr_choices(body: &Map<String, Value>) -> Result<Value, Error> {
    let mut form = Settings::new(body_text(body, settings::PRIMARY_ASR));
    form.secondary_asr = body_text(body, settings::SECONDARY_ASR);
    form.secondary_asr_on = body_text(body, settings::SECONDARY_ASR_STATE) == settings::ON;
    let choices: Vec<Value> = settings::list_asr_choices(&form)?
        .iter()
        .map(|choice| json!({"key": choice.key, "text": asr_choice_text(choice)}))
        .collect();
    Ok(json!({"ok": true, "choices": choices}))
}

fn models(body: &Map<String, Value>) -> Result<Value, Error> {
    let endpoint = body_text(body, settings::POLISHING_ENDPOINT);
    match checks::polishing_models(&endpoint, &body_text(body, settings::API_KEY_FILE)) {
        Ok(offered) => Ok(json!({"ok": true, "models": offered})),
        Err(err) if err.is_check_error() => {
            Ok(json!({"ok": false, "error": format!("Polishing endpoint: {}", checks::failure_reason(&err))}))
        }
        Err(other) => Err(other),
    }
}

fn save(root: &ConfigRoot, body: &Map<String, Value>) -> Result<Value, Error> {
    let rows: Option<HashMap<String, String>> = body.get("rows").and_then(Value::as_object).and_then(|rows| {
        rows.iter().map(|(key, value)| value.as_str().map(|text| (key.clone(), text.to_string()))).collect()
    });
    let Some(rows) = rows else {
        return Ok(json!({"ok": false, "errors": ["bad request: expected {\"rows\": {setting: text}}"]}));
    };
    let saved = settings::from_rows(&rows).and_then(|new| checks::save_checked(root, &new, None).map(|()| new));
    match saved {
        Ok(saved) => Ok(json!({"ok": true, "rows": rows_json(saved.as_rows()), "message": saved_message(&saved)})),
        Err(Error::NotSaved(problems)) => Ok(json!({"ok": false, "errors": problems})),
        Err(Error::Value(message)) => Ok(json!({"ok": false, "errors": [message]})),
        Err(other) => Err(other),
    }
}

// --- the request handler (Handler in settings_page.py) ------------------------------------------------------

fn send_json(exchange: &mut Exchange, status: u16, payload: &Value) -> Result<(), Error> {
    let body = pyjson::dumps_unicode(payload);
    send(exchange, status, body.as_bytes(), "application/json; charset=utf-8", &token_urlsafe(16))
}

fn send(exchange: &mut Exchange, status: u16, body: &[u8], content_type: &str, nonce: &str) -> Result<(), Error> {
    let mut headers = vec![("Content-Type", content_type.to_string()), ("Content-Length", body.len().to_string())];
    headers.extend(security_headers(nonce));
    exchange.send(status, &headers, body)
}

fn send_page(exchange: &mut Exchange) -> Result<(), Error> {
    let nonce = token_urlsafe(16);
    // read_text(): universal newlines
    let html = PAGE.replace("\r\n", "\n").replace('\r', "\n").replace("{{NONCE}}", &nonce);
    send(exchange, 200, html.as_bytes(), "text/html; charset=utf-8", &nonce)
}

/// _answer: a settings database error is a 500 reply (and logged); any other error is not caught.
fn answer(exchange: &mut Exchange, reply: Result<Value, Error>) -> Result<(), Error> {
    match reply {
        Ok(payload) => send_json(exchange, 200, &payload),
        Err(Error::Sqlite(message) | Error::Damaged(message)) => {
            log("ERROR", &format!("settings page: {message}"));
            send_json(exchange, 500, &json!({"ok": false, "error": format!("settings database: {message}")}))
        }
        Err(other) => Err(other),
    }
}

/// urlsplit(self.path); a ValueError there is not caught.
fn split_path(exchange: &Exchange) -> Result<urlsplit::SplitResult, Error> {
    urlsplit::urlsplit(exchange.path())
        .ok_or_else(|| Error::value(format!("invalid URL {}", py::repr(exchange.path()))))
}

/// unquote_plus(text): "+" is a space, %XX sequences in ASCII runs decode as UTF-8 (invalid bytes replaced).
fn unquote_plus(text: &str) -> String {
    let text = text.replace('+', " ");
    if !text.contains('%') {
        return text;
    }
    let mut out = String::new();
    let mut ascii: Vec<u8> = Vec::new();
    let flush = |ascii: &mut Vec<u8>, out: &mut String| {
        let mut bytes = Vec::new();
        let mut i = 0;
        while i < ascii.len() {
            let hex = |b: u8| (b as char).to_digit(16);
            if ascii[i] == b'%' && i + 2 < ascii.len() {
                if let (Some(h), Some(l)) = (hex(ascii[i + 1]), hex(ascii[i + 2])) {
                    bytes.push((h * 16 + l) as u8);
                    i += 3;
                    continue;
                }
            }
            bytes.push(ascii[i]);
            i += 1;
        }
        out.push_str(&String::from_utf8_lossy(&bytes));
        ascii.clear();
    };
    for ch in text.chars() {
        if ch.is_ascii() {
            ascii.push(ch as u8);
        } else {
            flush(&mut ascii, &mut out);
            out.push(ch);
        }
    }
    flush(&mut ascii, &mut out);
    out
}

/// parse_qs(query).get("token", [None])[0].
fn query_token(query: &str) -> Option<String> {
    query
        .split('&')
        .filter(|field| !field.is_empty())
        .filter_map(|field| field.split_once('='))
        .filter(|(_, value)| !value.is_empty())
        .find(|(name, _)| unquote_plus(name) == "token")
        .map(|(_, value)| unquote_plus(value))
}

/// Right Host header, and the token: in the query for the page, in the header for the API.
fn allowed(page: &Page, exchange: &mut Exchange) -> Result<bool, Error> {
    if exchange.headers().get("Host") != Some(page.host.as_str()) {
        send_json(exchange, 403, &json!({"ok": false, "error": "wrong Host header"}))?;
        return Ok(false);
    }
    let parts = split_path(exchange)?;
    let token = if parts.path == "/" && exchange.command() == "GET" {
        query_token(&parts.query)
    } else {
        exchange.headers().get(TOKEN_HEADER).map(String::from)
    };
    if !token_matches(page, token.as_deref()) {
        send_json(exchange, 403, &json!({"ok": false, "error": "missing or wrong token"}))?;
        return Ok(false);
    }
    Ok(true)
}

/// int(text) for a header value, if it is a Python int literal; None where Python raises ValueError.
fn py_int(text: &str) -> Option<i128> {
    let text = py::strip(text);
    let (negative, digits) = match text.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, text.strip_prefix('+').unwrap_or(text)),
    };
    let bytes = digits.as_bytes();
    let well_formed = !bytes.is_empty()
        && bytes.iter().all(|b| b.is_ascii_digit() || *b == b'_')
        && bytes[0] != b'_'
        && bytes[bytes.len() - 1] != b'_'
        && !digits.contains("__");
    if !well_formed {
        return None;
    }
    let plain: String = digits.chars().filter(|c| *c != '_').collect();
    let significant = plain.trim_start_matches('0');
    if significant.len() > MAX_INT_DIGITS {
        return None;
    }
    // only whether it lies in 0..=MAX_BODY_BYTES matters: a longer number is just "too large"
    let value: i128 = if significant.len() > 20 { i128::MAX } else { significant.parse().unwrap_or(0) };
    Some(if negative { -value } else { value })
}

/// json.detect_encoding: the encoding json.loads reads a bytes body in.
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

/// The body decoded as json.loads decodes bytes; None where the text cannot be held (a lone surrogate).
fn decode_body(raw: &[u8]) -> Option<String> {
    let units16 = |big: bool, bytes: &[u8]| -> Option<String> {
        if bytes.len() % 2 != 0 {
            return None;
        }
        let units = bytes.chunks(2).map(|c| if big { u16::from_be_bytes([c[0], c[1]]) } else { u16::from_le_bytes([c[0], c[1]]) });
        char::decode_utf16(units).collect::<Result<String, _>>().ok()
    };
    let units32 = |big: bool, bytes: &[u8]| -> Option<String> {
        if bytes.len() % 4 != 0 {
            return None;
        }
        bytes.chunks(4)
            .map(|c| {
                let word = [c[0], c[1], c[2], c[3]];
                char::from_u32(if big { u32::from_be_bytes(word) } else { u32::from_le_bytes(word) })
            })
            .collect()
    };
    match detect_encoding(raw) {
        "utf-32" => units32(raw.starts_with(b"\x00\x00\xfe\xff"), &raw[4..]),
        "utf-16" => units16(raw.starts_with(b"\xfe\xff"), &raw[2..]),
        "utf-8-sig" => String::from_utf8(raw[3..].to_vec()).ok(),
        "utf-16-be" => units16(true, raw),
        "utf-16-le" => units16(false, raw),
        "utf-32-be" => units32(true, raw),
        "utf-32-le" => units32(false, raw),
        _ => String::from_utf8(raw.to_vec()).ok(),
    }
}

/// An integer literal json.loads refuses (more than 4300 digits).
fn has_huge_int(value: &Value) -> bool {
    match value {
        Value::Number(number) => {
            let text = number.to_string();
            !text.contains(['.', 'e', 'E']) && text.trim_start_matches('-').len() > MAX_INT_DIGITS
        }
        Value::Array(items) => items.iter().any(has_huge_int),
        Value::Object(map) => map.values().any(has_huge_int),
        _ => false,
    }
}

/// The request's JSON object, or None after the error reply (415, 413 or 400).
fn read_json(exchange: &mut Exchange) -> Result<Option<Map<String, Value>>, Error> {
    if exchange.headers().content_type() != "application/json" {
        send_json(exchange, 415, &json!({"ok": false, "error": "expected application/json"}))?;
        return Ok(None);
    }
    let length = exchange.headers().get("Content-Length").map_or(Some(0), py_int).unwrap_or(-1);
    if !(0..=i128::from(MAX_BODY_BYTES)).contains(&length) {
        send_json(exchange, 413, &json!({"ok": false, "error": "bad Content-Length"}))?;
        return Ok(None);
    }
    let raw = exchange.read_body(length as usize)?;
    let raw = if raw.is_empty() { b"null".to_vec() } else { raw };
    let body = decode_body(&raw)
        .filter(|text| !text.starts_with('\u{feff}'))
        .and_then(|text| serde_json::from_str::<Value>(&text).ok())
        .filter(|value| !has_huge_int(value));
    match body {
        Some(Value::Object(map)) => Ok(Some(map)),
        _ => {
            send_json(exchange, 400, &json!({"ok": false, "error": "expected a JSON object"}))?;
            Ok(None)
        }
    }
}

fn not_found(exchange: &mut Exchange) -> Result<(), Error> {
    send_json(exchange, 404, &json!({"ok": false, "error": "not found"}))
}

fn handle(page: &Page, exchange: &mut Exchange) -> Result<(), Error> {
    if !allowed(page, exchange)? {
        return Ok(());
    }
    if exchange.command() == "GET" {
        return match split_path(exchange)?.path.as_str() {
            "/" => send_page(exchange),
            "/api/settings" => answer(exchange, current_rows(&page.root)),
            _ => not_found(exchange),
        };
    }
    let Some(body) = read_json(exchange)? else { return Ok(()) };
    match split_path(exchange)?.path.as_str() {
        "/api/models" => {
            let reply = models(&body)?;
            send_json(exchange, 200, &reply)
        }
        "/api/asr" => {
            let reply = asr_choices(&body)?;
            send_json(exchange, 200, &reply)
        }
        "/api/save" => answer(exchange, save(&page.root, &body)),
        _ => not_found(exchange),
    }
}
