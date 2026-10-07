//! urllib.parse.urlsplit (Python 3.12) and the SplitResult properties votype's URL check reads.

use std::net::{Ipv4Addr, Ipv6Addr};

use unicode_normalization::UnicodeNormalization;

pub struct SplitResult {
    pub scheme: String,
    pub netloc: String,
    #[allow(dead_code)] // part of the split, not read by the URL check
    pub path: String,
    pub query: String,
    pub fragment: String,
}

const SCHEME_CHARS: &str = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+-.";

/// urlsplit(url); None where Python raises ValueError.
pub fn urlsplit(url: &str) -> Option<SplitResult> {
    let mut url: String = url.trim_start_matches(|c: char| (c as u32) <= 0x20).to_string();
    url.retain(|c| !matches!(c, '\t' | '\r' | '\n'));
    let mut scheme = String::new();
    if let Some(i) = url.find(':') {
        let first = url.chars().next().expect("non-empty before ':'");
        if i > 0 && first.is_ascii_alphabetic() && url[..i].chars().all(|c| SCHEME_CHARS.contains(c)) {
            scheme = url[..i].to_ascii_lowercase();
            url = url[i + 1..].to_string();
        }
    }
    let mut netloc = String::new();
    if url.starts_with("//") {
        let rest = &url[2..];
        let end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
        netloc = rest[..end].to_string();
        url = rest[end..].to_string();
        let (open, close) = (netloc.contains('['), netloc.contains(']'));
        if open != close {
            return None;
        }
        if open && close && !bracketed_netloc_ok(&netloc) {
            return None;
        }
    }
    let mut fragment = String::new();
    if let Some((before, after)) = url.split_once('#') {
        fragment = after.to_string();
        url = before.to_string();
    }
    let mut query = String::new();
    if let Some((before, after)) = url.split_once('?') {
        query = after.to_string();
        url = before.to_string();
    }
    if !netloc_ok(&netloc) {
        return None;
    }
    Some(SplitResult { scheme, netloc, path: url, query, fragment })
}

/// _checknetloc: characters that NFKC-normalize into URL delimiters are not allowed.
fn netloc_ok(netloc: &str) -> bool {
    if netloc.is_empty() || netloc.is_ascii() {
        return true;
    }
    let stripped: String = netloc.chars().filter(|c| !matches!(c, '@' | ':' | '#' | '?')).collect();
    let normalized: String = stripped.nfkc().collect();
    normalized == stripped || !normalized.contains(['/', '?', '#', '@', ':'])
}

/// _check_bracketed_netloc.
fn bracketed_netloc_ok(netloc: &str) -> bool {
    let host_and_port = netloc.rsplit_once('@').map_or(netloc, |(_, after)| after);
    let hostname = match host_and_port.split_once('[') {
        Some((before, bracketed)) => {
            if !before.is_empty() {
                return false;
            }
            let (hostname, port) = bracketed.split_once(']').unwrap_or((bracketed, ""));
            if !port.is_empty() && !port.starts_with(':') {
                return false;
            }
            hostname
        }
        None => host_and_port.split_once(':').map_or(host_and_port, |(host, _)| host),
    };
    bracketed_host_ok(hostname)
}

/// _check_bracketed_host: an IPvFuture address or an IPv6 address (never IPv4).
fn bracketed_host_ok(hostname: &str) -> bool {
    if let Some(rest) = hostname.strip_prefix('v') {
        let Some((hex, tail)) = rest.split_once('.') else { return false };
        return !hex.is_empty() && hex.chars().all(|c| c.is_ascii_hexdigit()) && !tail.is_empty() && !tail.contains('\n');
    }
    if hostname.parse::<Ipv4Addr>().is_ok() {
        return false;
    }
    let (address, scope) = match hostname.split_once('%') {
        Some((address, scope)) => (address, Some(scope)),
        None => (hostname, None),
    };
    if scope.is_some_and(|s| s.is_empty() || s.contains('%')) {
        return false;
    }
    address.parse::<Ipv6Addr>().is_ok()
}

impl SplitResult {
    /// _hostinfo: (hostname as written, port text); an empty port is None.
    fn hostinfo(&self) -> (String, Option<String>) {
        let hostinfo = self.netloc.rsplit_once('@').map_or(self.netloc.as_str(), |(_, after)| after);
        let (hostname, port) = match hostinfo.split_once('[') {
            Some((_, bracketed)) => {
                let (hostname, after) = bracketed.split_once(']').unwrap_or((bracketed, ""));
                (hostname, after.split_once(':').map_or("", |(_, port)| port))
            }
            None => hostinfo.split_once(':').unwrap_or((hostinfo, "")),
        };
        (hostname.to_string(), if port.is_empty() { None } else { Some(port.to_string()) })
    }

    /// .hostname, "" for None (only its emptiness matters to votype).
    pub fn hostname(&self) -> String {
        self.hostinfo().0
    }

    /// .port: Err where Python raises ValueError (not ASCII digits, or out of 0-65535).
    pub fn port(&self) -> Result<Option<u32>, ()> {
        match self.hostinfo().1 {
            None => Ok(None),
            Some(port) if !port.is_empty() && port.bytes().all(|b| b.is_ascii_digit()) => {
                let digits = port.trim_start_matches('0');
                if digits.len() > 5 {
                    return Err(());
                }
                let value: u32 = if digits.is_empty() { 0 } else { digits.parse().map_err(|_| ())? };
                if value > 65535 { Err(()) } else { Ok(Some(value)) }
            }
            Some(_) => Err(()),
        }
    }
}
