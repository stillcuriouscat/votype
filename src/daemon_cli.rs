//! The commands that run or drive the daemon (votype/cli.py: `daemon`, `toggle`, `kill`); `start`, `stop`,
//! `status` and `settings page` are in cli.rs.

use std::sync::Arc;

use serde_json::Value;

use crate::config::{ConfigRoot, PRODUCT_NAME};
use crate::daemon::{self, BindError, Components, Daemon, StartFailure};
use crate::desktop::{NotifySendNotifier, XdotoolTyper};
use crate::error::Error;
use crate::recorder::SubprocessRecorder;
use crate::settings_page::SettingsPage;
use crate::{hotkey, logging, pyjson, settings};

/// print(): a closed stdout is ignored, as nobody reads it.
fn print(line: &str) {
    use std::io::Write;
    let _ = writeln!(std::io::stdout(), "{line}");
}

fn truthy(value: Option<&Value>) -> bool {
    match value {
        None | Some(Value::Null) | Some(Value::Bool(false)) => false,
        Some(Value::Bool(true)) => true,
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
        Some(Value::Number(n)) => n.as_f64().is_some_and(|f| f != 0.0),
    }
}

/// `votype daemon`: one per config root. Without the tray (a later slice) it runs as `--no-tray` does.
pub fn run_daemon(api_key_file: Option<String>, root: &ConfigRoot) -> Result<i32, Error> {
    logging::configure();
    daemon::catch_termination_signals();
    // before anything else: a second daemon exits here
    let listener = match daemon::bind_socket(&root.path) {
        Ok(listener) => listener,
        Err(BindError::AlreadyRunning(message)) => {
            eprintln!("votype: {message}");
            return Ok(1);
        }
        Err(BindError::Other(err)) => return Err(err),
    };
    logging::info("root", &hotkey::ensure_toggle_hotkey());
    // the daemon starts anyway: Super+R then says what is wrong
    match settings::load(root) {
        Ok(Some(_)) => {}
        Ok(None) => logging::warning("root", settings::SETUP_HINT),
        Err(err @ (Error::Sqlite(_) | Error::Damaged(_))) => logging::error("root", &err.to_string()),
        Err(other) => return Err(other),
    }
    let page = SettingsPage::start(root)?;
    let components = Components {
        recorder: SubprocessRecorder::new(),
        api_key_file,
        typer: XdotoolTyper,
        notifier: NotifySendNotifier { title: PRODUCT_NAME.to_string() },
        settings_page_url: page.url(),
    };
    let core = Arc::new(Daemon::new(root.clone(), components));
    let exit_code = daemon::serve(listener, &core, daemon::wait_for_termination_signal);
    page.stop();
    daemon::exit_at_once(exit_code) // never waits for the Recording being processed
}

/// The hotkey. With no daemon running, start one and say so; a daemon that does not answer is broken: replace it
/// (user decision 2026-10-05, 4b).
pub fn toggle(root: &ConfigRoot) -> Result<i32, Error> {
    let reply = match daemon::send_command_or_hung(&root.path, "toggle") {
        Ok(reply) => reply,
        Err((Error::DaemonNotRunning(message), _)) => {
            eprintln!("votype: {message}; starting it");
            return start_daemon_for_hotkey(root, None);
        }
        Err((Error::DaemonNotResponding(message), pid)) => {
            eprintln!("votype: {message}; restarting it");
            return start_daemon_for_hotkey(root, Some((message, pid)));
        }
        Err((other, _)) => return Err(other),
    };
    pyjson::check_get(&reply)?;
    let field = |key: &str| reply.as_object().and_then(|o| o.get(key)).map(pyjson::py_str);
    print(&field("message").or_else(|| field("status")).unwrap_or_else(|| "None".to_string()));
    Ok(if truthy(reply.as_object().and_then(|o| o.get("ok"))) { 0 } else { 1 })
}

fn start_daemon_for_hotkey(root: &ConfigRoot, hung: Option<(String, Option<i32>)>) -> Result<i32, Error> {
    let notifier = NotifySendNotifier { title: PRODUCT_NAME.to_string() };
    let reporter = daemon::failure_reporter(root, &notifier, Vec::new());
    let started = match hung {
        None => {
            notifier.notify("Starting service, please wait...\nRecording unavailable until startup completes", false);
            daemon::start_in_background(root, None)
        }
        Some((message, pid)) => {
            reporter.report(&format!("Service is not responding ({message}); restarting it, please wait...\n\
                                      Recording unavailable until startup completes"));
            daemon::restart_in_background(root, pid)
        }
    };
    match started {
        Ok(()) => {}
        Err(StartFailure::Failed(failed)) => {
            reporter.report(&format!("Service failed to start\n{}", failed.0));
            eprintln!("votype: the daemon failed to start: {}", failed.0);
            return Ok(1);
        }
        Err(StartFailure::Other(err)) => return Err(err),
    }
    notifier.notify("Service started!\nPress the hotkey again to start recording", false);
    print("daemon started; press the hotkey again to start recording");
    Ok(0)
}

fn running_pid(root: &ConfigRoot) -> Result<Option<i32>, Error> {
    match daemon::daemon_pid(&root.path) {
        Ok(pid) => Ok(Some(pid)),
        Err(Error::DaemonNotRunning(_)) => Ok(None),
        Err(other) => Err(other),
    }
}

/// `votype kill`: stop systemd's unit first, or systemd may start the daemon again; then SIGTERM whatever still
/// holds the socket.
pub fn kill(root: &ConfigRoot) -> Result<i32, Error> {
    let pid = running_pid(root)?;
    let stop_unit = match pid {
        Some(pid) => daemon::managed_by_systemd(pid),
        None => daemon::systemd_starts(root)?,
    };
    if stop_unit {
        let status = std::process::Command::new("systemctl").args(["--user", "stop", daemon::SYSTEMD_UNIT]).status();
        if let Err(err) = status {
            return Err(Error::Os(crate::subprocess::spawn_error(&err, "systemctl")));
        }
    }
    // started by hand, or the unit did not stop it
    if let Some(still_running) = running_pid(root)? {
        daemon::terminate(&root.path, still_running)?;
    }
    print(if pid.is_none() { "Daemon is not running" } else { "Daemon stopped" });
    Ok(0)
}
