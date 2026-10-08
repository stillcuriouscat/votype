"""Differential harness core: run one scenario against one votype build, capture everything the user can
observe, normalise what differs from run to run, and compare two such observations.

    obs_a = observe(build_a, scenario, session, base_dir)
    obs_b = observe(build_b, scenario, session, base_dir)
    diffs = differences(obs_a, obs_b)         # [] when the builds behave the same
    print(report(scenario.name, build_a, build_b, diffs))

An observation is plain JSON-like data:
  runs           every votype process the scenario ran: its arguments, exit code, stdout, stderr
  requests       every HTTP request each fake service got, in order: method, path, Authorization,
                 Content-Type, and the body parsed (JSON as data, multipart as its parts in order)
  notifications  every notification that reached the session bus: app, summary, body, urgency, expiry
  root, home     every file the build left in its config root and its HOME (CSV raw text and rows,
                 errors.log, settings.db tables and rows, Recordings by WAV format, other files by content)
  daemons        the exit code of each daemon the scenario started
  extra          what the scenario read from the desktop (typed text, Kitty pastes, the clipboard)

Not compared (1:1 scope, decision 3 of bd voice_input-dhw): log lines (the daemon's own output), the
layout of usage errors (exit code 2), tracebacks / panics (only that the build crashed), the timestamp
format of errors.log (Q19), raw JSON encoding and multipart boundaries (the parsed bodies are compared),
headers other than Authorization and Content-Type.

Normalisation replaces only values known to differ between two runs of the same build, never a whole
class of text: the run's directory (<RUN>), each fake service's address (http://<primary>), the build's
own version (<VERSION>), the daemon socket name of this root (@<SOCKET>), timestamps in votype's formats
that fall inside the run (<TS>; one outside the run, or in another format, stays as it is and shows as a
difference), and the CSV step-time columns when they have the format N.NN (<s>).

Library reasons (user decision 2026-10-08, bd voice_input-l4h): in what votype reports (stdout, stderr,
notifications, errors.log) a text that comes from a library (the OS's strerror, urllib, http.client, json,
wave, sqlite3, subprocess, Python's repr of a reply) is compared by its category only: each form in
LIBRARY_FORMS is replaced by "<library: CATEGORY>" (with what votype passed into it, such as a file name);
votype's own words around it stay compared character by character, and a form not listed stays as it is.
"""

import array
import ast
import email
import email.policy
import functools
import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import time
import unicodedata
import wave
from collections.abc import Callable
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from tests import daemon_protocol, settings_db, votype_cmd
from tests.fake_http import FakeService, closed_port, start_service, stop_service
from tests.real_session import RealSession, stop_process_group

TZ = "Asia/Shanghai"  # both builds run in the user's zone: a build writing UTC instead of local time shows
OLD_TIMESTAMP = "2000-01-01T00:00:00"  # updated_at of the rows a scenario stores (votype's writes are newer)
CLIPBOARD_BEFORE = "the user's clipboard before votype typed"
SYSTEM_PYTHON = "/usr/bin/python3"
TARGET_SCRIPT = votype_cmd.REPO_ROOT / "tests" / "thin" / "paste_target.py"
DAEMON_READY_S = 30.0
SETTLE_S = 20.0
USAGE_EXIT = 2
CRASH_MARKERS = ("Traceback (most recent call last)", re.compile(r"thread '[^']*' panicked at"))
TIMESTAMP_FORMATS = (  # (pattern, strptime format): votype's own formats
    (re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"), "%Y-%m-%d %H:%M:%S"),  # CSV, errors.log
    (re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"), "%Y-%m-%dT%H:%M:%S"),  # settings.db updated_at
    (re.compile(r"(?<=recording_)\d{8}_\d{6}"), "%Y%m%d_%H%M%S"),  # Recording file names
    (re.compile(r"(?<=\.damaged-)\d{8}-\d{6}"), "%Y%m%d-%H%M%S"),  # a damaged settings.db set aside
)
# errors.log: any common timestamp at the start of a line (its format may differ, Q19)
LOG_TIMESTAMP = re.compile(r"^(?:<TS>|\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})? ",
                           re.MULTILINE)
STEP_SECONDS = re.compile(r"\d+\.\d{2}")
CSV_STEP_COLUMNS = range(10, 14)  # primary_asr_s, secondary_asr_s, polish_s, typing_s
WAV_HEADER_BYTES = 44
MISSING = "<missing>"


@dataclass(frozen=True)
class Build:
    """One votype build: its command line (VOTYPE_CMD_A / VOTYPE_CMD_B), run in `cwd`."""

    label: str
    argv: tuple[str, ...]
    cwd: Path = votype_cmd.REPO_ROOT

    @classmethod
    def from_env(cls, label: str) -> "Build":
        text = os.environ.get(f"VOTYPE_CMD_{label}")
        return cls(label, votype_cmd._resolve(shlex.split(text)) if text else votype_cmd.VOTYPE)

    def __str__(self) -> str:
        where = "" if self.cwd == votype_cmd.REPO_ROOT else f" (in {self.cwd})"
        return f"{self.label}: {shlex.join(self.argv)}{where}"

    def version(self) -> str:
        return _version(self.argv, self.cwd)


@functools.cache
def _version(argv: tuple[str, ...], cwd: Path) -> str:
    out = subprocess.run([*argv, "--version"], cwd=cwd, env=votype_cmd.child_env(), capture_output=True,
                         text=True, timeout=30).stdout
    assert out.startswith("votype "), f"{shlex.join(argv)} --version printed {out!r}"
    return out.removeprefix("votype ").strip()


@dataclass(frozen=True)
class Scenario:
    name: str
    drive: Callable[["Run"], None]
    expect: dict  # witness on the reference observation: exits, requests, notifications, typed, csv_rows
    daemon: bool = False  # runs a daemon in the session (seconds, not a fraction of one)
    full_only: bool = False  # only with VOTYPE_DIFF_FULL=1 (and in the mutation run)
    timeout_s: float = 60.0  # pytest's limit for both builds together


class Run:
    """One build running one scenario in its own directory: <dir>/root (the config root), <dir>/home (HOME and
    the XDG dirs, GSettings on GLib's keyfile backend there), <dir>/in (the inputs)."""

    def __init__(self, build: Build, session: RealSession, directory: Path) -> None:
        self.build, self.session, self.dir = build, session, directory
        self.root, self.home, self.inputs = directory / "root", directory / "home", directory / "in"
        for path in (self.home, self.inputs):
            path.mkdir(parents=True)
        self.services: dict[str, FakeService] = {}
        self.urls: dict[str, str] = {}  # service name -> base URL (fake or closed port)
        self.results: list[dict] = []
        self.daemons: list[subprocess.Popen] = []
        self.extra: dict = {}
        self.exact_audio = True  # False when the audio comes from the microphone (never the same twice)
        self._last_start_second: int | None = None  # see dictate()
        self._stack = ExitStack()
        self._cleanups: list[Callable[[], None]] = []
        self._notified = len(session.notifications_before_barrier())
        self.started = time.time()

    # --- inputs ----------------------------------------------------------------------------------
    @property
    def env(self) -> dict:
        env = votype_cmd.child_env(self.session.env)
        env.pop("VOTYPE_ROOT", None)
        env.update(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / ".config"),
                   XDG_CACHE_HOME=str(self.home / ".cache"), XDG_DATA_HOME=str(self.home / ".local/share"),
                   XDG_STATE_HOME=str(self.home / ".local/state"), GSETTINGS_BACKEND="keyfile", TZ=TZ,
                   LANG="C.UTF-8")
        return env

    def service(self, name: str, respond, delay_s: float = 0.0, held: bool = False) -> str:
        """A fake service answering with `respond`; its base URL (normalised to http://<name>/v1)."""
        fake = start_service(respond, delay_s, held)
        self._cleanups.append(lambda: stop_service(fake))
        self.services[name] = fake
        self.urls[name] = fake.base_url
        return fake.base_url

    def closed(self, name: str) -> str:
        """A port nobody listens on (connection refused), held while the run lasts."""
        self.urls[name] = self._stack.enter_context(closed_port())
        return self.urls[name]

    def store(self, rows: dict) -> None:
        """settings.db holding exactly `rows` (as votype's save writes them), stored long ago."""
        settings_db.write_rows(self.root, rows)
        with closing(sqlite3.connect(settings_db.db_path(self.root), isolation_level=None)) as db:
            db.execute("UPDATE settings SET updated_at = ?", (OLD_TIMESTAMP,))

    def write(self, name: str, data: bytes | str) -> Path:
        path = self.inputs / name
        path.write_bytes(data.encode() if isinstance(data, str) else data)
        return path

    # --- votype ----------------------------------------------------------------------------------
    def votype(self, *args, root: bool = True, timeout: float = 30.0, mentions: tuple[str, ...] = ()
               ) -> subprocess.CompletedProcess:
        """Run `votype [--root R] ARGS` to its end and record it. `mentions`: what a usage error (exit 2) must
        name (its layout is not compared)."""
        argv = [*self.build.argv, *(["--root", str(self.root)] if root else []), *map(str, args)]
        result = subprocess.run(argv, cwd=self.build.cwd, env=self.env, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
        self.results.append({"args": list(map(str, args)), "exit": result.returncode, "stdout": result.stdout,
                             "stderr": result.stderr, "mentions": list(mentions)})
        return result

    def start_daemon(self) -> subprocess.Popen:
        """`votype --root R daemon --no-tray`, its output in files outside the root; returns once it answers."""
        out = self.dir / f"daemon-{len(self.daemons)}"
        out.mkdir()
        with open(out / "stdout", "wb") as stdout, open(out / "stderr", "wb") as stderr:
            process = subprocess.Popen([*self.build.argv, "--root", str(self.root), "daemon", "--no-tray"],
                                       cwd=self.build.cwd, env=self.env, stdin=subprocess.DEVNULL, stdout=stdout,
                                       stderr=stderr, start_new_session=True)
        self.daemons.append(process)
        self.wait(lambda: process.poll() is not None or self.status() is not None, DAEMON_READY_S, "daemon ready")
        return process

    def status(self) -> str | None:
        """The daemon's status through its socket protocol (tests/daemon_protocol.py), None without a daemon."""
        try:
            return daemon_protocol.send(self.root, "status")["status"]
        except (OSError, ValueError, KeyError):
            return None

    def wait(self, predicate, timeout_s: float, what: str):
        deadline = time.monotonic() + timeout_s
        while not (value := predicate()):
            if time.monotonic() > deadline:
                raise TimeoutError(f"{what}: not within {timeout_s:g} s")
            time.sleep(0.05)
        return value

    def csv_rows(self) -> int:
        path = self.root / "transcriptions.csv"
        return max(0, len(parse_csv_raw(path.read_text("utf-8", "replace"))) - 1) if path.is_file() else 0

    def dictate(self, start: str = "start", stop: str = "stop", row: bool = True) -> None:
        """One Recording through the running daemon: START, the tone into the microphone, STOP, until idle (with a
        new Training data row unless `row` is False: a pipeline that crashed writes none).

        Each Recording starts in a new second: a Recording's name has the second it started in, and a second one in
        the same second gets "_1", so a faster build would name it differently (bd h8l)."""
        self.exact_audio = False
        rows = self.csv_rows()
        if self._last_start_second is not None:
            time.sleep(max(0.0, self._last_start_second + 1 - time.time()))
        started = self.votype(start)
        self._last_start_second = int(time.time())  # the daemon named the Recording before it replied
        found = re.fullmatch(r"recording to (.+)\n", started.stdout)
        if started.returncode != 0 or not found:
            raise RuntimeError(f"`votype {start}` did not start a Recording: {started.stdout!r} {started.stderr!r}")
        recording = Path(found[1])
        if not re.fullmatch(r"recording_\d{8}_\d{6}\.wav", recording.name):
            raise RuntimeError(f"two Recordings started in the same second: {recording.name}")
        self.wait(lambda: recording.exists() and recording.stat().st_size > WAV_HEADER_BYTES, 10, "recorder streams")
        self.session.play(self.tone_for_microphone(), into=recording)
        self.votype(stop)
        self.wait(lambda: self.status() == "idle" and (not row or self.csv_rows() > rows), SETTLE_S, "idle")

    def tone_for_microphone(self) -> Path:
        path = self.inputs / "microphone-tone.wav"
        if not path.exists():
            write_samples(path, tone_samples(0.5, 3000))
        return path

    # --- the desktop -----------------------------------------------------------------------------
    def paste_target(self) -> Path:
        """A focused GTK text box (tests/thin/paste_target.py) logging every insertion; returns the log."""
        title = f"votype-diff-{self.dir.name}"
        log = self.dir / "typed.jsonl"
        self.session.open_focused([SYSTEM_PYTHON, str(TARGET_SCRIPT), title, str(self.dir / "typed.txt"), str(log)],
                                  title)
        self._cleanups.append(lambda: self._close_window(title))
        return log

    def _close_window(self, title: str) -> None:
        for process in [p for p in self.session.processes if title in map(str, p.args)]:
            stop_process_group(process)
            self.session.processes.remove(process)

    def read_typed(self, log: Path, count: int) -> None:
        """extra["typed"]: the insertions, once there are `count` (a paste lands a moment after the key press)."""
        def typed() -> list:
            return [json.loads(line)["text"] for line in log.read_text("utf-8").splitlines()] if log.exists() else []
        try:
            self.wait(lambda: len(typed()) >= count, 5, "typed")
        except TimeoutError:
            pass
        time.sleep(0.3)  # anything typed twice would arrive now
        self.extra["typed"] = typed()

    def set_clipboard(self, text: str = CLIPBOARD_BEFORE) -> None:
        subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode(), env=self.session.env, timeout=5,
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def read_clipboard(self) -> None:
        got = subprocess.run(["xclip", "-selection", "clipboard", "-o"], env=self.session.env, capture_output=True,
                             timeout=10)
        self.extra["clipboard"] = got.stdout.decode("utf-8", "replace") if got.returncode == 0 else None

    # --- the end ---------------------------------------------------------------------------------
    def finish(self, driver_error: str | None) -> dict:
        """Stop everything the run started and return its normalised observation."""
        for process in self.daemons:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
                try:
                    process.wait(10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(10)
            _kill_group(process.pid)
        _kill_socket_holder(self.root)  # a daemon `votype toggle` started by itself
        notifications = self.session.notifications_before_barrier()[self._notified:]
        for cleanup in reversed(self._cleanups):
            cleanup()
        self._stack.close()
        self.ended = time.time()
        norm = Normaliser(self)
        observation = {
            "runs": [norm.run(result) for result in self.results],
            "requests": {name: [norm.request(r, self.exact_audio) for r in fake.requests]
                         for name, fake in sorted(self.services.items())},
            "notifications": [{"app": n.app_name, "summary": norm.message(n.summary), "body": norm.message(n.body),
                               "urgency": n.urgency, "expire_ms": n.expire_timeout_ms} for n in notifications],
            "root": norm.tree(self.root, self.exact_audio),
            "home": norm.tree(self.home, self.exact_audio),
            "daemons": [process.returncode for process in self.daemons],
            "extra": norm.data(self.extra),
        }
        if driver_error is not None:
            observation["driver_error"] = norm.message(driver_error)
        return observation


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _kill_socket_holder(root: Path) -> None:
    try:
        pid = daemon_protocol.peer_pid(root)
    except OSError:
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    daemon_protocol.wait_socket_free(root)


def observe(build: Build, scenario: Scenario, session: RealSession, base: Path, keep: bool = False) -> dict:
    """Run the scenario with this build in a new directory under `base`; its observation. A scenario that
    could not be driven to its end (a build that never answers, say) is observed up to there, with the reason."""
    directory = base / f"{scenario.name}-{build.label}-{time.monotonic_ns()}"
    run = Run(build, session, directory)
    error = None
    try:
        scenario.drive(run)
    except Exception as exc:  # noqa: BLE001 - the reason is part of the observation
        error = f"{type(exc).__name__}: {exc}"
    try:
        return run.finish(error)
    finally:
        if not keep:
            shutil.rmtree(directory, ignore_errors=True)


# --- normalisation ---------------------------------------------------------------------------------

class Normaliser:
    def __init__(self, run: Run) -> None:
        self.window = (run.started - 2, run.ended + 2)
        subs = {str(run.dir): "<RUN>", run.session.env["XDG_RUNTIME_DIR"]: "<XDG_RUNTIME_DIR>",
                printable_socket(run.root): "@<SOCKET>"}
        subs |= {url.removesuffix("/v1"): f"http://<{name}>" for name, url in run.urls.items()}
        version = run.build.version()
        # whole names only: the run directory /tmp/x/run-1 is not the start of /tmp/x/run-10
        self.subs = [(re.compile(re.escape(old) + r"(?![\w.-])"), new)
                     for old, new in sorted(subs.items(), key=lambda item: -len(item[0]))]
        self.version = re.compile(rf"(?<![\w.]){re.escape(version)}(?![\w.])")

    def _in_run(self, text: str, fmt: str) -> bool:
        try:
            moment = datetime.strptime(text, fmt).replace(tzinfo=ZoneInfo(TZ)).timestamp()
        except ValueError:
            return False
        return self.window[0] <= moment <= self.window[1]

    def text(self, text: str) -> str:
        for old, new in self.subs:
            text = old.sub(new, text)
        text = self.version.sub("<VERSION>", text)
        for pattern, fmt in TIMESTAMP_FORMATS:
            text = pattern.sub(lambda m, fmt=fmt: "<TS>" if self._in_run(m[0], fmt) else m[0], text)
        return text

    def data(self, value):
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {self.text(str(k)): self.data(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.data(v) for v in value]
        return value

    def message(self, text: str) -> str:
        """What votype reports (stdout, stderr, a notification, errors.log): library reasons by category."""
        return library_reasons(self.text(text))

    def run(self, result: dict) -> dict:
        stderr = result["stderr"]
        for marker in CRASH_MARKERS:  # a crash's own text (traceback, panic message) may differ
            found = stderr.find(marker) if isinstance(marker, str) else (m.start() if (m := marker.search(stderr)) else -1)
            if found >= 0:
                stderr = stderr[:found] + "<crash>"
        if result["exit"] == USAGE_EXIT:  # a usage error: its layout may differ, what it names may not
            stderr = {"usage error naming": [word for word in result["mentions"] if word in stderr]}
        return {"args": self.data(result["args"]), "exit": result["exit"], "stdout": self.message(result["stdout"]),
                "stderr": self.message(stderr) if isinstance(stderr, str) else self.data(stderr)}

    def request(self, request, exact_audio: bool) -> dict:
        headers = {name.lower(): value for name, value in request.headers.items()}
        content_type = headers.get("content-type")
        view = {"method": request.method, "path": request.path, "authorization": headers.get("authorization")}
        if content_type and content_type.startswith("multipart/form-data"):
            view["content-type"] = re.sub(r"boundary=\S+", "boundary=<B>", content_type)
            view["parts"] = multipart_parts(content_type, request.body, exact_audio)
        elif content_type == "application/json":
            view["content-type"] = content_type
            try:
                view["json"] = self.data(json.loads(request.body))
            except ValueError:
                view["body"] = request.body.decode("utf-8", "replace")
        else:
            view["content-type"] = content_type
            view["body"] = self.text(request.body.decode("utf-8", "replace"))
        return view

    def csv(self, raw: str) -> dict:
        records = parse_csv_raw(self.text(raw))
        for fields, _end in records[1:]:
            for column in CSV_STEP_COLUMNS:
                if column < len(fields) and STEP_SECONDS.fullmatch(fields[column]):
                    fields[column] = "<s>"
        return {"raw": "".join(",".join(fields) + end for fields, end in records),
                "rows": [[unquote(f) for f in fields] for fields, _end in records]}

    def tree(self, top: Path, exact_audio: bool) -> dict:
        found = {}
        if not top.exists():
            return found
        for path in sorted(top.rglob("*")):
            if path.is_dir():
                continue
            name = self.text(path.relative_to(top).as_posix())
            if name in found:  # two Recordings both named recording_<TS>.wav: keep both, in order
                name += f" #{sum(1 for other in found if other.split(' #')[0] == name) + 1}"
            data = path.read_bytes()
            if path.name == "transcriptions.csv":
                found[name] = self.csv(data.decode("utf-8", "replace"))
            elif path.name == "errors.log":
                found[name] = LOG_TIMESTAMP.sub("<TS> ", self.message(data.decode("utf-8", "replace")))
            elif path.name == "daemon.log":
                found[name] = "<a log: its lines are not compared>"
            elif data.startswith(b"SQLite format 3\0"):
                found[name] = self.sqlite(path)
            elif data.startswith(b"RIFF"):
                found[name] = wav_view(data, exact_audio)
            else:
                try:
                    found[name] = self.text(data.decode("utf-8"))
                except UnicodeDecodeError:
                    found[name] = {"sha256": sha(data), "bytes": len(data)}
        return found

    def sqlite(self, path: Path) -> dict:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            tables = [name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
            return {table: {"columns": [list(c[1:4]) + [c[5]] for c in db.execute(f'PRAGMA table_info("{table}")')],
                            "rows": sorted(self.data(list(row)) for row in db.execute(f'SELECT * FROM "{table}"'))}
                    for table in tables}


# --- library reasons -------------------------------------------------------------------------------

ERRNO_CATEGORIES = {  # errno: (glibc's strerror, category)
    2: ("No such file or directory", "file not found"),
    13: ("Permission denied", "permission denied"),
    17: ("File exists", "file exists"),
    20: ("Not a directory", "not a directory"),
    21: ("Is a directory", "is a directory"),
    28: ("No space left on device", "disk full"),
    30: ("Read-only file system", "read-only file system"),
    32: ("Broken pipe", "connection closed"),
    101: ("Network is unreachable", "network unreachable"),
    104: ("Connection reset by peer", "connection reset"),
    110: ("Connection timed out", "timeout"),
    111: ("Connection refused", "connection refused"),
    113: ("No route to host", "host unreachable"),
    -2: ("Name or service not known", "host name not resolved"),  # getaddrinfo (socket.gaierror)
    -3: ("Temporary failure in name resolution", "host name not resolved"),
    -5: ("No address associated with hostname", "host name not resolved"),
}
MESSAGE_CATEGORIES = {  # a library's whole message: category
    "timed out": "timeout",  # socket.timeout / TimeoutError
    "Remote end closed connection without response": "connection closed",  # http.client.RemoteDisconnected
    "getaddrinfo returns an empty list": "host name not resolved",  # socket.create_connection
    "no host given": "no host in URL",  # urllib
    "file does not start with RIFF id": "not a WAV file",  # wave.Error
    "not a WAVE file": "not a WAV file",
    "fmt chunk and/or data chunk missing": "damaged WAV file",
    "data chunk before fmt chunk": "damaged WAV file",
    "file is not a database": "not a database",  # sqlite3
    "database disk image is malformed": "damaged database",
    "unable to open database file": "cannot open database",
    "database is locked": "database locked",
    "attempt to write a readonly database": "read-only database",
    **{strerror: category for strerror, category in ERRNO_CATEGORIES.values()},  # an OSError's bare strerror
}
JSON_ERRORS = ("Expecting value", "Expecting property name enclosed in double quotes", "Expecting ',' delimiter",
               "Expecting ':' delimiter", "Extra data", "Unterminated string starting at", "Invalid control character at",
               "Invalid \\escape", "Invalid \\uXXXX escape")  # json.JSONDecodeError
REPLY_DATA_AFTER = ("response has no text: ", "unexpected response: ")  # votype's words before repr(reply)
PY_STRING = r"""'(?:[^'\\\n]|\\.)*'|"(?:[^"\\\n]|\\.)*\""""
# A reason starts the text, follows ": ", "(", a JSON string's quote or urllib's wrapper, and ends the text, a
# clause or the JSON string.
_START = r"""(?:\A|(?<=: )|(?<=\()|(?<=")|(?<=<urlopen error ))"""
_END = r"""(?=[.;,)>"\r\n]|\Z)"""


def _token(category: str, detail: str = "") -> str:
    return f"<library: {category}{': ' + detail if detail else ''}>"


def _errno(match: re.Match) -> str:
    """An OSError of a listed errno with glibc's strerror for it: its category (and file name); else as it is."""
    strerror, category = ERRNO_CATEGORIES.get(int(match["errno"]), (None, None))
    if match["strerror"] != strerror:
        return match[0]
    return _token(category, ast.literal_eval(match["file"]) if match["file"] else "")


LIBRARY_FORMS: list[tuple[re.Pattern, Callable[[re.Match], str]]] = [
    # str(OSError): "[Errno 2] No such file or directory: '/x'", "[Errno 111] Connection refused"
    (re.compile(rf"\[Errno (?P<errno>-?\d+)\] (?P<strerror>[^:\n<>\]]+?)(?:: (?P<file>{PY_STRING}))?{_END}"), _errno),
    # repr(OSError): "FileNotFoundError(2, 'No such file or directory')"
    (re.compile(rf"\b[A-Z]\w*Error\((?P<errno>-?\d+), '(?P<strerror>[^'\n]+)'(?:, (?P<file>{PY_STRING}))?\)"), _errno),
    # str(subprocess.TimeoutExpired): "Command '['gsettings', 'get', ...]' timed out after 10 seconds"
    (re.compile(r"Command '(?P<argv>\[[^\n]*?\])' timed out after (?P<s>\d+(?:\.\d+)?) seconds"),
     lambda m: _token("timeout", f"{' '.join(ast.literal_eval(m['argv']))} after {float(m['s']):g} s")),
    # str(http.client.IncompleteRead): "IncompleteRead(0 bytes read, 10 more expected)"
    (re.compile(r"IncompleteRead\(\d+ bytes read(?:, \d+ more expected)?\)"), lambda m: _token("response cut off")),
    # str(urllib.error.HTTPError): "HTTP Error 404: Not Found"
    (re.compile(rf"HTTP Error (?P<code>\d{{3}}): [A-Z][\w' -]*?{_END}"), lambda m: _token(f"HTTP {m['code']}")),
    # str(json.JSONDecodeError): "Expecting value: line 1 column 1 (char 0)"
    (re.compile(rf"(?:{'|'.join(map(re.escape, JSON_ERRORS))}): line \d+ column \d+ \(char \d+\)"),
     lambda m: _token("invalid JSON")),
    (re.compile(rf"{_START}unknown url type: (?P<scheme>[\w+.-]+){_END}"),
     lambda m: _token("unsupported URL scheme", m["scheme"])),
    (re.compile(rf"{_START}unknown format: (?P<format>\d+){_END}"), lambda m: _token("unsupported WAV format", m["format"])),
    (re.compile(rf"{_START}(?P<message>{'|'.join(map(re.escape, sorted(MESSAGE_CATEGORIES, key=len, reverse=True)))}){_END}"),
     lambda m: _token(MESSAGE_CATEGORIES[m["message"]])),
    # urllib's wrapper around a reason: "<urlopen error [Errno 111] Connection refused>"
    (re.compile(r"<urlopen error (?P<reason><library: [^<>]*>)>"), lambda m: m["reason"]),
]


def library_reasons(text: str) -> str:
    """Each library reason in the text replaced by its category; votype's own words stay as they are."""
    for pattern, replace_with in LIBRARY_FORMS:
        text = pattern.sub(replace_with, text)
    for before in REPLY_DATA_AFTER:
        text = _reply_data(text, before)
    return text


def _reply_data(text: str, before: str) -> str:
    """repr(reply) after `before` (a server's JSON reply as Python prints it) compared as data, not as its
    formatting: "{'n': [1, None]}" and '{"n": [1, null]}' are the same reply."""
    start = text.find(before)
    while start >= 0:
        at = start + len(before)
        end = _literal_end(text, at)
        data = _literal_json(text[at:end]) if end > at else None
        if data is not None:
            token = _token("reply data", data)
            text = text[:at] + token + text[end:]
            end = at + len(token)
        start = text.find(before, end)
    return text


_STRING = re.compile(PY_STRING)
_SCALAR = re.compile(rf"{PY_STRING}|None|True|False|null|true|false|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")


def _literal_end(text: str, at: int) -> int:
    """Where the Python or JSON literal starting at `at` ends (brackets matched, strings skipped); `at` if none."""
    if at >= len(text) or text[at] not in "{[(":
        found = _SCALAR.match(text, at)
        return found.end() if found else at
    depth, i = 0, at
    while i < len(text):
        char = text[i]
        if char in "'\"":
            found = _STRING.match(text, i)
            if not found:
                return at
            i = found.end()
            continue
        depth += char in "{[("
        depth -= char in "}])"
        i += 1
        if depth == 0:
            return i
    return at


def _literal_json(text: str) -> str | None:
    """The literal (Python or JSON) as canonical JSON; None if it is neither or holds no JSON value (bytes, a set)."""
    for parse in (ast.literal_eval, json.loads):
        try:
            return json.dumps(parse(text), ensure_ascii=False, sort_keys=True)
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            pass
    return None


def printable_socket(root: Path) -> str:
    return "@" + daemon_protocol.socket_name(root)[1:]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def wav_view(data: bytes, exact_audio: bool) -> dict:
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            params = [wav.getnchannels(), wav.getsampwidth(), wav.getframerate()]
            frames = wav.getnframes()
    except (wave.Error, EOFError) as exc:
        return {"not a WAV": str(exc), "sha256": sha(data)}
    if exact_audio:
        return {"wav": params, "frames": frames, "sha256": sha(data)}
    return {"wav": params, "frames": "some" if frames else 0}


def multipart_parts(content_type: str, body: bytes, exact_audio: bool) -> list[dict]:
    message = email.message_from_bytes(f"Content-Type: {content_type}\r\n\r\n".encode() + body,
                                       policy=email.policy.HTTP)
    parts = []
    for part in message.iter_parts():
        payload = part.get_payload(decode=True)
        filename = part.get_param("filename", header="content-disposition")
        parts.append({"name": part.get_param("name", header="content-disposition"), "filename": filename,
                      "content-type": None if part["Content-Type"] is None else str(part["Content-Type"]),
                      "value": wav_view(payload, exact_audio) if filename else payload.decode("utf-8", "replace")})
    return parts


def parse_csv_raw(text: str) -> list[tuple[list[str], str]]:
    """The records of CSV text as written: each field's raw text (quotes kept) and the record's line ending, so
    a different quoting or line ending shows, and the text joins back to exactly what it was."""
    records, fields, field_chars, quoted, i = [], [], [], False, 0
    while i < len(text):
        char = text[i]
        if quoted:
            field_chars.append(char)
            if char == '"':
                if text[i + 1:i + 2] == '"':
                    field_chars.append('"')
                    i += 1
                else:
                    quoted = False
        elif char == '"':
            quoted = True
            field_chars.append(char)
        elif char == ",":
            fields.append("".join(field_chars))
            field_chars = []
        elif char in "\r\n":
            end = "\r\n" if text[i:i + 2] == "\r\n" else char
            fields.append("".join(field_chars))
            records.append((fields, end))
            fields, field_chars = [], []
            i += len(end)
            continue
        else:
            field_chars.append(char)
        i += 1
    if fields or field_chars:
        fields.append("".join(field_chars))
        records.append((fields, ""))
    return records


def unquote(field_text: str) -> str:
    if len(field_text) >= 2 and field_text[0] == field_text[-1] == '"':
        return field_text[1:-1].replace('""', '"')
    return field_text


# --- inputs ----------------------------------------------------------------------------------------

def tone_samples(seconds: float, amplitude: int, hz: float = 440, rate: int = 16000) -> list[int]:
    return [int(amplitude * math.sin(2 * math.pi * hz * i / rate)) for i in range(int(seconds * rate))]


def write_samples(path: Path, samples, rate: int = 16000, channels: int = 1, width: int = 2) -> Path:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(bytes(samples) if width == 1 else array.array("h", samples).tobytes())
    return path


# --- comparison ------------------------------------------------------------------------------------

def differences(a, b, path: str = "") -> list[tuple[str, object, object]]:
    """Every leaf where the two observations differ: (path, value in a, value in b); MISSING where one has none."""
    if isinstance(a, dict) and isinstance(b, dict):
        found = []
        for key in sorted(set(a) | set(b), key=str):
            where = f"{path}.{key}" if path else str(key)
            found += differences(a.get(key, MISSING), b.get(key, MISSING), where) if key in a and key in b \
                else [(where, a.get(key, MISSING), b.get(key, MISSING))]
        return found
    if isinstance(a, list) and isinstance(b, list):
        found = []
        for i in range(max(len(a), len(b))):
            found += differences(a[i] if i < len(a) else MISSING, b[i] if i < len(b) else MISSING, f"{path}[{i}]")
        return found
    return [] if a == b and type(a) is type(b) else [(path, a, b)]


def count_leaves(value) -> int:
    if isinstance(value, dict):
        return sum(count_leaves(v) for v in value.values())
    if isinstance(value, list):
        return sum(count_leaves(v) for v in value)
    return 1


def _char(char: str, private: bool) -> str:
    category = unicodedata.category(char)
    return f"({category}, {len(char.encode())} UTF-8 bytes)" if private else f"U+{ord(char):04X} {char!r} ({category})"


def _show(value, private: bool) -> str:
    if private:
        if isinstance(value, str):
            return f"<text: {len(value)} chars, sha256 {sha(value.encode())[:12]}>"
        if isinstance(value, (dict, list)):
            return f"<{type(value).__name__} of {count_leaves(value)} values, sha256 {sha(json.dumps(value, sort_keys=True, ensure_ascii=False).encode())[:12]}>"
        return repr(value)
    text = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else repr(value)
    return text if len(text) <= 400 else text[:400] + f"... ({len(text)} chars)"


def _string_hint(a: str, b: str, private: bool) -> str:
    i = next((k for k, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    hint = f"first difference at char {i} of {len(a)} / {len(b)}: "
    hint += f"A {_char(a[i], private) if i < len(a) else 'ends'}, B {_char(b[i], private) if i < len(b) else 'ends'}"
    if not private and max(len(a), len(b)) > 120:
        hint += f"\n      A ...{a[max(0, i - 50):i + 70]!r}\n      B ...{b[max(0, i - 50):i + 70]!r}"
    return hint


def report(name: str, build_a: Build, build_b: Build, found: list, private: bool = False) -> str:
    """A readable report of the differences of one scenario (`private`: no text content, only lengths, hashes,
    positions and Unicode categories: for real Recordings' transcripts)."""
    lines = [f"scenario {name!r}: {len(found)} difference(s)", f"  {build_a}", f"  {build_b}"]
    for where, a, b in found:
        lines += [f"  {where}:", f"    A: {_show(a, private)}", f"    B: {_show(b, private)}"]
        if isinstance(a, str) and isinstance(b, str):
            lines.append("    " + _string_hint(a, b, private))
    return "\n".join(lines)


def check_witness(observation: dict, expect: dict, name: str) -> None:
    """The scenario did what it is for, on the reference build (a harness comparing two empty observations
    would report 0 differences for nothing): exit codes, request counts, notifications, typed texts, CSV rows,
    Kitty pastes, Recording files."""
    if "driver_error" in observation:
        raise AssertionError(f"{name}: the reference build could not be driven: {observation['driver_error']}")
    seen = {"exits": [run["exit"] for run in observation["runs"]],
            "requests": {name: len(requests) for name, requests in observation["requests"].items()},
            "notifications": len(observation["notifications"]),
            "typed": len(observation["extra"].get("typed", [])),
            "csv_rows": len(observation["root"].get("transcriptions.csv", {}).get("rows", [None])) - 1,
            "kitty_pastes": len(observation["extra"].get("kitty", {}).get("pastes", [])),
            "recordings": sum(1 for name in observation["root"] if name.startswith("recording_"))}
    wrong = {}
    for key, want in expect.items():
        got = {k: seen[key].get(k, 0) for k in want} if key == "requests" else seen[key]
        if not (want(got) if callable(want) else got == want):
            wrong[key] = (want.__doc__ if callable(want) else want, got)
    assert not wrong, f"{name}: the reference build did not do what the scenario is for (want, got): {wrong}"
