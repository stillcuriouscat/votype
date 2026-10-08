//! User Settings (votype/settings.py): the services (base URL and on/off), the Polishing model, the API key file,
//! the single ASR and the ASR and Polish timeouts, stored only in <root>/settings.db.
//!
//! This module only stores and validates the shape of Settings; every change path goes through
//! checks::save_checked. Schema rule (downgrade safety): only additive changes; unknown rows are ignored.

use std::collections::HashMap;

use rusqlite::types::ValueRef;
use rusqlite::{Connection, OpenFlags};
use serde_json::Value;

use crate::config::ConfigRoot;
use crate::error::{Error, ServiceError};
use crate::py::{self, OsError};
use crate::{asr, http_client, polish, pyjson};

pub const PRIMARY_ASR: &str = "primary-asr";
pub const SECONDARY_ASR: &str = "secondary-asr";
pub const SECONDARY_ASR_STATE: &str = "secondary-asr-state";
pub const POLISHING_ENDPOINT: &str = "polishing-endpoint";
pub const POLISH: &str = "polish";
pub const POLISHING_MODEL: &str = "polishing-model";
pub const API_KEY_FILE: &str = "api-key-file";
pub const PHONEME_SERVICE: &str = "phoneme-service";
pub const PHONEME_SERVICE_STATE: &str = "phoneme-service-state";
pub const SINGLE_ASR: &str = "single-asr";
pub const ASR_TIMEOUT: &str = "asr-timeout-s";
pub const ASR_TIMEOUT_PER_AUDIO: &str = "asr-timeout-s-per-audio-s";
pub const POLISH_TIMEOUT: &str = "polish-timeout-s";
pub const LONG_POLISH_BASE: &str = "long-polish-base-s";
pub const LONG_POLISH_PER_CHAR: &str = "long-polish-s-per-char";
pub const TIMEOUT_KEYS: [&str; 5] = [ASR_TIMEOUT, ASR_TIMEOUT_PER_AUDIO, POLISH_TIMEOUT, LONG_POLISH_BASE, LONG_POLISH_PER_CHAR];
/// Seconds per unit: 0 is allowed.
const RATE_KEYS: [&str; 2] = [ASR_TIMEOUT_PER_AUDIO, LONG_POLISH_PER_CHAR];
pub const ON: &str = "on";
pub const OFF: &str = "off";
pub const ASR_KEYS: [&str; 2] = [PRIMARY_ASR, SECONDARY_ASR];
pub const URL_KEYS: [&str; 4] = [PRIMARY_ASR, SECONDARY_ASR, POLISHING_ENDPOINT, PHONEME_SERVICE];
/// The on/off row of each optional service; the primary ASR service is always on.
const SWITCHES: [(&str, &str); 3] =
    [(SECONDARY_ASR, SECONDARY_ASR_STATE), (POLISHING_ENDPOINT, POLISH), (PHONEME_SERVICE, PHONEME_SERVICE_STATE)];
const SWITCH_KEYS: [&str; 3] = [SECONDARY_ASR_STATE, POLISH, PHONEME_SERVICE_STATE];
pub const KEYS: [&str; 15] = [
    PRIMARY_ASR, SECONDARY_ASR, SECONDARY_ASR_STATE, POLISHING_ENDPOINT, POLISH, POLISHING_MODEL, API_KEY_FILE,
    PHONEME_SERVICE, PHONEME_SERVICE_STATE, SINGLE_ASR, ASR_TIMEOUT, ASR_TIMEOUT_PER_AUDIO, POLISH_TIMEOUT,
    LONG_POLISH_BASE, LONG_POLISH_PER_CHAR,
];
pub const SETUP_HINT: &str = "Votype is not set up: run `votype setup` first.";

const BUSY_TIMEOUT_S: f64 = 10.0;
const MODELS_TIMEOUT_S: f64 = 15.0;
const ASR_MODELS_TIMEOUT_S: f64 = 5.0;
const SCHEMA: &str = "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)";

pub fn service_name(key: &str) -> &'static str {
    match key {
        PRIMARY_ASR => "primary ASR service",
        SECONDARY_ASR => "secondary ASR service",
        POLISHING_ENDPOINT => polish::SERVICE_NAME,
        PHONEME_SERVICE => "Phoneme service",
        _ => unreachable!("not a service: {key}"),
    }
}

/// Exactly what settings.db holds. An empty string is a setting that is not set; a timeout that is None has no
/// row, and its default applies.
#[derive(Debug, Clone, PartialEq)]
pub struct Settings {
    pub primary_asr: String,
    pub secondary_asr: String,
    pub secondary_asr_on: bool,
    pub polishing_endpoint: String,
    pub polish_enabled: bool,
    pub polishing_model: String,
    pub api_key_file: String,
    pub phoneme_service: String,
    pub phoneme_service_on: bool,
    /// The ASR service (a key of ASR_KEYS) used alone when Polish is off.
    pub single_asr: String,
    /// The five timeouts in TIMEOUT_KEYS order.
    pub timeouts: [Option<f64>; 5],
}

/// One stored value, as Python's sqlite3 hands it over.
enum Stored {
    Text(String),
    Switch(bool),
    Seconds(Option<f64>),
}

impl Settings {
    pub fn new(primary_asr: String) -> Settings {
        Settings {
            primary_asr,
            secondary_asr: String::new(),
            secondary_asr_on: false,
            polishing_endpoint: String::new(),
            polish_enabled: false,
            polishing_model: String::new(),
            api_key_file: String::new(),
            phoneme_service: String::new(),
            phoneme_service_on: false,
            single_asr: PRIMARY_ASR.to_string(),
            timeouts: [None; 5],
        }
    }

    fn timeout_index(key: &str) -> Option<usize> {
        TIMEOUT_KEYS.iter().position(|k| *k == key)
    }

    fn set(&mut self, key: &str, value: Stored) {
        match (key, value) {
            (PRIMARY_ASR, Stored::Text(v)) => self.primary_asr = v,
            (SECONDARY_ASR, Stored::Text(v)) => self.secondary_asr = v,
            (POLISHING_ENDPOINT, Stored::Text(v)) => self.polishing_endpoint = v,
            (POLISHING_MODEL, Stored::Text(v)) => self.polishing_model = v,
            (API_KEY_FILE, Stored::Text(v)) => self.api_key_file = v,
            (PHONEME_SERVICE, Stored::Text(v)) => self.phoneme_service = v,
            (SINGLE_ASR, Stored::Text(v)) => self.single_asr = v,
            (SECONDARY_ASR_STATE, Stored::Switch(on)) => self.secondary_asr_on = on,
            (POLISH, Stored::Switch(on)) => self.polish_enabled = on,
            (PHONEME_SERVICE_STATE, Stored::Switch(on)) => self.phoneme_service_on = on,
            (key, Stored::Seconds(seconds)) => {
                self.timeouts[Self::timeout_index(key).expect("a timeout key")] = seconds;
            }
            (key, _) => unreachable!("wrong value kind for {key}"),
        }
    }

    /// The stored text of one row ("on"/"off" for the switches, "" for a timeout with no row).
    pub fn get(&self, key: &str) -> String {
        let switch = |on: bool| if on { ON } else { OFF }.to_string();
        match key {
            PRIMARY_ASR => self.primary_asr.clone(),
            SECONDARY_ASR => self.secondary_asr.clone(),
            SECONDARY_ASR_STATE => switch(self.secondary_asr_on),
            POLISHING_ENDPOINT => self.polishing_endpoint.clone(),
            POLISH => switch(self.polish_enabled),
            POLISHING_MODEL => self.polishing_model.clone(),
            API_KEY_FILE => self.api_key_file.clone(),
            PHONEME_SERVICE => self.phoneme_service.clone(),
            PHONEME_SERVICE_STATE => switch(self.phoneme_service_on),
            SINGLE_ASR => self.single_asr.clone(),
            _ => self.timeouts[Self::timeout_index(key).expect("a setting key")].map(seconds_text).unwrap_or_default(),
        }
    }

    /// Whether a service (a key of URL_KEYS) is on.
    pub fn is_on(&self, service: &str) -> bool {
        service == PRIMARY_ASR || SWITCHES.iter().any(|(s, switch)| *s == service && self.get(switch) == ON)
    }

    /// Every setting's text; a timeout with no row is left out (its default applies).
    pub fn as_rows(&self) -> Vec<(&'static str, String)> {
        KEYS.iter()
            .filter(|key| !TIMEOUT_KEYS.contains(key) || !self.get(key).is_empty())
            .map(|key| (*key, self.get(key)))
            .collect()
    }
}

fn choices(key: &str) -> Option<&'static [&'static str]> {
    if SWITCH_KEYS.contains(&key) {
        Some(&[ON, OFF])
    } else if key == SINGLE_ASR {
        Some(&ASR_KEYS)
    } else {
        None
    }
}

/// Ok if the URL is an http(s) base URL (urllib.parse.urlsplit's view of it), else the InvalidSettingError text.
pub fn validate_url(url: &str) -> Result<(), String> {
    let invalid = || format!("invalid URL {}: expected http(s)://host[:port][/path]", py::repr(url));
    let parts = crate::urlsplit::urlsplit(url).ok_or_else(invalid)?;
    let port_ok = match parts.port() {
        Err(()) => false,
        Ok(port) => port.is_none_or(|p| p > 0),
    };
    if !port_ok
        || !(parts.scheme == "http" || parts.scheme == "https")
        || parts.hostname().is_empty()
        || !parts.query.is_empty()
        || !parts.fragment.is_empty()
        || url.chars().any(py::is_space)
    {
        return Err(invalid());
    }
    Ok(())
}

/// `value` if it is allowed for the fixed-choice setting `key`, else the InvalidSettingError text.
fn validate_choice(key: &str, value: &str) -> Result<String, Error> {
    let allowed = choices(key).expect("a fixed-choice setting");
    if !allowed.contains(&value) {
        return Err(Error::value(format!("invalid {key} {} (expected one of {})", py::repr(value), allowed.join(", "))));
    }
    Ok(value.to_string())
}

/// A timeout as stored and shown: 30.0 -> "30", 0.03 -> "0.03".
pub fn seconds_text(seconds: f64) -> String {
    let text = py::float_repr(seconds);
    text.strip_suffix(".0").map(String::from).unwrap_or(text)
}

/// The timeout `text` means for `key`: None when empty (the default), else a finite number of seconds greater
/// than 0 (0 or more for RATE_KEYS).
fn validate_seconds(key: &str, text: &str) -> Result<Option<f64>, Error> {
    if py::strip(text).is_empty() {
        return Ok(None);
    }
    let seconds = py::parse_float(text).unwrap_or(f64::NAN);
    let rate = RATE_KEYS.contains(&key);
    if !seconds.is_finite() || seconds < 0.0 || (seconds == 0.0 && !rate) {
        let expected = if rate { "a number of seconds, 0 or more" } else { "a number of seconds greater than 0" };
        return Err(Error::value(format!("invalid {key} {} (expected {expected})", py::repr(text))));
    }
    Ok(Some(seconds))
}

/// The timeout each timeout setting falls back to when it has no row.
pub fn default_seconds(key: &str) -> f64 {
    match key {
        ASR_TIMEOUT => asr::ASR_TIMEOUT_S,
        ASR_TIMEOUT_PER_AUDIO => asr::ASR_TIMEOUT_S_PER_AUDIO_S,
        POLISH_TIMEOUT => polish::POLISH_TIMEOUT_S,
        LONG_POLISH_BASE => polish::LONG_POLISH_BASE_S,
        LONG_POLISH_PER_CHAR => polish::LONG_POLISH_S_PER_CHAR,
        _ => unreachable!("not a timeout: {key}"),
    }
}

/// The API key file as stored: `~` expanded, absolute.
pub fn key_file_path(text: &str) -> Result<String, Error> {
    let text = py::strip(text);
    if text.is_empty() {
        return Err(Error::value("API key file path must not be empty"));
    }
    let expanded = py::expanduser(text).map_err(|err| Error::unexpected("RuntimeError", err.to_string()))?;
    if expanded.starts_with('/') {
        return Ok(expanded);
    }
    let cwd = std::env::current_dir()
        .map_err(|err| Error::Os(OsError::from_io(&err, None)))?
        .to_string_lossy()
        .into_owned();
    Ok(crate::config::join(&cwd, &expanded))
}

/// `current` with one row changed from its text form (as typed on the command line).
pub fn with_value(current: Option<Settings>, key: &str, value: &str) -> Result<Settings, Error> {
    if !KEYS.contains(&key) {
        let listed = KEYS.join(", ");
        return Err(Error::value(format!("unknown setting {} (expected one of {listed})", py::repr(key))));
    }
    if current.is_none() && key != PRIMARY_ASR {
        return Err(Error::value(SETUP_HINT));
    }
    let stored = if URL_KEYS.contains(&key) {
        validate_url(value).map_err(Error::Value)?;
        Stored::Text(value.to_string())
    } else if SWITCH_KEYS.contains(&key) {
        Stored::Switch(validate_choice(key, value)? == ON)
    } else if choices(key).is_some() {
        Stored::Text(validate_choice(key, value)?)
    } else if key == API_KEY_FILE {
        Stored::Text(key_file_path(value)?)
    } else if TIMEOUT_KEYS.contains(&key) {
        Stored::Seconds(validate_seconds(key, value)?)
    } else {
        Stored::Text(value.to_string())
    };
    let Some(mut settings) = current else {
        let Stored::Text(primary) = stored else { unreachable!("the primary ASR URL is text") };
        return Ok(Settings::new(primary));
    };
    settings.set(key, stored);
    Ok(settings)
}

/// Settings from their text rows (the settings page's form); missing rows are not set / off. A rejected row is
/// Error::Value (InvalidSettingError), an empty primary ASR URL Error::NotSaved.
pub fn from_rows(rows: &HashMap<String, String>) -> Result<Settings, Error> {
    if let Some(unknown) = rows.keys().filter(|key| !KEYS.contains(&key.as_str())).min() {
        return Err(Error::value(format!("unknown setting {}", py::repr(unknown))));
    }
    let row = |key: &str| rows.get(key).map_or("", |value| py::strip(value));
    let primary = row(PRIMARY_ASR);
    if primary.is_empty() {
        return Err(Error::NotSaved(vec!["the primary ASR service needs a URL".to_string()]));
    }
    let mut current = Settings::new(primary.to_string());
    for key in KEYS {
        let value = row(key);
        if value.is_empty() || key == PRIMARY_ASR {
            continue; // an empty row keeps the default: not set, off, primary-asr
        }
        if URL_KEYS.contains(&key) {
            current.set(key, Stored::Text(value.to_string())); // syntax is checked by problems()
        } else {
            current = with_value(Some(current), key, value)?;
        }
    }
    Ok(current)
}

/// The Polishing model as `votype status` shows it.
pub fn polishing_model_text(current: Option<&Settings>) -> String {
    match current {
        None => "not set up".to_string(),
        Some(settings) if settings.polishing_model.is_empty() => "not set".to_string(),
        Some(settings) => settings.polishing_model.clone(),
    }
}

/// What makes these Settings unusable, before any service is contacted (empty when none).
pub fn problems(current: &Settings) -> Vec<String> {
    let mut found = Vec::new();
    for key in URL_KEYS {
        let url = current.get(key);
        if current.is_on(key) && url.is_empty() {
            found.push(format!("{} is on but has no URL", service_name(key)));
        } else if !url.is_empty() {
            if let Err(message) = validate_url(&url) {
                found.push(format!("{}: {message}", service_name(key)));
            }
        }
    }
    if current.polish_enabled {
        if py::strip(&current.polishing_model).is_empty() {
            found.push("Polishing endpoint is on but no Polishing model is chosen".to_string());
        }
        if py::strip(&current.api_key_file).is_empty() {
            found.push("Polishing endpoint is on but no API key file is set".to_string());
        }
    }
    if !ASR_KEYS.contains(&current.single_asr.as_str()) {
        found.push(format!("invalid single-asr {}", py::repr(&current.single_asr)));
    } else if !current.polish_enabled && !current.is_on(&current.single_asr) {
        found.push(format!(
            "Polish is off and the single ASR ({}) is off; choose an ASR service that is on", current.single_asr));
    }
    found
}

// --- the database -------------------------------------------------------------------------------------------

/// Python's sqlite3 exception class for an SQLite error: OperationalError passes through unchanged, every other
/// DatabaseError means the file is damaged (SettingsDamaged names it and the repair).
fn db_error(root: &ConfigRoot, err: rusqlite::Error) -> Error {
    let (message, operational) = match &err {
        rusqlite::Error::SqliteFailure(failure, message) => {
            // _pysqlite_seterror: these primary result codes raise OperationalError
            // (ERROR, PERM, ABORT, BUSY, LOCKED, READONLY, INTERRUPT, IOERR, FULL, CANTOPEN, PROTOCOL, EMPTY, SCHEMA)
            let primary = failure.extended_code & 0xff;
            let operational = matches!(primary, 1 | 3 | 4 | 5 | 6 | 8 | 9 | 10 | 13 | 14 | 15 | 16 | 17);
            (message.clone().unwrap_or_else(|| failure.to_string()), operational)
        }
        other => (other.to_string(), true),
    };
    if operational {
        Error::Sqlite(message)
    } else {
        Error::Damaged(format!(
            "the settings database {} is damaged ({message}); run `votype setup` to repair it", root.settings_db()))
    }
}

fn connect(root: &ConfigRoot) -> Result<Connection, Error> {
    let flags = OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_CREATE;
    let path = root.settings_db();
    let db = Connection::open_with_flags(&path, flags).map_err(|err| match err {
        // rusqlite adds the path to sqlite3_errmsg; Python's sqlite3 reports the message alone
        rusqlite::Error::SqliteFailure(failure, Some(message)) => {
            let message = message.strip_suffix(&format!(": {path}")).map(String::from).unwrap_or(message);
            db_error(root, rusqlite::Error::SqliteFailure(failure, Some(message)))
        }
        other => db_error(root, other),
    })?;
    let busy_ms = (BUSY_TIMEOUT_S * 1000.0) as i64;
    db.busy_timeout(std::time::Duration::from_millis(busy_ms as u64)).map_err(|err| db_error(root, err))?;
    db.execute_batch(&format!("PRAGMA busy_timeout = {busy_ms}")).map_err(|err| db_error(root, err))?;
    Ok(db)
}

/// A row's value as Python's sqlite3 returns it, in its text form.
fn row_text(value: ValueRef<'_>) -> String {
    match value {
        ValueRef::Null => String::new(),
        ValueRef::Integer(number) => number.to_string(),
        ValueRef::Real(number) => py::float_repr(number),
        ValueRef::Text(bytes) | ValueRef::Blob(bytes) => String::from_utf8_lossy(bytes).into_owned(),
    }
}

/// The stored Settings, or None when nothing is configured (no primary ASR URL). Never creates files.
///
/// A service switch with no row yet is on when the service has a stored URL (older versions stored only URLs
/// and used them all). A row this version does not know is ignored.
pub fn load(root: &ConfigRoot) -> Result<Option<Settings>, Error> {
    // Path.exists(): a missing file is False, any other failure (permission denied) is raised
    if let Err(err) = std::fs::metadata(root.settings_db()) {
        let ignored = [libc::ENOENT, libc::ENOTDIR, libc::EBADF, libc::ELOOP];
        if err.raw_os_error().is_none_or(|errno| ignored.contains(&errno)) {
            return Ok(None);
        }
        return Err(Error::Os(OsError::from_io(&err, Some(&root.settings_db()))));
    }
    let db = connect(root)?;
    db.execute_batch(SCHEMA).map_err(|err| db_error(root, err))?;
    let mut rows: HashMap<String, String> = HashMap::new();
    {
        let mut statement = db.prepare("SELECT key, value FROM settings").map_err(|err| db_error(root, err))?;
        let mut cursor = statement.query([]).map_err(|err| db_error(root, err))?;
        while let Some(row) = cursor.next().map_err(|err| db_error(root, err))? {
            let key = row_text(row.get_ref(0).map_err(|err| db_error(root, err))?);
            let value = row_text(row.get_ref(1).map_err(|err| db_error(root, err))?);
            rows.insert(key, value);
        }
    }
    let Some(primary) = rows.get(PRIMARY_ASR).filter(|v| !v.is_empty()).cloned() else {
        return Ok(None);
    };
    let mut settings = Settings::new(primary);
    for (service, switch) in SWITCHES {
        let on = match rows.get(switch).map(String::as_str) {
            Some(ON) => true,
            Some(OFF) => false,
            _ => rows.get(service).is_some_and(|url| !url.is_empty()),
        };
        settings.set(switch, Stored::Switch(on));
    }
    for key in [SECONDARY_ASR, POLISHING_ENDPOINT, POLISHING_MODEL, API_KEY_FILE, PHONEME_SERVICE] {
        if let Some(value) = rows.get(key) {
            settings.set(key, Stored::Text(value.clone()));
        }
    }
    if let Some(single) = rows.get(SINGLE_ASR).filter(|v| ASR_KEYS.contains(&v.as_str())) {
        settings.set(SINGLE_ASR, Stored::Text(single.clone()));
    }
    for key in TIMEOUT_KEYS {
        // a row no version could have written: its default applies
        if let Ok(seconds) = validate_seconds(key, rows.get(key).map_or("", String::as_str)) {
            settings.set(key, Stored::Seconds(seconds));
        }
    }
    Ok(Some(settings))
}

/// datetime.now() in local time.
fn local_now() -> libc::tm {
    // SAFETY: time(NULL) and localtime_r with valid pointers.
    unsafe {
        let now = libc::time(std::ptr::null_mut());
        let mut tm: libc::tm = std::mem::zeroed();
        libc::localtime_r(&now, &mut tm);
        tm
    }
}

/// datetime.now().isoformat(timespec="seconds"), local time.
fn now_iso() -> String {
    let tm = local_now();
    format!("{:04}-{:02}-{:02}T{:02}:{:02}:{:02}", tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday, tm.tm_hour,
            tm.tm_min, tm.tm_sec)
}

/// Rename a damaged settings database out of the way (never deleted); returns its new path.
pub fn set_aside_damaged(root: &ConfigRoot) -> Result<String, Error> {
    let tm = local_now();
    let from = root.settings_db();
    let aside = format!("{from}.damaged-{:04}{:02}{:02}-{:02}{:02}{:02}", tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday,
                        tm.tm_hour, tm.tm_min, tm.tm_sec);
    std::fs::rename(&from, &aside).map_err(|err| {
        // os.rename's OSError names both paths
        let message = OsError::from_io(&err, None).to_string();
        Error::Os(OsError::plain(format!("{message}: {} -> {}", py::repr(&from), py::repr(&aside))))
    })?;
    Ok(aside)
}

/// Store all of `new` in one transaction, unchecked. Change paths use checks::save_checked instead.
///
/// A text setting that is empty, or a timeout that is None, is not set: its row is removed. Rows of other
/// versions stay.
pub fn save(root: &ConfigRoot, new: &Settings) -> Result<(), Error> {
    py::mkdir_parents(&root.path)?;
    let now = now_iso();
    let rows: HashMap<&str, String> = new.as_rows().into_iter().collect();
    let db = connect(root)?;
    db.execute_batch(SCHEMA).map_err(|err| db_error(root, err))?;
    db.execute_batch("BEGIN IMMEDIATE").map_err(|err| db_error(root, err))?;
    let written = (|| -> Result<(), rusqlite::Error> {
        for key in KEYS {
            let value = rows.get(key).cloned().unwrap_or_default();
            if value.is_empty() {
                db.execute("DELETE FROM settings WHERE key = ?", [key])?;
            } else {
                db.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) \
                     ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    [key, value.as_str(), now.as_str()],
                )?;
            }
        }
        db.execute_batch("COMMIT")
    })();
    if let Err(err) = written {
        let _ = db.execute_batch("ROLLBACK");
        return Err(db_error(root, err));
    }
    Ok(())
}

// --- what the services offer --------------------------------------------------------------------------------

/// Model names the Polishing endpoint offers (GET /models).
pub fn list_polishing_models(endpoint: &str, api_key: &str) -> Result<Vec<String>, Error> {
    let url = format!("{}/models", endpoint.trim_end_matches('/'));
    let headers = [("Authorization", format!("Bearer {api_key}"))];
    let reply = http_client::get(polish::SERVICE_NAME, &url, &headers, MODELS_TIMEOUT_S)?;
    let data = reply.get("data").filter(|_| reply.is_object());
    let ids: Option<Vec<String>> = data.and_then(Value::as_array).and_then(|items| {
        items.iter().map(|m| m.as_object().and_then(|m| m.get("id")).and_then(Value::as_str).map(String::from)).collect()
    });
    ids.ok_or_else(|| {
        let text: String = pyjson::py_str(&reply).chars().take(200).collect();
        Error::Service(ServiceError {
            service: polish::SERVICE_NAME.to_string(),
            reason: format!("unexpected /models response: {text}"),
            status: None,
        })
    })
}

/// One ASR service that is on, as offered for Polish off: `label` is the model id(s) it reports on GET /models,
/// or its base URL when it reports none or cannot be reached (then `error` says why).
pub struct AsrChoice {
    pub key: &'static str,
    pub url: String,
    pub label: String,
    pub error: Option<String>,
}

fn asr_choice(key: &'static str, url: String) -> Result<AsrChoice, Error> {
    let models_url = format!("{}/models", url.trim_end_matches('/'));
    match http_client::get(service_name(key), &models_url, &[], ASR_MODELS_TIMEOUT_S) {
        Err(Error::Service(err)) => {
            let error = if err.status == Some(404) { None } else { Some(format!("{}: {}", err.service, err.reason)) };
            Ok(AsrChoice { key, label: url.clone(), url, error })
        }
        Err(other) => Err(other),
        Ok(reply) => {
            let ids: Vec<&str> = reply
                .as_object()
                .and_then(|o| o.get("data"))
                .and_then(Value::as_array)
                .map(|items| items.iter().filter_map(|m| m.as_object()?.get("id")?.as_str()).collect())
                .unwrap_or_default();
            let label = if ids.is_empty() { url.clone() } else { ids.join(", ") };
            Ok(AsrChoice { key, url, label, error: None })
        }
    }
}

/// The ASR services that are on and have a valid URL, labelled by what they report.
pub fn list_asr_choices(current: &Settings) -> Result<Vec<AsrChoice>, Error> {
    ASR_KEYS
        .iter()
        .filter(|key| current.is_on(key) && validate_url(&current.get(key)).is_ok())
        .map(|key| asr_choice(key, current.get(key)))
        .collect()
}
