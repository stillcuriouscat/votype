//! The daemon's socket, client side (votype/daemon.py): one daemon per config root holds the abstract Unix socket
//! "\0votype-" + the first 16 hex characters of sha256(realpath(root)). A client sends one JSON line
//! {"command": X} and reads one JSON line back. The daemon itself is a later slice.

use std::io::{Read, Write};
use std::os::fd::FromRawFd;
use std::os::unix::net::UnixStream;
use std::time::Duration;

use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::error::Error;
use crate::py::{self, OsError};

const SOCKET_PREFIX: &str = "votype-";
const SOCKET_HASH_CHARS: usize = 16;
pub const CLIENT_TIMEOUT_S: f64 = 5.0;
const MAX_REQUEST_BYTES: usize = 4096;

/// The abstract socket name, without its leading NUL.
pub fn socket_name(root: &str) -> Result<String, Error> {
    let real = py::realpath(root)?;
    let digest: String = Sha256::digest(real.as_bytes()).iter().map(|b| format!("{b:02x}")).collect();
    Ok(format!("{SOCKET_PREFIX}{}", &digest[..SOCKET_HASH_CHARS]))
}

pub fn printable_socket_name(root: &str) -> Result<String, Error> {
    Ok(format!("@{}", socket_name(root)?))
}

fn os_error() -> Error {
    Error::Os(OsError::from_io(&std::io::Error::last_os_error(), None))
}

/// socket.connect with a timeout set: a non-blocking connect, so a full listen queue fails at once (EAGAIN)
/// as it does for Python; ECONNREFUSED / ENOENT: no daemon.
fn connect(root: &str) -> Result<UnixStream, Error> {
    let name = socket_name(root)?;
    // SAFETY: plain socket calls on a descriptor this function owns until it is wrapped in a UnixStream.
    unsafe {
        let fd = libc::socket(libc::AF_UNIX, libc::SOCK_STREAM | libc::SOCK_CLOEXEC | libc::SOCK_NONBLOCK, 0);
        if fd < 0 {
            return Err(os_error());
        }
        let stream = UnixStream::from_raw_fd(fd);
        let mut address: libc::sockaddr_un = std::mem::zeroed();
        address.sun_family = libc::AF_UNIX as libc::sa_family_t;
        for (slot, byte) in address.sun_path[1..].iter_mut().zip(name.as_bytes()) {
            *slot = *byte as libc::c_char;
        }
        let length = (std::mem::size_of::<libc::sa_family_t>() + 1 + name.len()) as libc::socklen_t;
        let status = libc::connect(fd, (&address as *const libc::sockaddr_un).cast(), length);
        if status != 0 {
            let err = std::io::Error::last_os_error();
            return Err(match err.raw_os_error() {
                Some(libc::ECONNREFUSED) | Some(libc::ENOENT) => Error::DaemonNotRunning(format!(
                    "daemon not running for config root {root} (start it with `votype daemon`)")),
                _ => Error::Os(OsError::from_io(&err, None)),
            });
        }
        stream.set_nonblocking(false).map_err(|err| Error::Os(OsError::from_io(&err, None)))?;
        Ok(stream)
    }
}

/// Send one command to the daemon for this root and return its reply.
pub fn send_command(root: &str, command: &str) -> Result<Value, Error> {
    let mut client = connect(root)?;
    let timeout = Duration::from_secs_f64(CLIENT_TIMEOUT_S);
    let io = |err: std::io::Error| Error::Os(OsError::from_io(&err, None));
    client.set_read_timeout(Some(timeout)).map_err(io)?;
    client.set_write_timeout(Some(timeout)).map_err(io)?;
    let not_responding = || Error::DaemonNotResponding(format!(
        "daemon for config root {root} is not responding (no reply within {} s)", py::format_g(CLIENT_TIMEOUT_S)));
    let is_timeout = |err: &std::io::Error| {
        matches!(err.kind(), std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut)
    };
    let request = format!("{{\"command\": {}}}\n", serde_json::to_string(command).expect("a string serializes"));
    if let Err(err) = client.write_all(request.as_bytes()) {
        return Err(if is_timeout(&err) { not_responding() } else { io(err) });
    }
    let mut data = Vec::new();
    while !data.contains(&b'\n') && data.len() < MAX_REQUEST_BYTES {
        let mut chunk = [0u8; MAX_REQUEST_BYTES];
        match client.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => data.extend_from_slice(&chunk[..n]),
            Err(err) if err.kind() == std::io::ErrorKind::Interrupted => {}
            Err(err) if is_timeout(&err) => return Err(not_responding()),
            Err(err) => return Err(io(err)),
        }
    }
    let line = data.split(|b| *b == b'\n').next().unwrap_or_default();
    if line.is_empty() {
        return Err(Error::Os(OsError::plain("daemon closed the connection without a reply")));
    }
    crate::pyjson::loads(line).ok_or_else(|| Error::value("Expecting value: line 1 column 1 (char 0)"))
}
