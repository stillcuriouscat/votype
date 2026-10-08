//! HTTP client for the external services (votype/http_client.py), sending and reading exactly as Python 3.12's
//! urllib.request + http.client do, so the requests the services get and every error text are the same.
//!
//! One request, never retried. Every socket operation has the timeout (connect, each send, each read).
//! Not yet ported (later slice, see the report): https:// (Python's ssl), proxies from *_proxy variables, IDNA
//! host names, UTF-16/32 JSON bodies and the NaN/Infinity JSON literals.

use std::ffi::{CStr, CString};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::time::{Duration, Instant};

use serde_json::Value;

use crate::error::{Error, ServiceError};
use crate::py::{self, OsError};
use crate::pyjson;

const USER_AGENT: &str = "Python-urllib/3.12";
const MAX_LINE: usize = 65536;
const MAX_HEADERS: usize = 100;
const MAX_REDIRECTIONS: usize = 10;
const MAX_REPEATS: usize = 4;

/// Encode form fields and files as multipart/form-data; returns (body, content type).
pub fn encode_multipart(fields: &[(&str, &str)], files: &[(&str, &str, &[u8], &str)]) -> (Vec<u8>, String) {
    let boundary = format!("votype-{}", uuid4_hex());
    let mut body = Vec::new();
    for (name, value) in fields {
        body.extend_from_slice(format!("--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n").as_bytes());
        body.extend_from_slice(value.as_bytes());
        body.extend_from_slice(b"\r\n");
    }
    for (name, filename, content, content_type) in files {
        body.extend_from_slice(
            format!("--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{filename}\"\r\n\
                     Content-Type: {content_type}\r\n\r\n").as_bytes(),
        );
        body.extend_from_slice(content);
        body.extend_from_slice(b"\r\n");
    }
    body.extend_from_slice(format!("--{boundary}--\r\n").as_bytes());
    (body, format!("multipart/form-data; boundary={boundary}"))
}

/// uuid.uuid4().hex: 16 random bytes with the version 4 and RFC 4122 variant bits.
fn uuid4_hex() -> String {
    let mut bytes = [0u8; 16];
    let mut filled = 0;
    while filled < bytes.len() {
        // SAFETY: the pointer and length describe the unfilled tail of `bytes`.
        let n = unsafe { libc::getrandom(bytes[filled..].as_mut_ptr().cast(), bytes.len() - filled, 0) };
        if n > 0 {
            filled += n as usize;
        }
    }
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// POST once (no retry) and return the decoded JSON response.
pub fn post(service: &str, url: &str, body: &[u8], headers: &[(&str, String)], timeout_s: f64) -> Result<Value, Error> {
    send(service, url, "POST", Some(body), headers, timeout_s)
}

/// GET once (no retry) and return the decoded JSON response.
pub fn get(service: &str, url: &str, headers: &[(&str, String)], timeout_s: f64) -> Result<Value, Error> {
    send(service, url, "GET", None, headers, timeout_s)
}

/// How one request attempt failed, in the terms of the Python code that reports it.
enum Failure {
    /// urlopen raised URLError (its reason) or a bare OSError: "request to URL failed: ..." / the timeout text.
    Url { reason: String, timeout: bool },
    /// The service answered with an error status (HTTPError): its code and body.
    Http { code: u16, body: Result<Vec<u8>, Error> },
    /// Not an OSError: Python lets it through as it is (ValueError) or crashes (http.client's own errors).
    Other(Error),
}

fn service_error(service: &str, reason: String, status: Option<u16>) -> Error {
    Error::Service(ServiceError { service: service.to_string(), reason, status })
}

fn send(service: &str, url: &str, method: &str, body: Option<&[u8]>, headers: &[(&str, String)], timeout_s: f64)
        -> Result<Value, Error> {
    let request = Request::new(url, method, body.map(<[u8]>::to_vec), headers)?;
    let full_url = request.full_url.clone();
    match open(request, timeout_s) {
        Ok(raw) => pyjson::loads(&raw).ok_or_else(|| {
            let text = String::from_utf8_lossy(&raw);
            service_error(service, format!("response from {full_url} is not JSON: {text}"), None)
        }),
        Err(Failure::Http { code, body }) => {
            let detail = body?;
            let detail = String::from_utf8_lossy(&detail);
            Err(service_error(service, format!("HTTP {code} from {full_url}: {detail}"), Some(code)))
        }
        Err(Failure::Url { timeout: true, .. }) => Err(service_error(
            service, format!("no response within {} s from {full_url}", py::format_g(timeout_s)), None)),
        Err(Failure::Url { reason, timeout: false }) => {
            Err(service_error(service, format!("request to {full_url} failed: {reason}"), None))
        }
        Err(Failure::Other(err)) => Err(err),
    }
}

/// urllib.request.Request: the URL split as urllib splits it, and the headers added with add_header.
#[derive(Clone)]
struct Request {
    full_url: String,
    scheme: String,
    host: Option<String>,
    selector: String,
    method: String,
    data: Option<Vec<u8>>,
    headers: Vec<(String, String)>,
}

/// str.capitalize() of an ASCII header name ("content-type" -> "Content-type"), as add_header stores it.
fn capitalize(name: &str) -> String {
    let lower = name.to_lowercase();
    let mut chars = lower.chars();
    match chars.next() {
        Some(first) => first.to_uppercase().chain(chars).collect(),
        None => String::new(),
    }
}

/// str.title() of a header name ("Content-length" -> "Content-Length").
fn title(name: &str) -> String {
    let mut out = String::new();
    let mut after_letter = false;
    for ch in name.chars() {
        if ch.is_alphabetic() {
            if after_letter { out.extend(ch.to_lowercase()) } else { out.extend(ch.to_uppercase()) }
            after_letter = true;
        } else {
            out.push(ch);
            after_letter = false;
        }
    }
    out
}

/// urllib.parse.unquote: %XX decoded, the bytes read as UTF-8 with replacement.
fn unquote(text: &str) -> String {
    if !text.contains('%') {
        return text.to_string();
    }
    let bytes = text.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() && bytes[i + 1].is_ascii_hexdigit() && bytes[i + 2].is_ascii_hexdigit() {
            let hex = std::str::from_utf8(&bytes[i + 1..i + 3]).expect("ASCII hex digits");
            out.push(u8::from_str_radix(hex, 16).expect("hex digits"));
            i += 3;
            continue;
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

impl Request {
    fn new(url: &str, method: &str, data: Option<Vec<u8>>, headers: &[(&str, String)]) -> Result<Request, Error> {
        let full_url = match url.rsplit_once('#') {
            Some((before, _)) => before.to_string(),
            None => url.to_string(),
        };
        let type_split = full_url.split_once(':').filter(|(scheme, _)| !scheme.is_empty() && !scheme.contains('/'));
        let Some((scheme, rest)) = type_split else {
            return Err(Error::value(format!("unknown url type: {}", py::repr(&full_url))));
        };
        let (host, selector) = match rest.strip_prefix("//") {
            Some(after) => {
                let end = after.find(['/', '?', '#']).unwrap_or(after.len());
                let path = &after[end..];
                let selector = if !path.is_empty() && !path.starts_with('/') { format!("/{path}") } else { path.to_string() };
                let host = &after[..end];
                (if host.is_empty() { None } else { Some(unquote(host)) }, selector)
            }
            None => (None, rest.to_string()),
        };
        Ok(Request {
            full_url: full_url.clone(),
            scheme: scheme.to_lowercase(),
            host,
            selector,
            method: method.to_string(),
            data,
            headers: headers.iter().map(|(name, value)| (capitalize(name), value.clone())).collect(),
        })
    }

    fn has_header(&self, name: &str) -> bool {
        self.headers.iter().any(|(n, _)| n == name)
    }

    /// The headers do_open sends, in its order: unredirected ones first, then the request's, then Connection.
    fn wire_headers(&self, host: &str) -> Vec<(String, String)> {
        let mut unredirected: Vec<(String, String)> = Vec::new();
        if let Some(data) = &self.data {
            if !self.has_header("Content-type") {
                unredirected.push(("Content-type".into(), "application/x-www-form-urlencoded".into()));
            }
            if !self.has_header("Content-length") && !self.has_header("Transfer-encoding") {
                unredirected.push(("Content-length".into(), data.len().to_string()));
            }
        }
        if !self.has_header("Host") {
            unredirected.push(("Host".into(), host.to_string()));
        }
        if !self.has_header("User-agent") {
            unredirected.push(("User-agent".into(), USER_AGENT.into()));
        }
        let mut all = unredirected.clone();
        for (name, value) in &self.headers {
            if !unredirected.iter().any(|(n, _)| n == name) {
                all.push((name.clone(), value.clone()));
            }
        }
        all.push(("Connection".into(), "close".into()));
        all.into_iter().map(|(name, value)| (title(&name), value)).collect()
    }
}

/// opener.open(request): follows redirects as HTTPRedirectHandler does; the 2xx body, or why not.
fn open(request: Request, timeout_s: f64) -> Result<Vec<u8>, Failure> {
    let mut request = request;
    let mut visited: Vec<(String, usize)> = Vec::new();
    loop {
        let mut response = do_open(&request, timeout_s)?;
        if (200..300).contains(&response.status) {
            return response.read_body().map_err(|failure| match failure {
                BodyFailure::Io(reason, timeout) => Failure::Url { reason, timeout },
                BodyFailure::Other(err) => Failure::Other(err),
            });
        }
        let code = response.status;
        let location = response.header("location").or_else(|| response.header("uri"));
        let redirect = matches!(code, 301 | 302 | 303 | 307 | 308) && location.is_some();
        if !redirect {
            return Err(Failure::Http { code, body: response.read_error_body() });
        }
        let location = location.expect("checked");
        let new_url = redirect_target(&request.full_url, &location);
        let Some(new_url) = new_url else {
            return Err(Failure::Http { code, body: response.read_error_body() });
        };
        let method = request.method.as_str();
        let allowed = (matches!(code, 301 | 302 | 303 | 307 | 308) && matches!(method, "GET" | "HEAD"))
            || (matches!(code, 301 | 302 | 303) && method == "POST");
        if !allowed {
            return Err(Failure::Http { code, body: response.read_error_body() });
        }
        let new_url = new_url.replace(' ', "%20");
        let repeats = visited.iter().find(|(u, _)| *u == new_url).map_or(0, |(_, n)| *n);
        if repeats >= MAX_REPEATS || visited.len() >= MAX_REDIRECTIONS {
            return Err(Failure::Http { code, body: response.read_error_body() });
        }
        match visited.iter_mut().find(|(u, _)| *u == new_url) {
            Some(entry) => entry.1 += 1,
            None => visited.push((new_url.clone(), 1)),
        }
        if let Err(failure) = response.read_body() {
            return Err(match failure {
                BodyFailure::Io(reason, _) => Failure::Other(Error::Os(OsError::plain(reason))),
                BodyFailure::Other(err) => Failure::Other(err),
            });
        }
        let headers: Vec<(&str, String)> = request
            .headers
            .iter()
            .filter(|(name, _)| !matches!(name.to_lowercase().as_str(), "content-length" | "content-type"))
            .map(|(name, value)| (name.as_str(), value.clone()))
            .collect();
        let new_method = if method == "HEAD" { "HEAD" } else { "GET" };
        request = Request::new(&new_url, new_method, None, &headers).map_err(Failure::Other)?;
    }
}

/// The URL a redirect's Location leads to (urlparse, quote, urljoin), or None when Python refuses the scheme.
fn redirect_target(base: &str, location: &str) -> Option<String> {
    let scheme = location.split_once(':').map(|(s, _)| s).filter(|s| {
        !s.is_empty() && s.chars().next().is_some_and(|c| c.is_ascii_alphabetic())
            && s.chars().all(|c| c.is_ascii_alphanumeric() || "+-.".contains(c))
    });
    let scheme = scheme.map(str::to_ascii_lowercase);
    if let Some(scheme) = &scheme {
        if !matches!(scheme.as_str(), "http" | "https" | "ftp") {
            return None;
        }
    }
    // quote(newurl, encoding="iso-8859-1", safe=string.punctuation)
    let mut quoted = String::new();
    for ch in location.chars() {
        if ch.is_ascii_alphanumeric() || (ch.is_ascii_punctuation()) {
            quoted.push(ch);
        } else {
            let code = ch as u32;
            if code <= 0xff {
                quoted.push_str(&format!("%{code:02X}"));
            } else {
                for byte in ch.to_string().as_bytes() {
                    quoted.push_str(&format!("%{byte:02X}"));
                }
            }
        }
    }
    Some(urljoin(base, &quoted))
}

/// urllib.parse.urljoin for the reference forms a Location header uses.
fn urljoin(base: &str, reference: &str) -> String {
    if reference.is_empty() {
        return base.to_string();
    }
    let (base_scheme, base_rest) = base.split_once(':').unwrap_or(("", base));
    if let Some((scheme, _)) = reference.split_once(':') {
        if !scheme.contains('/') && !scheme.is_empty() && scheme.to_ascii_lowercase() != base_scheme.to_ascii_lowercase() {
            return reference.to_string();
        }
    }
    let reference = match reference.split_once(':') {
        Some((scheme, rest)) if scheme.eq_ignore_ascii_case(base_scheme) && !scheme.contains('/') => rest,
        _ => reference,
    };
    if reference.starts_with("//") {
        return format!("{base_scheme}:{reference}");
    }
    let after = base_rest.strip_prefix("//").unwrap_or(base_rest);
    let netloc_end = after.find(['/', '?', '#']).unwrap_or(after.len());
    let netloc = &after[..netloc_end];
    let base_path = after[netloc_end..].split(['?', '#']).next().unwrap_or("");
    let prefix = format!("{base_scheme}://{netloc}");
    if reference.starts_with('/') {
        return format!("{prefix}{}", remove_dot_segments(reference));
    }
    if reference.starts_with('?') {
        return format!("{prefix}{base_path}{reference}");
    }
    let dir = &base_path[..base_path.rfind('/').map_or(0, |i| i + 1)];
    let dir = if dir.is_empty() { "/" } else { dir };
    format!("{prefix}{}", remove_dot_segments(&format!("{dir}{reference}")))
}

fn remove_dot_segments(path: &str) -> String {
    let (path, tail) = match path.find(['?', '#']) {
        Some(at) => (&path[..at], &path[at..]),
        None => (path, ""),
    };
    let mut out: Vec<&str> = Vec::new();
    let segments: Vec<&str> = path.split('/').collect();
    for (i, segment) in segments.iter().enumerate() {
        let last = i + 1 == segments.len();
        match *segment {
            "." => {
                if last {
                    out.push("");
                }
            }
            ".." => {
                if out.len() > 1 {
                    out.pop();
                }
                if last {
                    out.push("");
                }
            }
            other => out.push(other),
        }
    }
    format!("{}{tail}", out.join("/"))
}

// --- one exchange (http.client) ------------------------------------------------------------------------------

/// "'latin-1' codec can't encode character '中' in position 7: ordinal not in range(256)".
fn encode_error(codec: &str, text: &str, limit: u32) -> Option<String> {
    let chars: Vec<char> = text.chars().collect();
    let start = chars.iter().position(|c| *c as u32 >= limit)?;
    let mut end = start;
    while end < chars.len() && chars[end] as u32 >= limit {
        end += 1;
    }
    let escape = |c: char| {
        let code = c as u32;
        if code <= 0xff { format!("\\x{code:02x}") } else if code <= 0xffff { format!("\\u{code:04x}") } else { format!("\\U{code:08x}") }
    };
    Some(if end - start == 1 {
        format!("'{codec}' codec can't encode character '{}' in position {start}: ordinal not in range({limit})",
                escape(chars[start]))
    } else {
        format!("'{codec}' codec can't encode characters in position {start}-{}: ordinal not in range({limit})", end - 1)
    })
}

/// repr() of bytes.
fn bytes_repr(bytes: &[u8]) -> String {
    let quote = if bytes.contains(&b'\'') && !bytes.contains(&b'"') { b'"' } else { b'\'' };
    let mut out = String::from("b");
    out.push(quote as char);
    for &b in bytes {
        match b {
            b'\\' => out.push_str("\\\\"),
            b'\t' => out.push_str("\\t"),
            b'\n' => out.push_str("\\n"),
            b'\r' => out.push_str("\\r"),
            _ if b == quote => {
                out.push('\\');
                out.push(b as char);
            }
            0x20..=0x7e => out.push(b as char),
            _ => out.push_str(&format!("\\x{b:02x}")),
        }
    }
    out.push(quote as char);
    out
}

fn control_char(text: &str) -> Option<char> {
    text.chars().find(|c| (*c as u32) <= 0x20 || *c as u32 == 0x7f)
}

/// http.client's putrequest/putheader checks and encoding: the request head as bytes.
fn encode_head(method: &str, selector: &str, host: &str, headers: &[(String, String)]) -> Result<Vec<u8>, Error> {
    let url = if selector.is_empty() { "/" } else { selector };
    if let Some(found) = control_char(url) {
        return Err(Error::value(format!("URL can't contain control characters. {} (found at least {})",
                                        py::repr(url), py::repr(&found.to_string()))));
    }
    if let Some(found) = control_char(host) {
        return Err(Error::value(format!("URL can't contain control characters. {} (found at least {})",
                                        py::repr(host), py::repr(&found.to_string()))));
    }
    let line = format!("{method} {url} HTTP/1.1");
    if let Some(message) = encode_error("ascii", &line, 128) {
        return Err(Error::value(message));
    }
    let mut head = line.into_bytes();
    head.extend_from_slice(b"\r\nAccept-Encoding: identity");
    for (name, value) in headers {
        if let Some(message) = encode_error("latin-1", value, 256) {
            return Err(Error::value(message));
        }
        let encoded: Vec<u8> = value.chars().map(|c| c as u8).collect();
        if illegal_header_value(&encoded) {
            return Err(Error::value(format!("Invalid header value {}", bytes_repr(&encoded))));
        }
        head.extend_from_slice(b"\r\n");
        head.extend_from_slice(name.as_bytes());
        head.extend_from_slice(b": ");
        head.extend_from_slice(&encoded);
    }
    head.extend_from_slice(b"\r\n\r\n");
    Ok(head)
}

/// _is_illegal_header_value: \n not followed by space or tab, \r not followed by space, tab or \n.
fn illegal_header_value(value: &[u8]) -> bool {
    (0..value.len()).any(|i| match value[i] {
        b'\n' => !matches!(value.get(i + 1), Some(b' ' | b'\t')),
        b'\r' => !matches!(value.get(i + 1), Some(b' ' | b'\t' | b'\n')),
        _ => false,
    })
}

/// HTTPConnection._get_hostport: "h:80" -> ("h", 80), "[::1]:8040" -> ("::1", 8040), no port -> 80.
fn host_port(host: &str) -> Result<(String, u16), Error> {
    let colon = host.rfind(':');
    let bracket = host.rfind(']');
    let (mut name, port) = match colon {
        Some(i) if bracket.is_none_or(|j| i > j) => {
            let text = &host[i + 1..];
            let port = if text.is_empty() {
                80
            } else {
                match py::strip(text).trim_start_matches('+').parse::<u16>() {
                    Ok(port) => port,
                    Err(_) => return Err(Error::value(format!("nonnumeric port: '{text}'"))),
                }
            };
            (host[..i].to_string(), port)
        }
        _ => (host.to_string(), 80),
    };
    if name.starts_with('[') && name.ends_with(']') && name.len() >= 2 {
        name = name[1..name.len() - 1].to_string();
    }
    Ok((name, port))
}

/// socket.getaddrinfo(host, port, 0, SOCK_STREAM), with Python's gaierror text on failure.
fn resolve(host: &str, port: u16) -> Result<Vec<SocketAddr>, OsError> {
    let c_host = CString::new(host).map_err(|_| OsError::plain("embedded null character"))?;
    let c_port = CString::new(port.to_string()).expect("digits");
    // SAFETY: zeroed addrinfo is a valid "no hints" value; getaddrinfo fills `list` on success, freed below.
    let mut hints: libc::addrinfo = unsafe { std::mem::zeroed() };
    hints.ai_family = libc::AF_UNSPEC;
    hints.ai_socktype = libc::SOCK_STREAM;
    let mut list: *mut libc::addrinfo = std::ptr::null_mut();
    let code = unsafe { libc::getaddrinfo(c_host.as_ptr(), c_port.as_ptr(), &hints, &mut list) };
    if code != 0 {
        if code == libc::EAI_SYSTEM {
            return Err(OsError::from_io(&std::io::Error::last_os_error(), None));
        }
        // SAFETY: gai_strerror returns a static NUL-terminated message.
        let message = unsafe { CStr::from_ptr(libc::gai_strerror(code)) }.to_string_lossy().into_owned();
        return Err(OsError { errno: Some(code), message, filename: None });
    }
    let mut addresses = Vec::new();
    let mut entry = list;
    while !entry.is_null() {
        // SAFETY: entries of a successful getaddrinfo list are valid until freeaddrinfo.
        let info = unsafe { &*entry };
        let address = match info.ai_family {
            libc::AF_INET => {
                let sa = unsafe { &*(info.ai_addr as *const libc::sockaddr_in) };
                Some(SocketAddr::from((u32::from_be(sa.sin_addr.s_addr).to_be_bytes(), u16::from_be(sa.sin_port))))
            }
            libc::AF_INET6 => {
                let sa = unsafe { &*(info.ai_addr as *const libc::sockaddr_in6) };
                Some(SocketAddr::V6(std::net::SocketAddrV6::new(
                    sa.sin6_addr.s6_addr.into(), u16::from_be(sa.sin6_port), sa.sin6_flowinfo, sa.sin6_scope_id)))
            }
            _ => None,
        };
        addresses.extend(address);
        entry = info.ai_next;
    }
    // SAFETY: `list` came from getaddrinfo and is freed once.
    unsafe { libc::freeaddrinfo(list) };
    Ok(addresses)
}

fn duration(seconds: f64) -> Duration {
    Duration::from_secs_f64(seconds.max(1e-6))
}

fn is_timeout(err: &std::io::Error) -> bool {
    matches!(err.kind(), std::io::ErrorKind::TimedOut | std::io::ErrorKind::WouldBlock)
}

/// An OSError from the socket, as urllib reports it: (reason text, is a timeout).
fn socket_failure(err: &std::io::Error, wrapped: bool) -> Failure {
    if is_timeout(err) {
        return Failure::Url { reason: String::new(), timeout: true };
    }
    let text = OsError::from_io(err, None).to_string();
    Failure::Url { reason: if wrapped { format!("<urlopen error {text}>") } else { text }, timeout: false }
}

/// socket.create_connection: each address in turn, the last error if none connects.
fn connect(host: &str, port: u16, timeout_s: f64) -> Result<TcpStream, Failure> {
    let addresses = resolve(host, port)
        .map_err(|err| Failure::Url { reason: format!("<urlopen error {err}>"), timeout: false })?;
    let mut last = None;
    for address in addresses {
        match TcpStream::connect_timeout(&address, duration(timeout_s)) {
            Ok(stream) => return Ok(stream),
            Err(err) => last = Some(err),
        }
    }
    Err(match last {
        Some(err) => socket_failure(&err, true),
        None => Failure::Url { reason: "<urlopen error getaddrinfo returns an empty list>".into(), timeout: false },
    })
}

/// sock.sendall with Python's timeout: the whole send may take at most the timeout.
fn send_all(stream: &mut TcpStream, data: &[u8], timeout_s: f64) -> std::io::Result<()> {
    let deadline = Instant::now() + duration(timeout_s);
    let mut sent = 0;
    while sent < data.len() {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Err(std::io::Error::from(std::io::ErrorKind::TimedOut));
        }
        stream.set_write_timeout(Some(left))?;
        match stream.write(&data[sent..]) {
            Ok(0) => return Err(std::io::Error::from(std::io::ErrorKind::WriteZero)),
            Ok(n) => sent += n,
            Err(err) if err.kind() == std::io::ErrorKind::Interrupted => {}
            Err(err) => return Err(err),
        }
    }
    Ok(())
}

/// do_open: one request and the response head.
fn do_open(request: &Request, timeout_s: f64) -> Result<Response, Failure> {
    match request.scheme.as_str() {
        "http" => {}
        other => {
            return Err(Failure::Url { reason: format!("<urlopen error unknown url type: {other}>"), timeout: false });
        }
    }
    let Some(host) = request.host.clone() else {
        return Err(Failure::Url { reason: "<urlopen error no host given>".into(), timeout: false });
    };
    let (name, port) = host_port(&host).map_err(Failure::Other)?;
    let headers = request.wire_headers(&host);
    let head = encode_head(&request.method, &request.selector, &name, &headers).map_err(Failure::Other)?;
    let mut stream = connect(&name, port, timeout_s)?;
    send_all(&mut stream, &head, timeout_s).map_err(|err| socket_failure(&err, true))?;
    if let Some(data) = &request.data {
        send_all(&mut stream, data, timeout_s).map_err(|err| socket_failure(&err, true))?;
    }
    stream.set_read_timeout(Some(duration(timeout_s))).map_err(|err| socket_failure(&err, false))?;
    Response::begin(BufReader::new(stream))
}

enum BodyFailure {
    /// An OSError while reading: its text, and whether it is a timeout.
    Io(String, bool),
    Other(Error),
}

struct Response {
    status: u16,
    headers: Vec<(String, String)>,
    reader: BufReader<TcpStream>,
    chunked: bool,
    length: Option<usize>,
}

fn incomplete_read(read: usize, expected: Option<usize>) -> Error {
    let more = expected.map_or(String::new(), |n| format!(", {n} more expected"));
    Error::unexpected("http.client.IncompleteRead", format!("IncompleteRead({read} bytes read{more})"))
}

/// int(text) for an HTTP header value; None where Python raises ValueError.
fn py_int(text: &str) -> Option<i64> {
    let text = py::strip(text);
    let (negative, digits) = match text.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, text.strip_prefix('+').unwrap_or(text)),
    };
    let bytes = digits.as_bytes();
    if bytes.is_empty() || bytes[0] == b'_' || bytes[bytes.len() - 1] == b'_' || digits.contains("__") {
        return None;
    }
    let plain: String = digits.chars().filter(|c| *c != '_').collect();
    if !plain.chars().all(|c| py::decimal_value(c).is_some()) {
        return None;
    }
    let ascii: String = plain.chars().map(|c| char::from_digit(py::decimal_value(c).expect("digit"), 10).expect("0-9")).collect();
    let value: i64 = ascii.parse().ok()?;
    Some(if negative { -value } else { value })
}

impl Response {
    /// readline(_MAXLINE + 1).
    fn read_line(reader: &mut BufReader<TcpStream>) -> std::io::Result<Vec<u8>> {
        let mut line = Vec::new();
        reader.by_ref().take(MAX_LINE as u64 + 1).read_until(b'\n', &mut line)?;
        Ok(line)
    }

    fn begin(mut reader: BufReader<TcpStream>) -> Result<Response, Failure> {
        let io = |err: std::io::Error| socket_failure(&err, false);
        let unexpected = |class: &str, message: String| Failure::Other(Error::unexpected(class, message));
        let status = loop {
            let raw = Self::read_line(&mut reader).map_err(io)?;
            if raw.len() > MAX_LINE {
                return Err(unexpected("http.client.LineTooLong", "got more than 65536 bytes when reading status line".into()));
            }
            if raw.is_empty() {
                return Err(Failure::Url { reason: "Remote end closed connection without response".into(), timeout: false });
            }
            let line: String = raw.iter().map(|&b| b as char).collect();
            let parts: Vec<&str> = line.split(py::is_space).filter(|p| !p.is_empty()).collect();
            let (version, code) = match parts.len() {
                0 | 1 => ("", ""),
                _ => (parts[0], parts[1]),
            };
            if !version.starts_with("HTTP/") {
                return Err(unexpected("http.client.BadStatusLine", line));
            }
            let status = match py_int(code) {
                Some(status) if (100..=999).contains(&status) => status as u16,
                _ => return Err(unexpected("http.client.BadStatusLine", line)),
            };
            if status != 100 {
                if version != "HTTP/1.0" && !version.starts_with("HTTP/1.") {
                    return Err(unexpected("http.client.UnknownProtocol", version.to_string()));
                }
                break status;
            }
            loop {
                let skip = Self::read_line(&mut reader).map_err(io)?;
                if skip.len() > MAX_LINE {
                    return Err(unexpected("http.client.LineTooLong", "got more than 65536 bytes when reading header line".into()));
                }
                if skip.iter().all(|b| b.is_ascii_whitespace()) {
                    break;
                }
            }
        };
        let mut lines: Vec<String> = Vec::new();
        loop {
            let raw = Self::read_line(&mut reader).map_err(io)?;
            if raw.len() > MAX_LINE {
                return Err(unexpected("http.client.LineTooLong", "got more than 65536 bytes when reading header line".into()));
            }
            lines.push(raw.iter().map(|&b| b as char).collect());
            if lines.len() > MAX_HEADERS {
                return Err(unexpected("http.client.HTTPException", "got more than 100 headers".into()));
            }
            if raw == b"\r\n" || raw == b"\n" || raw.is_empty() {
                break;
            }
        }
        let mut headers: Vec<(String, String)> = Vec::new();
        for line in &lines {
            if line.starts_with([' ', '\t']) {
                if let Some(last) = headers.last_mut() {
                    last.1.push_str(line.trim_end_matches(['\r', '\n']));
                }
            } else if let Some((name, value)) = line.split_once(':') {
                headers.push((name.to_string(), value.trim_start_matches([' ', '\t']).trim_end_matches(['\r', '\n']).to_string()));
            }
        }
        let mut response = Response { status, headers, reader, chunked: false, length: None };
        response.chunked = response.header("transfer-encoding").is_some_and(|v| v.to_lowercase() == "chunked");
        if !response.chunked {
            response.length = response.header("content-length").and_then(|v| py_int(&v)).filter(|n| *n >= 0).map(|n| n as usize);
        }
        if status == 204 || status == 304 || (100..200).contains(&status) {
            response.length = Some(0);
        }
        Ok(response)
    }

    fn header(&self, name: &str) -> Option<String> {
        self.headers.iter().find(|(n, _)| n.eq_ignore_ascii_case(name)).map(|(_, v)| v.clone())
    }

    /// _safe_read(amount).
    fn safe_read(&mut self, amount: usize) -> Result<Vec<u8>, BodyFailure> {
        let mut data = Vec::with_capacity(amount.min(1 << 20));
        loop {
            let want = amount - data.len();
            if want == 0 {
                return Ok(data);
            }
            let mut buffer = vec![0u8; want.min(1 << 16)];
            match self.reader.read(&mut buffer) {
                Ok(0) => {
                    let read = data.len();
                    return Err(BodyFailure::Other(incomplete_read(read, Some(amount - read))));
                }
                Ok(n) => data.extend_from_slice(&buffer[..n]),
                Err(err) if err.kind() == std::io::ErrorKind::Interrupted => {}
                Err(err) => return Err(Self::io_failure(&err)),
            }
        }
    }

    fn io_failure(err: &std::io::Error) -> BodyFailure {
        if is_timeout(err) {
            BodyFailure::Io("timed out".into(), true)
        } else {
            BodyFailure::Io(OsError::from_io(err, None).to_string(), false)
        }
    }

    fn read_chunked(&mut self) -> Result<Vec<u8>, BodyFailure> {
        let mut value = Vec::new();
        let mut first = true;
        let result = (|| -> Result<(), BodyFailure> {
            loop {
                if !first {
                    self.safe_read(2)?;
                }
                first = false;
                let line = Self::read_line(&mut self.reader).map_err(|e| Self::io_failure(&e))?;
                if line.len() > MAX_LINE {
                    return Err(BodyFailure::Other(Error::unexpected(
                        "http.client.LineTooLong", "got more than 65536 bytes when reading chunk size")));
                }
                let size_text = match line.iter().position(|&b| b == b';') {
                    Some(at) => &line[..at],
                    None => &line[..],
                };
                let text = String::from_utf8_lossy(size_text);
                let text = text.trim_matches(|c: char| c.is_ascii_whitespace());
                let digits = text.strip_prefix("0x").or_else(|| text.strip_prefix("0X")).unwrap_or(text);
                let Ok(size) = usize::from_str_radix(&digits.replace('_', ""), 16) else {
                    return Err(BodyFailure::Other(incomplete_read(0, None)));
                };
                if digits.is_empty() || digits.starts_with('+') {
                    return Err(BodyFailure::Other(incomplete_read(0, None)));
                }
                if size == 0 {
                    loop {
                        let trailer = Self::read_line(&mut self.reader).map_err(|e| Self::io_failure(&e))?;
                        if trailer == b"\r\n" || trailer == b"\n" || trailer.is_empty() {
                            return Ok(());
                        }
                    }
                }
                let chunk = self.safe_read(size)?;
                value.extend_from_slice(&chunk);
            }
        })();
        match result {
            Ok(()) => Ok(value),
            Err(BodyFailure::Other(Error::Unexpected { class, .. })) if class == "http.client.IncompleteRead" => {
                Err(BodyFailure::Other(incomplete_read(value.len(), None)))
            }
            Err(other) => Err(other),
        }
    }

    /// response.read(): the whole body.
    fn read_body(&mut self) -> Result<Vec<u8>, BodyFailure> {
        if self.chunked {
            return self.read_chunked();
        }
        match self.length {
            Some(length) => self.safe_read(length),
            None => {
                let mut data = Vec::new();
                loop {
                    let mut buffer = [0u8; 65536];
                    match self.reader.read(&mut buffer) {
                        Ok(0) => return Ok(data),
                        Ok(n) => data.extend_from_slice(&buffer[..n]),
                        Err(err) if err.kind() == std::io::ErrorKind::Interrupted => {}
                        Err(err) => return Err(Self::io_failure(&err)),
                    }
                }
            }
        }
    }

    /// HTTPError.read() inside _send's handler: its failures are not the service's (an OSError or a crash).
    fn read_error_body(&mut self) -> Result<Vec<u8>, Error> {
        self.read_body().map_err(|failure| match failure {
            BodyFailure::Io(reason, _) => Error::Os(OsError::plain(reason)),
            BodyFailure::Other(err) => err,
        })
    }
}
