"""Command line interface. Each feature adds its own subcommand via a `_add_<name>` function."""

import argparse
import logging
import sqlite3
import subprocess
import sys
import wave
from dataclasses import replace
from pathlib import Path

from votype import __version__, config, daemon, hotkey, pipeline, settings
from votype.desktop import NotifySendNotifier, XdotoolTyper
from votype.http_client import ServiceError
from votype.recorder import SubprocessRecorder


def _add_transcribe(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("transcribe", help="run the pipeline on a WAV Recording and print the final text")
    parser.add_argument("recording", type=Path, help="WAV file")
    parser.add_argument("--primary-asr", help="primary ASR service base URL (this run only; default: stored)")
    parser.add_argument("--secondary-asr", help="secondary ASR service base URL (this run only; default: stored)")
    parser.add_argument("--polishing-endpoint", help="Polishing endpoint base URL (this run only; default: stored)")
    parser.add_argument("--polishing-model", help="Polishing model (this run only; default: stored)")
    _add_api_key_file(parser)
    parser.set_defaults(handler=_run_transcribe)


def _add_api_key_file(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--api-key-file", type=Path, default=config.DEFAULT_API_KEY_FILE,
                        help="file holding the Polishing endpoint API key")


def _run_transcribe(args: argparse.Namespace, config_root: config.ConfigRoot) -> int:
    overrides = {
        "primary_asr": args.primary_asr, "secondary_asr": args.secondary_asr,
        "polishing_endpoint": args.polishing_endpoint, "polishing_model": args.polishing_model,
    }
    for name in ("primary_asr", "secondary_asr", "polishing_endpoint"):
        if overrides[name] is not None:
            settings.validate_url(overrides[name])
    user_settings = replace(settings.load(config_root),
                            **{name: value for name, value in overrides.items() if value is not None})
    pipeline_settings = pipeline.settings_from(user_settings, args.api_key_file)
    result = pipeline.run(args.recording, pipeline_settings, config_root)
    for failure in result.failures:
        print(f"votype: {failure.message}", file=sys.stderr)
    if not result.has_output:
        return 1
    print(result.final_text)
    return 0


def _add_settings(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("settings", help="show or change the service URLs, the Polishing model, "
                                                    "Polish on/off and the single ASR")
    actions = parser.add_subparsers(dest="settings_command", required=True)
    actions.add_parser("show", help="print the current settings").set_defaults(handler=_run_settings_show)
    set_parser = actions.add_parser(
        "set", help="change one setting (polishing-model is checked against the endpoint; "
                    "polish takes on|off; single-asr takes primary-asr|secondary-asr)")
    set_parser.add_argument("key", choices=settings.KEYS)
    set_parser.add_argument("value")
    _add_api_key_file(set_parser)
    set_parser.set_defaults(handler=_run_settings_set)
    models_parser = actions.add_parser("models", help="list the models the Polishing endpoint offers")
    _add_api_key_file(models_parser)
    models_parser.set_defaults(handler=_run_settings_models)
    actions.add_parser("asr", help="list the ASR services for Polish off (* = the single ASR)").set_defaults(
        handler=_run_settings_asr)
    dialog_parser = actions.add_parser("dialog", help="open the settings dialog (the tray's Settings... item)")
    _add_api_key_file(dialog_parser)
    dialog_parser.set_defaults(handler=_run_settings_dialog)


def _run_settings_show(_args: argparse.Namespace, config_root: config.ConfigRoot) -> int:
    current = settings.load(config_root)
    for key in settings.KEYS:
        value = current.get(key)
        suffix = " (default)" if value == settings.DEFAULTS.get(key) else ""
        print(f"{key} = {value}{suffix}")
    return 0


def _run_settings_set(args: argparse.Namespace, config_root: config.ConfigRoot) -> int:
    if args.key == settings.POLISHING_MODEL:
        endpoint = settings.load(config_root).polishing_endpoint
        available = settings.list_polishing_models(endpoint, config.read_api_key(args.api_key_file))
        updated = settings.set_polishing_model(config_root, args.value, available)
    elif args.key in settings.URL_KEYS:
        updated = settings.set_url(config_root, args.key, args.value)
    else:
        updated = settings.set_choice(config_root, args.key, args.value)
    print(f"{args.key} = {updated.get(args.key)}")
    return 0


def _run_settings_models(args: argparse.Namespace, config_root: config.ConfigRoot) -> int:
    current = settings.load(config_root)
    for model in settings.list_polishing_models(current.polishing_endpoint, config.read_api_key(args.api_key_file)):
        print(f"{'*' if model == current.polishing_model else ' '} {model}")
    return 0


def _run_settings_asr(_args: argparse.Namespace, config_root: config.ConfigRoot) -> int:
    current = settings.load(config_root)
    width = max(len(key) for key in settings.ASR_KEYS)
    for choice in settings.list_asr_choices(current):
        line = f"{'*' if choice.key == current.single_asr else ' '} {choice.key:<{width}}  {choice.label}"
        if choice.label != choice.url:
            line += f"  ({choice.url})"
        if choice.error:
            line += f"  [unreachable: {choice.error}]"
        print(line)
    return 0


def _run_settings_dialog(args: argparse.Namespace, config_root: config.ConfigRoot) -> int:
    # Imported here on purpose: gi and a display are only needed for the dialog (see _run_daemon).
    from votype.settings_dialog import run_standalone
    return run_standalone(config_root, args.api_key_file)


def _add_daemon(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("daemon", help="run the daemon (tray icon, hotkey toggle); one per config root")
    parser.add_argument("--no-tray", action="store_true", help="run without the GTK tray icon")
    _add_api_key_file(parser)
    parser.set_defaults(handler=_run_daemon)
    subparsers.add_parser("toggle", help="start a Recording, or stop it and type the text").set_defaults(
        handler=_run_toggle)
    subparsers.add_parser("start", help="start a Recording").set_defaults(handler=_run_command)
    subparsers.add_parser("stop", help="stop the Recording and type the text").set_defaults(handler=_run_command)
    subparsers.add_parser("kill", help="stop the daemon (the installed one through its systemd user service)"
                          ).set_defaults(handler=_run_kill)
    subparsers.add_parser("status", help="show the daemon state and the Polishing model").set_defaults(
        handler=_run_status)


def _run_daemon(args: argparse.Namespace, config_root: config.ConfigRoot) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        listener = daemon.bind_socket(config_root.path)  # before anything else: a second daemon exits here
    except daemon.DaemonAlreadyRunning as exc:
        print(f"votype: {exc}", file=sys.stderr)
        return 1
    if config_root.installed:  # the hotkey runs /usr/bin/votype, so only the installed daemon may add it
        logging.info(hotkey.ensure_toggle_hotkey())
    notifier = NotifySendNotifier(config_root.display_name)
    components = daemon.Components(
        recorder=SubprocessRecorder(),
        transcriber=daemon.pipeline_transcriber(config_root, args.api_key_file, notifier),
        typer=XdotoolTyper(),
        notifier=notifier,
        polishing_model=daemon.stored_polishing_model(config_root),
        check_settings=daemon.stored_settings_check(config_root),
    )
    core = daemon.Daemon(config_root, components)
    if args.no_tray:
        return daemon.serve(listener, core, daemon.wait_for_termination_signal)
    # Imported here on purpose: gi and a display are only needed with the tray,
    # so `--no-tray` and the test sandbox work without them.
    from votype.tray import Tray
    return daemon.serve(listener, core, Tray(core, args.api_key_file).run)


def _run_toggle(_args: argparse.Namespace, config_root: config.ConfigRoot) -> int:
    """The hotkey. With no daemon running, start one and say so (the old version's toggle_recording); a daemon
    that does not answer is broken: replace it (user decision 2026-10-05, 4b)."""
    try:
        reply = daemon.send_command(config_root.path, "toggle")
    except daemon.DaemonNotRunning as exc:
        print(f"votype: {exc}; starting it", file=sys.stderr)
        return _start_daemon_for_hotkey(config_root)
    except daemon.DaemonNotResponding as exc:
        print(f"votype: {exc}; restarting it", file=sys.stderr)
        return _start_daemon_for_hotkey(config_root, hung=exc)
    print(reply.get("message", reply.get("status")))
    return 0 if reply.get("ok") else 1


def _run_command(args: argparse.Namespace, config_root: config.ConfigRoot) -> int:
    """start or stop: one command to the daemon; exit 1 when it refused."""
    reply = daemon.send_command(config_root.path, args.command)
    print(reply.get("message", reply.get("status")))
    return 0 if reply.get("ok") else 1


def _daemon_pid(config_root: config.ConfigRoot) -> int | None:
    try:
        return daemon.daemon_pid(config_root.path)
    except daemon.DaemonNotRunning:
        return None


def _run_kill(_args: argparse.Namespace, config_root: config.ConfigRoot) -> int:
    was_running = _daemon_pid(config_root) is not None
    if daemon.runs_under_systemd(config_root):  # stop the unit first, or systemd may start the daemon again
        subprocess.run(["systemctl", "--user", "stop", daemon.SYSTEMD_UNIT], check=False)
    pid = _daemon_pid(config_root)  # still there: not installed, or started by hand
    if pid is not None:
        daemon.terminate(config_root.path, pid)
    print("Daemon stopped" if was_running else "Daemon is not running")
    return 0


def _start_daemon_for_hotkey(config_root: config.ConfigRoot, hung: daemon.DaemonNotResponding | None = None) -> int:
    notifier = NotifySendNotifier(config_root.display_name)
    try:
        if hung is None:
            notifier.notify("Starting service, please wait...\nRecording unavailable until startup completes")
            daemon.start_in_background(config_root)
        else:
            daemon.failure_reporter(config_root, notifier).report(
                f"Service is not responding ({hung}); restarting it, please wait...\n"
                f"Recording unavailable until startup completes")
            daemon.restart_in_background(config_root, hung.pid)
    except daemon.DaemonStartFailed as exc:
        daemon.failure_reporter(config_root, notifier).report(f"Service failed to start\n{exc}")
        print(f"votype: the daemon failed to start: {exc}", file=sys.stderr)
        return 1
    notifier.notify("Service started!\nPress the hotkey again to start recording")
    print("daemon started; press the hotkey again to start recording")
    return 0


def _run_status(_args: argparse.Namespace, config_root: config.ConfigRoot) -> int:
    print(f"root={config_root.path} channel={config_root.channel} "
          f"socket={daemon.printable_socket_name(config_root.path)}")
    try:
        reply = daemon.send_command(config_root.path, "status")
    except daemon.DaemonNotRunning:
        print("Daemon: not running (start it with `votype daemon`)")
        print(f"Polishing model: {settings.load(config_root).polishing_model}")
        return 1
    except daemon.DaemonNotResponding:
        print(f"Daemon: not responding (no reply within {daemon.CLIENT_TIMEOUT_S:g} s)")
        return 1
    print(f"Daemon: {reply['status']}")
    print(f"Daemon version: {_daemon_version(reply.get('version'))}")
    print(f"Polishing model: {reply['polishing_model']}")
    return 0


def _daemon_version(version: str | None) -> str:
    """The code the running daemon loaded; after an upgrade a daemon that was not restarted still runs the old one."""
    if version is None:  # daemons built before 2026-10-05 do not report it
        return f"unknown (older than this votype {__version__}; restart the daemon)"
    if version != __version__:
        return f"{version} (this votype is {__version__}; restart the daemon)"
    return version


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="votype", description="Global voice typing for Linux.")
    parser.add_argument("--version", action="version", version=f"votype {__version__}")
    parser.add_argument("--root", type=Path, default=None,
                        help=f"config root (default: ${config.CONFIG_ROOT_ENV}, else {config.PRODUCTION_CONFIG_ROOT} "
                             f"when installed and {config.DEVELOPMENT_CONFIG_ROOT} otherwise; "
                             f"a run that is not installed refuses the Production root)")
    subparsers = parser.add_subparsers(dest="command", required=True)
    _add_transcribe(subparsers)
    _add_settings(subparsers)
    _add_daemon(subparsers)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config_root = config.select_config_root(args.root)
        return args.handler(args, config_root)
    except (ServiceError, OSError, ValueError, wave.Error, sqlite3.Error, daemon.DaemonNotRunning,
            daemon.DaemonNotResponding) as exc:
        print(f"votype: {exc}", file=sys.stderr)
    return 1
