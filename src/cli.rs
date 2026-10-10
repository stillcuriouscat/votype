//! Command line interface (votype/cli.py): the same sub-commands, options, texts and exit codes.

use std::io::Write;

use serde_json::Value;

use crate::argparse::{Exit, Namespace, Parser, Value as Arg};
use crate::config::{self, ConfigRoot};
use crate::error::{self, Error};
use crate::settings::{self, Settings};
use crate::{checks, daemon, pipeline, pyjson, setup, version};

const API_KEY_FILE_HELP: &str = "file holding the Polishing endpoint API key (this command only; default: stored)";

fn add_api_key_file(parser: &mut Parser) {
    parser.option("--api-key-file", "api_key_file", API_KEY_FILE_HELP);
}

fn transcribe_parser() -> Parser {
    let mut parser = Parser::sub("transcribe");
    parser
        .positional("recording", Some("WAV file"), None)
        .option("--primary-asr", "primary_asr", "primary ASR service base URL (this run only; default: stored)")
        .option("--secondary-asr", "secondary_asr", "secondary ASR service base URL (this run only; default: stored)")
        .option("--polishing-endpoint", "polishing_endpoint",
                "Polishing endpoint base URL (this run only; default: stored)")
        .option("--polishing-model", "polishing_model", "Polishing model (this run only; default: stored)")
        .option("--phoneme-service", "phoneme_service",
                "Phoneme service base URL, on (this run only; default: stored)");
    add_api_key_file(&mut parser);
    parser.set_default("handler", "transcribe");
    parser
}

fn settings_parser() -> Parser {
    let mut parser = Parser::sub("settings");
    parser.subcommands("settings_command");
    let mut show = Parser::sub("show");
    show.set_default("handler", "settings_show");
    parser.subcommand("show", Some("print the stored Settings"), show);
    let mut set = Parser::sub("set");
    set.positional("key", None, Some(settings::KEYS.to_vec())).positional("value", None, None);
    add_api_key_file(&mut set);
    set.set_default("handler", "settings_set");
    parser.subcommand(
        "set",
        Some("change one setting; every service that is on is checked first and nothing is saved unless all pass \
              (URLs: http(s)://host[:port][/path]; *-state and polish: on|off; single-asr: \
              primary-asr|secondary-asr; the timeouts: seconds, \"\" = the default)"),
        set,
    );
    let mut models = Parser::sub("models");
    add_api_key_file(&mut models);
    models.set_default("handler", "settings_models");
    parser.subcommand("models", Some("list the models the stored Polishing endpoint offers"), models);
    let mut asr = Parser::sub("asr");
    asr.set_default("handler", "settings_asr");
    parser.subcommand("asr", Some("list the ASR services that are on (* = the single ASR for Polish off)"), asr);
    let mut page = Parser::sub("page");
    page.set_default("handler", "settings_page");
    parser.subcommand(
        "page",
        Some("print the address of the running daemon's settings page (the tray's Settings... item opens it)"),
        page,
    );
    parser
}

fn simple(handler: &'static str) -> Parser {
    let mut parser = Parser::sub("");
    parser.set_default("handler", handler);
    parser
}

pub fn build_parser() -> Parser {
    let mut parser = Parser::new("votype", Some("Global voice typing for Linux."));
    parser.version_option(format!("votype {}", version::current()));
    parser.option("--root", "root", "config root (default: $VOTYPE_ROOT, else ~/.config/voice-input)");
    parser.subcommands("command");
    parser.subcommand("transcribe", Some("run the pipeline on a WAV Recording and print the final text"),
                      transcribe_parser());
    parser.subcommand("setup", Some("fill the Settings interactively (first run), checking each service"),
                      simple("setup"));
    parser.subcommand("settings", Some("show or change the Settings stored in settings.db"), settings_parser());
    let mut daemon_parser = Parser::sub("daemon");
    daemon_parser.flag("--no-tray", "no_tray", "run without the GTK tray icon");
    add_api_key_file(&mut daemon_parser);
    daemon_parser.set_default("handler", "daemon");
    parser.subcommand("daemon", Some("run the daemon (tray icon, hotkey toggle); one per config root"), daemon_parser);
    parser.subcommand("toggle", Some("start a Recording, or stop it and type the text"), simple("toggle"));
    parser.subcommand("start", Some("start a Recording"), simple("command"));
    parser.subcommand("stop", Some("stop the Recording and type the text"), simple("command"));
    parser.subcommand("kill", Some("stop the daemon (systemd's: stops votype.service first)"), simple("kill"));
    parser.subcommand("status", Some("show the daemon state and the Polishing model"), simple("status"));
    parser
}

/// What a command prints on stdout, written as it goes (a closed stdout is ignored, as nobody reads it).
struct Out(std::io::Stdout);

impl Out {
    fn line(&mut self, text: &str) {
        let _ = writeln!(self.0, "{text}");
    }
}

fn text(args: &Namespace, dest: &str) -> Option<String> {
    match args.get(dest) {
        Some(Arg::Str(value)) => Some(value.clone()),
        _ => None,
    }
}

fn flag(args: &Namespace, dest: &str) -> bool {
    matches!(args.get(dest), Some(Arg::Bool(true)))
}

fn stored(root: &ConfigRoot) -> Result<Settings, Error> {
    settings::load(root)?.ok_or_else(|| Error::value(settings::SETUP_HINT))
}

fn transcribe(out: &mut Out, args: &Namespace, root: &ConfigRoot) -> Result<i32, Error> {
    let mut user = stored(root)?;
    for dest in ["primary_asr", "secondary_asr", "polishing_endpoint", "phoneme_service"] {
        if let Some(url) = text(args, dest) {
            settings::validate_url(&url).map_err(Error::Value)?;
        }
    }
    let overrides: [(&str, &mut String); 6] = [
        ("primary_asr", &mut user.primary_asr),
        ("secondary_asr", &mut user.secondary_asr),
        ("polishing_endpoint", &mut user.polishing_endpoint),
        ("polishing_model", &mut user.polishing_model),
        ("api_key_file", &mut user.api_key_file),
        ("phoneme_service", &mut user.phoneme_service),
    ];
    for (dest, field) in overrides {
        if let Some(value) = text(args, dest) {
            *field = value;
        }
    }
    if text(args, "secondary_asr").is_some() {
        user.secondary_asr_on = true;
    }
    if text(args, "phoneme_service").is_some() {
        user.phoneme_service_on = true;
    }
    let pipeline_settings = pipeline::settings_from(&user)?;
    let recording = text(args, "recording").expect("required");
    let result = pipeline::run(&recording, &pipeline_settings, root)?;
    for failure in &result.failures {
        eprintln!("votype: {}", failure.message);
    }
    if !result.has_output() {
        return Ok(1);
    }
    out.line(&result.final_text);
    Ok(0)
}

fn settings_show(out: &mut Out, root: &ConfigRoot) -> Result<i32, Error> {
    for (key, value) in stored(root)?.as_rows() {
        out.line(&format!("{key} = {}", if value.is_empty() { "(not set)" } else { &value }));
    }
    Ok(0)
}

fn settings_set(out: &mut Out, args: &Namespace, root: &ConfigRoot) -> Result<i32, Error> {
    let key = text(args, "key").expect("required");
    let value = text(args, "value").expect("required");
    let new = settings::with_value(settings::load(root)?, &key, &value)?;
    checks::save_checked(root, &new, text(args, "api_key_file").as_deref())?;
    let mut shown = new.get(&key);
    if shown.is_empty() && settings::TIMEOUT_KEYS.contains(&key.as_str()) {
        shown = format!("{} (default)", settings::seconds_text(settings::default_seconds(&key)));
    }
    out.line(&format!("{key} = {shown}"));
    Ok(0)
}

fn settings_models(out: &mut Out, args: &Namespace, root: &ConfigRoot) -> Result<i32, Error> {
    let current = stored(root)?;
    let key_file = text(args, "api_key_file").filter(|f| !f.is_empty()).unwrap_or_else(|| current.api_key_file.clone());
    for model in checks::polishing_models(&current.polishing_endpoint, &key_file)? {
        out.line(&format!("{} {model}", if model == current.polishing_model { '*' } else { ' ' }));
    }
    Ok(0)
}

fn settings_asr(out: &mut Out, root: &ConfigRoot) -> Result<i32, Error> {
    let current = stored(root)?;
    let width = settings::ASR_KEYS.iter().map(|k| k.chars().count()).max().unwrap_or(0);
    for choice in settings::list_asr_choices(&current)? {
        let mark = if choice.key == current.single_asr { '*' } else { ' ' };
        let mut line = format!("{mark} {:<width$}  {}", choice.key, choice.label);
        if choice.label != choice.url {
            line.push_str(&format!("  ({})", choice.url));
        }
        if let Some(error) = &choice.error {
            line.push_str(&format!("  [unreachable: {error}]"));
        }
        out.line(&line);
    }
    Ok(0)
}

/// reply.get(key) as Python prints it ("None" when missing).
pub(crate) fn reply_text(reply: &Value, key: &str) -> Option<String> {
    reply.as_object().and_then(|o| o.get(key)).map(pyjson::py_str)
}


pub(crate) fn reply_ok(reply: &Value) -> bool {
    pyjson::truthy(reply.as_object().and_then(|o| o.get("ok")))
}

fn key_error(key: &str) -> Error {
    Error::unexpected("KeyError", crate::py::repr(key))
}

fn settings_page(out: &mut Out, root: &ConfigRoot) -> Result<i32, Error> {
    let reply = daemon::send_command(&root.path, "settings-page")?;
    pyjson::check_get(&reply)?;
    if !reply_ok(&reply) {
        let message = reply_text(&reply, "message").unwrap_or_else(|| "None".to_string());
        eprintln!("votype: {message}");
        return Ok(1);
    }
    out.line(&reply_text(&reply, "url").ok_or_else(|| key_error("url"))?);
    Ok(0)
}

/// start or stop: one command to the daemon; exit 1 when it refused.
fn run_command(out: &mut Out, command: &str, root: &ConfigRoot) -> Result<i32, Error> {
    let reply = daemon::send_command(&root.path, command)?;
    pyjson::check_get(&reply)?;
    let shown = reply_text(&reply, "message").or_else(|| reply_text(&reply, "status")).unwrap_or_else(|| "None".into());
    out.line(&shown);
    Ok(if reply_ok(&reply) { 0 } else { 1 })
}

/// The code the running daemon loaded; after an upgrade a daemon that was not restarted still runs the old one.
fn daemon_version(version: Option<String>) -> String {
    let this = version::current();
    match version {
        None => format!("unknown (older than this votype {this}; restart the daemon)"),
        Some(version) if version != this => format!("{version} (this votype is {this}; restart the daemon)"),
        Some(version) => version,
    }
}

fn status(out: &mut Out, root: &ConfigRoot) -> Result<i32, Error> {
    let socket = daemon::printable_socket_name(&root.path)?;
    out.line(&format!("root={} socket={socket}", root.path));
    let reply = match daemon::send_command(&root.path, "status") {
        Ok(reply) => reply,
        Err(Error::DaemonNotRunning(_)) => {
            out.line("Daemon: not running (start it with `votype daemon`)");
            let current = settings::load(root)?;
            out.line(&format!("Polishing model: {}", settings::polishing_model_text(current.as_ref())));
            return Ok(1);
        }
        Err(Error::DaemonNotResponding(_)) => {
            out.line(&format!("Daemon: not responding (no reply within {} s)",
                              crate::py::format_g(daemon::CLIENT_TIMEOUT_S)));
            return Ok(1);
        }
        Err(other) => return Err(other),
    };
    pyjson::check_index(&reply)?;
    let field = |key: &str| reply.as_object().and_then(|o| o.get(key));
    out.line(&format!("Daemon: {}", field("status").map(pyjson::py_str).ok_or_else(|| key_error("status"))?));
    let version = field("version").filter(|v| !v.is_null()).map(pyjson::py_str);
    out.line(&format!("Daemon version: {}", daemon_version(version)));
    let model = field("polishing_model").map(pyjson::py_str).ok_or_else(|| key_error("polishing_model"))?;
    out.line(&format!("Polishing model: {model}"));
    Ok(0)
}

fn run(out: &mut Out, args: &Namespace) -> Result<i32, Error> {
    let root = ConfigRoot { path: config::resolve_config_root(text(args, "root").as_deref())? };
    let handler = text(args, "handler").expect("every sub-command sets a handler");
    match handler.as_str() {
        "transcribe" => transcribe(out, args, &root),
        "setup" => setup::run(&root),
        "settings_show" => settings_show(out, &root),
        "settings_set" => settings_set(out, args, &root),
        "settings_models" => settings_models(out, args, &root),
        "settings_asr" => settings_asr(out, &root),
        "settings_page" => settings_page(out, &root),
        "status" => status(out, &root),
        "command" => run_command(out, &text(args, "command").expect("the sub-command name"), &root),
        "daemon" => crate::daemon_cli::run_daemon(text(args, "api_key_file"), flag(args, "no_tray"), &root),
        "toggle" => crate::daemon_cli::toggle(&root),
        "kill" => crate::daemon_cli::kill(&root),
        other => Err(Error::unexpected(
            "NotImplementedError",
            format!("`votype {}` is not in this Rust build yet", other.replace('_', " "))
        )),
    }
}

pub fn main(argv: Vec<String>) -> i32 {
    // Python reads the setup suggestions when votype.cli imports votype.setup, before the arguments are parsed;
    // an error there ends in a traceback.
    if let Err(err) = setup::load_suggestions() {
        eprintln!("{}", error::crash_text(&error::python_class(&err), &err.to_string()));
        return 1;
    }
    let parser = build_parser();
    let args = match parser.parse_args(&argv) {
        Ok(args) => args,
        Err(Exit { code, stdout, stderr }) => {
            let _ = std::io::stdout().write_all(stdout.as_bytes());
            let _ = std::io::stderr().write_all(stderr.as_bytes());
            return code;
        }
    };
    let mut out = Out(std::io::stdout());
    match run(&mut out, &args) {
        Ok(code) => code,
        Err(Error::Unexpected { class, message }) if class != "wave.Error" => {
            // Python ends such a failure with a traceback; its last line is what the user reads.
            let _ = out.0.flush();
            eprintln!("{}", crate::error::crash_text(&class, &message));
            1
        }
        Err(err) => {
            let _ = out.0.flush();
            eprintln!("votype: {err}");
            1
        }
    }
}
