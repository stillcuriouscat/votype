//! The part of Python 3.12's http.server that the settings page runs on, done the way Python does it:
//! ThreadingHTTPServer (a thread per connection, SO_REUSEADDR, listen backlog 5, a 0.2 s poll for shutdown) and
//! BaseHTTPRequestHandler with protocol_version "HTTP/1.0" (one request per connection): the request line and
//! header parsing (http.client.parse_headers and the email compat32 parser), send_error's HTML error page and
//! the HTTP/0.9 replies without a status line. An error the handler does not catch is printed as socketserver's
//! handle_error block, and the client gets no reply.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::{Shutdown, TcpListener, TcpStream};
use std::os::fd::{AsRawFd, FromRawFd};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;

use crate::error::Error;
use crate::py::{self, OsError};

const PROTOCOL_VERSION: &str = "HTTP/1.0";
const DEFAULT_REQUEST_VERSION: &str = "HTTP/0.9";
const MAX_LINE: usize = 65536;
const MAX_HEADERS: usize = 100;
const LISTEN_BACKLOG: i32 = 5; // socketserver.TCPServer.request_queue_size
const POLL_INTERVAL_MS: i32 = 200; // serve_forever(0.2)
const ERROR_CONTENT_TYPE: &str = "text/html;charset=utf-8";

/// (phrase, description) of the status codes this server sends (http.HTTPStatus, Python 3.12).
fn status_texts(code: u16) -> (&'static str, &'static str) {
    match code {
        200 => ("OK", "Request fulfilled, document follows"),
        400 => ("Bad Request", "Bad request syntax or unsupported method"),
        403 => ("Forbidden", "Request forbidden -- authorization will not help"),
        404 => ("Not Found", "Nothing matches the given URI"),
        413 => ("Request Entity Too Large", "Entity is too large"),
        414 => ("Request-URI Too Long", "URI is too long"),
        415 => ("Unsupported Media Type", "Entity body in unsupported format"),
        431 => (
            "Request Header Fields Too Large",
            "The server is unwilling to process the request because its header fields are too large",
        ),
        500 => ("Internal Server Error", "Server got itself in trouble"),
        501 => ("Not Implemented", "Server does not support this operation"),
        505 => ("HTTP Version Not Supported", "Cannot fulfill request"),
        _ => ("???", "???"),
    }
}

/// The headers as http.client.parse_headers hands them over (email.message.Message, compat32 policy).
pub struct Headers(Vec<(String, String)>);

impl Headers {
    /// Message.get(name): the first header of that name, any case.
    pub fn get(&self, name: &str) -> Option<&str> {
        let name = name.to_ascii_lowercase();
        self.0.iter().find(|(key, _)| key.to_ascii_lowercase() == name).map(|(_, value)| value.as_str())
    }

    /// Message.get_content_type(): the type without parameters, lower case; text/plain when missing or invalid.
    pub fn content_type(&self) -> String {
        let Some(value) = self.get("content-type") else { return "text/plain".to_string() };
        let ctype = py::strip(value.split_once(';').map_or(value, |(before, _)| before)).to_lowercase();
        if ctype.matches('/').count() != 1 { "text/plain".to_string() } else { ctype }
    }
}

/// email.feedparser's headerRE: "From ", a run of [\041-\071\073-\176] then ':', or a leading space or tab.
fn is_header_line(line: &str) -> bool {
    if line.starts_with("From ") || line.starts_with([' ', '\t']) {
        return true;
    }
    line.chars().find(|&c| !matches!(c, '\x21'..='\x39' | '\x3b'..='\x7e')) == Some(':')
}

/// The lines of `text` with their ends; "\r\n", "\r" and "\n" all end a line (email's BufferedSubFile).
fn split_lines(text: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let bytes = text.as_bytes();
    let (mut start, mut i) = (0, 0);
    while i < bytes.len() {
        match bytes[i] {
            b'\r' if bytes.get(i + 1) == Some(&b'\n') => {
                lines.push(&text[start..i + 2]);
                i += 2;
                start = i;
            }
            b'\r' | b'\n' => {
                lines.push(&text[start..i + 1]);
                i += 1;
                start = i;
            }
            _ => i += 1,
        }
    }
    if start < bytes.len() {
        lines.push(&text[start..]);
    }
    lines
}

/// compat32 header_source_parse: the name, and the value without leading blanks and the final line end.
fn header_source_parse(lines: &[&str]) -> (String, String) {
    let (name, value) = lines[0].split_once(':').expect("a header line has a colon");
    let mut value = value.trim_start_matches([' ', '\t']).to_string();
    for continuation in &lines[1..] {
        value.push_str(continuation);
    }
    (name.to_string(), value.trim_end_matches(['\r', '\n']).to_string())
}

/// email.parser.Parser().parsestr(text) as far as the headers go (FeedParser._parsegen and _parse_headers).
fn parse_header_text(text: &str) -> Headers {
    let lines: Vec<&str> = split_lines(text).into_iter().take_while(|line| is_header_line(line)).collect();
    let mut headers = Vec::new();
    let mut current: Vec<&str> = Vec::new();
    for (lineno, line) in lines.iter().enumerate() {
        if line.starts_with([' ', '\t']) {
            if !current.is_empty() {
                current.push(line); // a continuation; one before any header is ignored
            }
            continue;
        }
        if !current.is_empty() {
            headers.push(header_source_parse(&current));
            current.clear();
        }
        if line.starts_with("From ") {
            if lineno == 0 {
                continue; // the Unix "From " envelope line
            } else if lineno == lines.len() - 1 {
                break; // probably the first line of the body
            }
            continue; // a misplaced envelope line is ignored
        }
        if line.starts_with(':') {
            continue; // no header name
        }
        current.push(line);
    }
    if !current.is_empty() {
        headers.push(header_source_parse(&current));
    }
    Headers(headers)
}

/// bytes decoded as ISO-8859-1, as http.server reads the request line and http.client the headers.
fn latin1(bytes: &[u8]) -> String {
    bytes.iter().map(|&b| b as char).collect()
}

/// html.escape(text, quote=False).
fn html_escape(text: &str) -> String {
    text.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;")
}

/// email.utils.formatdate(usegmt=True) for now.
fn http_date() -> String {
    const DAYS: [&str; 7] = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
    const MONTHS: [&str; 12] = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    // SAFETY: time(NULL) and gmtime_r with valid pointers.
    let tm = unsafe {
        let now = libc::time(std::ptr::null_mut());
        let mut tm: libc::tm = std::mem::zeroed();
        libc::gmtime_r(&now, &mut tm);
        tm
    };
    format!("{}, {:02} {} {:04} {:02}:{:02}:{:02} GMT", DAYS[tm.tm_wday as usize], tm.tm_mday,
            MONTHS[tm.tm_mon as usize], tm.tm_year + 1900, tm.tm_hour, tm.tm_min, tm.tm_sec)
}

fn io_error(err: std::io::Error) -> Error {
    Error::Os(OsError::from_io(&err, None))
}

/// One connection's request and reply: what a do_GET / do_POST method of BaseHTTPRequestHandler sees.
pub struct Exchange {
    reader: BufReader<TcpStream>,
    writer: TcpStream,
    request_version: String,
    command: Option<String>,
    path: String,
    headers: Headers,
}

impl Exchange {
    pub fn command(&self) -> &str {
        self.command.as_deref().unwrap_or("")
    }

    /// The request target as sent, a leading run of slashes reduced to one.
    pub fn path(&self) -> &str {
        &self.path
    }

    pub fn headers(&self) -> &Headers {
        &self.headers
    }

    /// self.rfile.read(length): up to `length` bytes of the body, fewer when the client closes first.
    pub fn read_body(&mut self, length: usize) -> Result<Vec<u8>, Error> {
        let mut body = Vec::new();
        (&mut self.reader).take(length as u64).read_to_end(&mut body).map_err(io_error)?;
        Ok(body)
    }

    /// readline(limit): bytes up to and including "\n", at most `limit` of them.
    fn read_line(&mut self, limit: usize) -> Result<Vec<u8>, Error> {
        let mut line = Vec::new();
        while line.len() < limit {
            let available = match self.reader.fill_buf() {
                Ok(available) => available,
                Err(err) if err.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(err) => return Err(io_error(err)),
            };
            if available.is_empty() {
                break;
            }
            let room = &available[..available.len().min(limit - line.len())];
            let (taken, done) = match room.iter().position(|&b| b == b'\n') {
                Some(end) => (end + 1, true),
                None => (room.len(), false),
            };
            line.extend_from_slice(&room[..taken]);
            self.reader.consume(taken);
            if done {
                break;
            }
        }
        Ok(line)
    }

    fn is_http09(&self) -> bool {
        self.request_version == DEFAULT_REQUEST_VERSION
    }

    /// send_response + send_header + end_headers: the status line and headers (none for an HTTP/0.9 request).
    fn write_head(&mut self, code: u16, message: &str, headers: &[(&str, String)]) -> Result<(), Error> {
        if self.is_http09() {
            return Ok(());
        }
        let mut head = format!("{PROTOCOL_VERSION} {code} {message}\r\nServer: votype \r\nDate: {}\r\n", http_date());
        for (name, value) in headers {
            head.push_str(&format!("{name}: {value}\r\n"));
        }
        head.push_str("\r\n");
        let bytes: Vec<u8> = head.chars().map(|c| c as u8).collect(); // latin-1; every text here is
        self.writer.write_all(&bytes).map_err(io_error)
    }

    /// A reply: the status with its standard phrase, `headers`, then `body`.
    pub fn send(&mut self, code: u16, headers: &[(&str, String)], body: &[u8]) -> Result<(), Error> {
        self.write_head(code, status_texts(code).0, headers)?;
        self.writer.write_all(body).map_err(io_error)
    }

    /// send_error: the status line carries `message`, the body is the HTML error page (none for HEAD).
    fn send_error(&mut self, code: u16, message: Option<&str>, explain: Option<&str>) -> Result<(), Error> {
        let (short, long) = status_texts(code);
        let message = message.unwrap_or(short);
        let explain = explain.unwrap_or(long);
        let body = format!(
            "<!DOCTYPE HTML>\n<html lang=\"en\">\n    <head>\n        <meta charset=\"utf-8\">\n        \
             <title>Error response</title>\n    </head>\n    <body>\n        <h1>Error response</h1>\n        \
             <p>Error code: {code}</p>\n        <p>Message: {}.</p>\n        \
             <p>Error code explanation: {code} - {}.</p>\n    </body>\n</html>\n",
            html_escape(message), html_escape(explain));
        let headers = [("Connection", "close".to_string()), ("Content-Type", ERROR_CONTENT_TYPE.to_string()),
                       ("Content-Length", body.len().to_string())];
        self.write_head(code, message, &headers)?;
        if self.command.as_deref() != Some("HEAD") {
            self.writer.write_all(body.as_bytes()).map_err(io_error)?;
        }
        Ok(())
    }

    /// parse_request: Ok(false) when the request was refused (any error reply is sent).
    fn parse_request(&mut self, raw: &[u8]) -> Result<bool, Error> {
        let requestline = latin1(raw).trim_end_matches(['\r', '\n']).to_string();
        let words: Vec<&str> = requestline.split(py::is_space).filter(|w| !w.is_empty()).collect();
        if words.is_empty() {
            return Ok(false);
        }
        if words.len() >= 3 {
            let version = words[words.len() - 1];
            let base = version.strip_prefix("HTTP/");
            let numbers: Option<Vec<u64>> = base.and_then(|base| {
                let parts: Vec<&str> = base.split('.').collect();
                let valid = parts.len() == 2
                    && parts.iter().all(|p| !p.is_empty() && p.chars().count() <= 10 && p.bytes().all(|b| b.is_ascii_digit()));
                valid.then(|| parts.iter().map(|p| p.parse().expect("ten ASCII digits fit")).collect())
            });
            let Some(numbers) = numbers else {
                self.send_error(400, Some(&format!("Bad request version ({})", py::repr(version))), None)?;
                return Ok(false);
            };
            if numbers[0] >= 2 {
                let base = base.expect("checked");
                self.send_error(505, Some(&format!("Invalid HTTP version ({base})")), None)?;
                return Ok(false);
            }
            self.request_version = version.to_string();
        }
        if !(2..=3).contains(&words.len()) {
            self.send_error(400, Some(&format!("Bad request syntax ({})", py::repr(&requestline))), None)?;
            return Ok(false);
        }
        let (command, path) = (words[0], words[1]);
        if words.len() == 2 && command != "GET" {
            self.send_error(400, Some(&format!("Bad HTTP/0.9 request type ({})", py::repr(command))), None)?;
            return Ok(false);
        }
        self.command = Some(command.to_string());
        self.path = if path.starts_with("//") { format!("/{}", path.trim_start_matches('/')) } else { path.to_string() };
        let mut lines = Vec::new();
        for count in 1.. {
            let line = self.read_line(MAX_LINE + 1)?;
            if line.len() > MAX_LINE {
                self.send_error(431, Some("Line too long"),
                                Some(&format!("got more than {MAX_LINE} bytes when reading header line")))?;
                return Ok(false);
            }
            let end = matches!(line.as_slice(), b"\r\n" | b"\n" | b"");
            lines.extend_from_slice(&line);
            if count > MAX_HEADERS {
                self.send_error(431, Some("Too many headers"), Some(&format!("got more than {MAX_HEADERS} headers")))?;
                return Ok(false);
            }
            if end {
                break;
            }
        }
        self.headers = parse_header_text(&latin1(&lines));
        Ok(true)
    }

    /// handle_one_request: read and parse the request, then hand GET and POST to `handler`.
    fn handle(&mut self, handler: &dyn Fn(&mut Exchange) -> Result<(), Error>) -> Result<(), Error> {
        let raw = self.read_line(MAX_LINE + 1)?;
        if raw.len() > MAX_LINE {
            self.request_version = String::new();
            self.command = Some(String::new());
            return self.send_error(414, None, None);
        }
        if raw.is_empty() || !self.parse_request(&raw)? {
            return Ok(());
        }
        match self.command() {
            "GET" | "POST" => handler(self)?,
            other => {
                let message = format!("Unsupported method ({})", py::repr(other));
                self.send_error(501, Some(&message), None)?;
            }
        }
        self.writer.flush().map_err(io_error)
    }
}

/// The Python class an uncaught error is printed with.
fn python_class(err: &Error) -> String {
    match err {
        Error::Unexpected { class, .. } => class.clone(),
        Error::Os(err) => match err.errno {
            Some(libc::EPIPE) | Some(libc::ESHUTDOWN) => "BrokenPipeError",
            Some(libc::ECONNRESET) => "ConnectionResetError",
            Some(libc::ECONNABORTED) => "ConnectionAbortedError",
            Some(libc::ENOENT) => "FileNotFoundError",
            Some(libc::EACCES) | Some(libc::EPERM) => "PermissionError",
            Some(libc::ENOTDIR) => "NotADirectoryError",
            Some(libc::EISDIR) => "IsADirectoryError",
            Some(libc::EEXIST) => "FileExistsError",
            _ => "OSError",
        }.to_string(),
        Error::Service(_) => "votype.http_client.ServiceError".to_string(),
        Error::Value(_) => "ValueError".to_string(),
        Error::NotSaved(_) => "votype.settings.NotSaved".to_string(),
        Error::Sqlite(_) => "sqlite3.OperationalError".to_string(),
        Error::Damaged(_) => "votype.settings.SettingsDamaged".to_string(),
        Error::DaemonNotRunning(_) => "votype.daemon.DaemonNotRunning".to_string(),
        Error::DaemonNotResponding(_) => "votype.daemon.DaemonNotResponding".to_string(),
    }
}

/// socketserver.BaseServer.handle_error, for an error the request handler did not catch.
fn print_handle_error(peer: &str, err: &Error) {
    let rule = "-".repeat(40);
    let message = err.to_string();
    let last = if message.is_empty() { python_class(err) } else { format!("{}: {message}", python_class(err)) };
    eprint!("{rule}\nException occurred during processing of request from {peer}\nTraceback (most recent call last):\n  \
             (Rust build: no Python frames)\n{last}\n{rule}\n");
}

/// process_request_thread: handle one connection, then shutdown_request (SHUT_WR, close).
fn serve_connection(stream: TcpStream, handler: &dyn Fn(&mut Exchange) -> Result<(), Error>) {
    let peer = stream.peer_addr().map_or_else(|_| "None".to_string(), |a| format!("('{}', {})", a.ip(), a.port()));
    let result = stream.try_clone().map_err(io_error).and_then(|reader| {
        let mut exchange = Exchange {
            reader: BufReader::new(reader),
            writer: stream.try_clone().map_err(io_error)?,
            request_version: DEFAULT_REQUEST_VERSION.to_string(),
            command: None,
            path: String::new(),
            headers: Headers(Vec::new()),
        };
        exchange.handle(handler)
    });
    if let Err(err) = result {
        print_handle_error(&peer, &err);
    }
    let _ = stream.shutdown(Shutdown::Write);
}

fn last_os_error() -> Error {
    io_error(std::io::Error::last_os_error())
}

/// A TCP socket bound to host:0 and listening, as socketserver.TCPServer makes it.
fn bind_listener(host: std::net::Ipv4Addr) -> Result<(TcpListener, u16), Error> {
    // SAFETY: plain socket calls on a descriptor owned here until it is wrapped in a TcpListener.
    unsafe {
        let fd = libc::socket(libc::AF_INET, libc::SOCK_STREAM | libc::SOCK_CLOEXEC, 0);
        if fd < 0 {
            return Err(last_os_error());
        }
        let listener = TcpListener::from_raw_fd(fd);
        let one: libc::c_int = 1;
        let size = std::mem::size_of::<libc::c_int>() as libc::socklen_t;
        if libc::setsockopt(fd, libc::SOL_SOCKET, libc::SO_REUSEADDR, (&one as *const libc::c_int).cast(), size) != 0 {
            return Err(last_os_error());
        }
        let mut address: libc::sockaddr_in = std::mem::zeroed();
        address.sin_family = libc::AF_INET as libc::sa_family_t;
        address.sin_addr.s_addr = u32::from_ne_bytes(host.octets());
        let length = std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t;
        if libc::bind(fd, (&address as *const libc::sockaddr_in).cast(), length) != 0
            || libc::listen(fd, LISTEN_BACKLOG) != 0
        {
            return Err(last_os_error());
        }
        let port = listener.local_addr().map_err(io_error)?.port();
        Ok((listener, port))
    }
}

/// A server socket bound to host:<free port>, not serving yet.
pub struct Listening {
    pub port: u16,
    listener: TcpListener,
}

/// A running ThreadingHTTPServer.
pub struct Server {
    stopping: Arc<AtomicBool>,
    thread: Mutex<Option<JoinHandle<()>>>,
}

pub type Handler = Arc<dyn Fn(&mut Exchange) -> Result<(), Error> + Send + Sync>;

impl Listening {
    /// Bind and listen; fails like Python's server constructor, with OSError.
    pub fn bind(host: std::net::Ipv4Addr) -> Result<Listening, Error> {
        let (listener, port) = bind_listener(host)?;
        Ok(Listening { port, listener })
    }

    /// serve_forever on a thread of its own; each connection is handled on its own thread too.
    pub fn serve(self, handler: Handler) -> Result<Server, Error> {
        let stopping = Arc::new(AtomicBool::new(false));
        let flag = Arc::clone(&stopping);
        let listener = self.listener;
        let thread = std::thread::Builder::new()
            .name("settings-page".to_string())
            .spawn(move || serve_forever(listener, &flag, handler))
            .map_err(io_error)?;
        Ok(Server { stopping, thread: Mutex::new(Some(thread)) })
    }
}

impl Server {
    /// shutdown() + server_close(): the accept loop ends within one poll interval and the socket is closed;
    /// requests being handled go on on their own threads.
    pub fn stop(&self) {
        self.stopping.store(true, Ordering::SeqCst);
        let thread = self.thread.lock().unwrap_or_else(|poisoned| poisoned.into_inner()).take();
        if let Some(thread) = thread {
            let _ = thread.join();
        }
    }
}

fn serve_forever(listener: TcpListener, stopping: &AtomicBool, handler: Handler) {
    let mut poll = libc::pollfd { fd: listener.as_raw_fd(), events: libc::POLLIN, revents: 0 };
    while !stopping.load(Ordering::SeqCst) {
        // SAFETY: one valid pollfd.
        let ready = unsafe { libc::poll(&mut poll, 1, POLL_INTERVAL_MS) };
        if ready <= 0 || stopping.load(Ordering::SeqCst) {
            continue;
        }
        let Ok((stream, _)) = listener.accept() else { continue }; // _handle_request_noblock ignores OSError
        let handler = Arc::clone(&handler);
        let peer = stream.peer_addr().map_or_else(|_| "None".to_string(), |a| format!("('{}', {})", a.ip(), a.port()));
        let spawned = std::thread::Builder::new().spawn(move || serve_connection(stream, handler.as_ref()));
        if let Err(err) = spawned {
            print_handle_error(&peer, &Error::unexpected("RuntimeError", format!("can't start new thread ({err})")));
        }
    }
}
