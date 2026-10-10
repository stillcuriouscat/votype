//! `votype setup` (votype/setup.py): the interactive first-run dialogue that fills the Settings.
//!
//! Every answer is pre-filled (Enter accepts it): the stored value when Settings exist, otherwise a suggestion.
//! The suggestions are prompts only, never fallbacks: nothing here is used unless the user accepts it. Each
//! service is checked right after it is entered:
//!   - the primary ASR service must pass; on failure the user retries or aborts (Setup fails);
//!   - any other service: an empty answer leaves it off; on failure the user turns it off or enters the URL again.
//!
//! Nothing is saved until the end, and then everything is saved at once.
//!
//! The timeouts are not asked (R9): a first Setup stores none, so their defaults apply, and a later Setup keeps
//! the stored ones.

use std::io::Write;
use std::sync::OnceLock;

use serde_json::{Map, Value};

use crate::checks;
use crate::config::ConfigRoot;
use crate::error::Error;
use crate::readline::{self, Input};
use crate::{py, pyjson_loads, resources};
use crate::settings::{self, Settings};

// The suggestions live in a resource file (setting key -> value), which the real-service scripts
// (tests/real/services.py) read too, so their defaults are always what Setup suggests.
const SUGGESTIONS_FILE: &str = "setup-suggestions.json";
const INTRO: &str = "Press Enter to accept the pre-filled value, or edit it. Clear the line to leave an optional\n\
                     service off. Every service is checked right away; nothing is saved until the end.\n";
const FAILED: &str = "Setup failed: nothing was saved.";
const ABORTED: &str = "Setup aborted: nothing was saved.";
// What Ctrl-C prints when it comes outside the line editor (during a check): print(f"\n{ABORTED}").
const ABORTED_ON_INTERRUPT: &[u8] = b"\nSetup aborted: nothing was saved.\n";
// Python's default limit for converting a decimal string to int (sys.get_int_max_str_digits()).
const INT_MAX_STR_DIGITS: usize = 4300;
// The characters str.isdigit() accepts that are not decimal digits (superscripts, circled digits, ...), as
// inclusive code point ranges: int() rejects them. From Python 3.12.3's unicodedata (Unicode 15.0.0).
const DIGITS_NOT_DECIMAL: [(u32, u32); 20] = [
    (0xB2, 0xB3), (0xB9, 0xB9), (0x1369, 0x1371), (0x19DA, 0x19DA), (0x2070, 0x2070), (0x2074, 0x2079),
    (0x2080, 0x2089), (0x2460, 0x2468), (0x2474, 0x247C), (0x2488, 0x2490), (0x24EA, 0x24EA), (0x24F5, 0x24FD),
    (0x24FF, 0x24FF), (0x2776, 0x277E), (0x2780, 0x2788), (0x278A, 0x2792), (0x10A40, 0x10A43),
    (0x10E60, 0x10E68), (0x11052, 0x1105A), (0x1F100, 0x1F10A),
];

/// Why the dialogue stopped before every answer was in.
enum Stop {
    /// SetupFailed: the user aborted after the primary ASR service failed its check.
    Failed,
    /// EOFError or KeyboardInterrupt.
    Aborted,
    /// Any other exception: it leaves Setup (the command line reports it).
    Error(Error),
}

impl From<Error> for Stop {
    fn from(err: Error) -> Stop {
        Stop::Error(err)
    }
}

static SUGGESTED: OnceLock<Map<String, Value>> = OnceLock::new();

/// Read the suggestions as importing votype.setup does, which every votype command does (votype/cli.py imports
/// it): json.loads of the file, then SUGGESTED_URLS and SUGGESTED_API_KEY_FILE index it with each URL key and the
/// API key file key. The error is the exception Python does not catch there.
pub fn load_suggestions() -> Result<(), Error> {
    let text = resources::read_text(SUGGESTIONS_FILE).map_err(|err| match err {
        Error::Value(message) => Error::unexpected("UnicodeDecodeError", message),
        other => other,
    })?;
    let parsed = pyjson_loads::loads(text.as_bytes())
        .map_err(|message| Error::unexpected("json.decoder.JSONDecodeError", message))?;
    for key in settings::URL_KEYS.iter().chain([&settings::API_KEY_FILE]) {
        subscript(&parsed, key)?;
    }
    if let Value::Object(map) = parsed {
        let _ = SUGGESTED.set(map);
    }
    Ok(())
}

/// value[key] in Python: a KeyError or TypeError (Python 3.12's texts) unless value is a dict holding key.
fn subscript(value: &Value, key: &str) -> Result<(), Error> {
    let type_error = |message: &str| Err(Error::unexpected("TypeError", message));
    match value {
        Value::Object(map) if map.contains_key(key) => Ok(()),
        Value::Object(_) => Err(Error::unexpected("KeyError", py::repr(key))),
        Value::Array(_) => type_error("list indices must be integers or slices, not str"),
        Value::String(_) => type_error("string indices must be integers, not 'str'"),
        Value::Bool(_) => type_error("'bool' object is not subscriptable"),
        Value::Number(number) if number.to_string().contains(['.', 'e', 'E']) => {
            type_error("'float' object is not subscriptable")
        }
        Value::Number(_) => type_error("'int' object is not subscriptable"),
        // null, and NaN or +-Infinity (read as null; floats in Python)
        Value::Null => type_error("'NoneType' object is not subscriptable"),
    }
}

fn suggested(key: &str) -> String {
    let suggestions = SUGGESTED.get().expect("cli::main loads the suggestions first");
    suggestions[key].as_str().expect("a suggestion is a string").to_string()
}

fn label(service: &str) -> &'static str {
    match service {
        settings::PRIMARY_ASR => "Primary ASR service",
        settings::SECONDARY_ASR => "Secondary ASR service",
        settings::POLISHING_ENDPOINT => "Polishing endpoint",
        settings::PHONEME_SERVICE => "Phoneme service",
        _ => unreachable!("not a service: {service}"),
    }
}

fn say(text: &str) {
    let mut out = std::io::stdout();
    let _ = writeln!(out, "{text}");
    let _ = out.flush();
}

/// An optional service's answer: its URL (kept even when off) and whether it is on.
struct ServiceAnswer {
    url: String,
    on: bool,
}

struct Polishing {
    endpoint: String,
    on: bool,
    api_key_file: String,
    model: String,
}

/// One line of input with `prefill` already typed in, so Enter accepts it; stripped.
fn ask(prompt: &str, prefill: &str) -> Result<String, Stop> {
    match readline::input(prompt, prefill)? {
        Input::Line(line) => Ok(py::strip(&line).to_string()),
        Input::Eof | Input::Interrupted => Err(Stop::Aborted),
    }
}

/// Ask until the answer is one of `choices` (answer -> meaning).
fn ask_choice<T: Copy>(prompt: &str, choices: &[(&str, T)]) -> Result<T, Stop> {
    loop {
        let answer = ask(prompt, "")?.to_lowercase();
        if let Some((_, meaning)) = choices.iter().find(|(key, _)| *key == answer) {
            return Ok(*meaning);
        }
        let keys: Vec<&str> = choices.iter().map(|(key, _)| *key).collect();
        say(&format!("Please answer {}.", keys.join(" or ")));
    }
}

/// A syntactically valid URL, or "" for an optional service left off.
fn ask_url(service: &str, prefill: &str, optional: bool) -> Result<String, Stop> {
    let suffix = if optional { " (empty = off)" } else { "" };
    let mut prefill = prefill.to_string();
    loop {
        let url = ask(&format!("{} URL{suffix}: ", label(service)), &prefill)?;
        if url.is_empty() && optional {
            return Ok(String::new());
        }
        match settings::validate_url(&url) {
            Ok(()) => return Ok(url),
            Err(message) if !url.is_empty() => say(&format!("  {message}")),
            Err(_) => say(&format!("  The {} is required.", settings::service_name(service))),
        }
        prefill = url;
    }
}

/// Run one check and print its result; returns the failure reason or None.
fn report_check(service: &str, check: impl FnOnce() -> Result<(), Error>) -> Result<Option<String>, Stop> {
    say(&format!("  Checking the {}...", settings::service_name(service)));
    let reason = match check() {
        Ok(()) => {
            say("  OK");
            return Ok(None);
        }
        Err(err) if err.is_check_error() => checks::failure_reason(&err),
        Err(err) => return Err(Stop::Error(err)),
    };
    say(&format!("  {} failed its check: {reason}", settings::service_name(service)));
    Ok(Some(reason))
}

fn ask_primary(prefill: &str) -> Result<String, Stop> {
    let mut prefill = prefill.to_string();
    loop {
        let url = ask_url(settings::PRIMARY_ASR, &prefill, false)?;
        if report_check(settings::PRIMARY_ASR, || checks::check_transcription(settings::PRIMARY_ASR, &url))?.is_none() {
            return Ok(url);
        }
        if !ask_choice("Retry or abort? [r/a]: ", &[("r", true), ("a", false)])? {
            return Err(Stop::Failed);
        }
        prefill = url;
    }
}

fn turn_off(service: &str) -> Result<bool, Stop> {
    ask_choice(&format!("Turn the {} off? [y/n]: ", settings::service_name(service)), &[("y", true), ("n", false)])
}

/// The secondary ASR service or the Phoneme service.
fn ask_transcription_service(service: &str, prefill: &str, stored_url: &str) -> Result<ServiceAnswer, Stop> {
    let mut prefill = prefill.to_string();
    loop {
        let url = ask_url(service, &prefill, true)?;
        if url.is_empty() {
            return Ok(ServiceAnswer { url: stored_url.to_string(), on: false });
        }
        if report_check(service, || checks::check_transcription(service, &url))?.is_none() {
            return Ok(ServiceAnswer { url, on: true });
        }
        if turn_off(service)? {
            return Ok(ServiceAnswer { url, on: false });
        }
        prefill = url;
    }
}

fn is_digit(ch: char) -> bool {
    let cp = ch as u32;
    py::decimal_value(ch).is_some() || DIGITS_NOT_DECIMAL.iter().any(|&(lo, hi)| lo <= cp && cp <= hi)
}

/// The model `answer` picks by number (`answer.isdigit() and 1 <= int(answer) <= len(offered)`); int()'s
/// ValueError when the digits are not all decimal or too many.
fn numbered_choice(answer: &str, count: usize) -> Result<Option<usize>, Error> {
    if answer.is_empty() || !answer.chars().all(is_digit) {
        return Ok(None);
    }
    let digits: Option<Vec<u32>> = answer.chars().map(py::decimal_value).collect();
    let Some(digits) = digits else {
        let shown: String = py::repr(answer).chars().take(200).collect();
        return Err(Error::value(format!("invalid literal for int() with base 10: {shown}")));
    };
    if digits.len() > INT_MAX_STR_DIGITS {
        return Err(Error::value(format!(
            "Exceeds the limit ({INT_MAX_STR_DIGITS} digits) for integer string conversion: value has {} digits; \
             use sys.set_int_max_str_digits() to increase the limit", digits.len())));
    }
    let mut number: usize = 0;
    for digit in digits {
        number = match number.checked_mul(10).and_then(|n| n.checked_add(digit as usize)) {
            Some(n) => n,
            None => return Ok(None), // larger than any list of models
        };
    }
    Ok((1..=count).contains(&number).then(|| number - 1))
}

fn ask_model(offered: &[String], prefill: &str) -> Result<String, Stop> {
    for (number, name) in offered.iter().enumerate() {
        say(&format!("  {:>2}. {name}", number + 1));
    }
    let prefill = if offered.iter().any(|m| m == prefill) { prefill } else { "" };
    loop {
        let answer = ask("Polishing model (number or name): ", prefill)?;
        if let Some(index) = numbered_choice(&answer, offered.len())? {
            return Ok(offered[index].clone());
        }
        if offered.contains(&answer) {
            return Ok(answer);
        }
        say(&format!("  {} is not one of the models above.", py::repr(&answer)));
    }
}

fn ask_polishing(prefill_url: &str, stored: Option<&Settings>) -> Result<Polishing, Stop> {
    let mut key_file = match stored {
        Some(stored) if !stored.api_key_file.is_empty() => stored.api_key_file.clone(),
        _ => suggested(settings::API_KEY_FILE),
    };
    let model = stored.map(|s| s.polishing_model.clone()).unwrap_or_default();
    let stored_url = stored.map(|s| s.polishing_endpoint.clone()).unwrap_or_default();
    let mut prefill_url = prefill_url.to_string();
    loop {
        let url = ask_url(settings::POLISHING_ENDPOINT, &prefill_url, true)?;
        if url.is_empty() {
            let api_key_file = stored.map(|s| s.api_key_file.clone()).unwrap_or_default();
            return Ok(Polishing { endpoint: stored_url, on: false, api_key_file, model });
        }
        key_file = ask("API key file: ", &key_file)?;
        let mut offered: Vec<String> = Vec::new();
        let check = || -> Result<(), Error> {
            offered.extend(checks::polishing_models(&url, &settings::key_file_path(&key_file)?)?);
            if offered.is_empty() {
                return Err(Error::value("the endpoint offers no models"));
            }
            Ok(())
        };
        if report_check(settings::POLISHING_ENDPOINT, check)?.is_none() {
            let chosen = ask_model(&offered, &model)?;
            return Ok(Polishing { endpoint: url, on: true, api_key_file: settings::key_file_path(&key_file)?, model: chosen });
        }
        if turn_off(settings::POLISHING_ENDPOINT)? {
            let api_key_file = if key_file.is_empty() { String::new() } else { settings::key_file_path(&key_file)? };
            return Ok(Polishing { endpoint: url, on: false, api_key_file, model });
        }
        prefill_url = url;
    }
}

fn ask_single_asr(stored: Option<&Settings>) -> Result<String, Stop> {
    let prefill = if stored.is_some_and(|s| s.single_asr == settings::SECONDARY_ASR) { "2" } else { "1" };
    say("Polish is off: each Recording goes to one ASR service only.");
    say("   1. primary-asr\n   2. secondary-asr");
    loop {
        let answer = ask("Single ASR (1 or 2): ", prefill)?;
        if answer == "1" || answer == settings::PRIMARY_ASR {
            return Ok(settings::PRIMARY_ASR.to_string());
        }
        if answer == "2" || answer == settings::SECONDARY_ASR {
            return Ok(settings::SECONDARY_ASR.to_string());
        }
        say("  Please answer 1 or 2.");
    }
}

/// The stored URL of a service that is on, else (no Settings yet) the suggestion.
fn prefill_url(stored: Option<&Settings>, service: &str) -> String {
    match stored {
        None => suggested(service),
        Some(stored) if stored.is_on(service) => stored.get(service),
        Some(_) => String::new(),
    }
}

fn ask_all(stored: Option<&Settings>) -> Result<Settings, Stop> {
    let primary = ask_primary(&prefill_url(stored, settings::PRIMARY_ASR))?;
    let secondary = ask_transcription_service(
        settings::SECONDARY_ASR,
        &prefill_url(stored, settings::SECONDARY_ASR),
        &stored.map(|s| s.secondary_asr.clone()).unwrap_or_default(),
    )?;
    let polishing = ask_polishing(&prefill_url(stored, settings::POLISHING_ENDPOINT), stored)?;
    let phoneme = ask_transcription_service(
        settings::PHONEME_SERVICE,
        &prefill_url(stored, settings::PHONEME_SERVICE),
        &stored.map(|s| s.phoneme_service.clone()).unwrap_or_default(),
    )?;
    let single = if !polishing.on && secondary.on { ask_single_asr(stored)? } else { settings::PRIMARY_ASR.to_string() };
    Ok(Settings {
        primary_asr: primary,
        secondary_asr: secondary.url,
        secondary_asr_on: secondary.on,
        polishing_endpoint: polishing.endpoint,
        polish_enabled: polishing.on,
        polishing_model: polishing.model,
        api_key_file: polishing.api_key_file,
        phoneme_service: phoneme.url,
        phoneme_service_on: phoneme.on,
        single_asr: single,
        // the timeouts are not asked: keep them
        timeouts: stored.map_or([None; 5], |s| s.timeouts),
    })
}

fn summary(new: &Settings) -> String {
    let mut lines = vec!["Settings:".to_string()];
    for service in settings::URL_KEYS {
        let state = if new.is_on(service) { "on" } else { "off" };
        let url = new.get(service);
        lines.push(format!("  {:<22} {state:<3}  {}", label(service), if url.is_empty() { "-" } else { &url }));
    }
    if new.polish_enabled {
        lines.push(format!("  {:<22} {}", "Polishing model", new.polishing_model));
        lines.push(format!("  {:<22} {}", "API key file", new.api_key_file));
    } else {
        lines.push(format!("  {:<22} {}", "Single ASR", new.single_asr));
    }
    lines.join("\n")
}

/// The whole dialogue; returns the exit code. Saves only after every answer is in.
pub fn run(root: &ConfigRoot) -> Result<i32, Error> {
    // SAFETY: isatty on a file descriptor number.
    if unsafe { libc::isatty(libc::STDIN_FILENO) } != 1 {
        eprintln!("votype: `votype setup` asks questions: run it in a terminal.");
        return Ok(1);
    }
    let (stored, damaged) = match settings::load(root) {
        Ok(stored) => (stored, false),
        Err(Error::Damaged(message)) => {
            say(&format!("{message}.\nSetup starts from the suggestions; the damaged file is kept next to the new one."));
            (None, true)
        }
        Err(other) => return Err(other),
    };
    say(&format!("Votype setup (config root {}).\n{INTRO}", root.path));
    readline::catch_interrupt(ABORTED_ON_INTERRUPT);
    let asked = ask_all(stored.as_ref());
    readline::default_interrupt();
    let new = match asked {
        Ok(new) => new,
        Err(Stop::Failed) => {
            say(FAILED);
            return Ok(1);
        }
        Err(Stop::Aborted) => {
            say(&format!("\n{ABORTED}"));
            return Ok(1);
        }
        Err(Stop::Error(err)) => return Err(err),
    };
    let found = settings::problems(&new);
    if !found.is_empty() {
        say(&[FAILED.to_string()].into_iter().chain(found).collect::<Vec<_>>().join("\n"));
        return Ok(1);
    }
    if damaged {
        say(&format!("The damaged settings database is kept as {}.", settings::set_aside_damaged(root)?));
    }
    settings::save(root, &new)?;
    say(&format!("\n{}\nSaved to {}.", summary(&new), root.settings_db()));
    Ok(0)
}
