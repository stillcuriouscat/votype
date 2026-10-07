"""Real-microphone E2E for a votype Candidate (ticket 09).

Everything real: speakers -> air -> microphone (pw-record), both ASR services, the Polishing
endpoint, xdotool/kitty typing. The typing target is a Kitty window on a private Xvfb display
with its own D-Bus session, so nothing touches the user's display or their notifications.
State is verified, not traces: text read back from the Kitty window, CSV rows, errors.log,
`votype status`, and the process table. The Candidate runs as extracted by scripts/run-candidate.sh
(tests/votype_cmd.candidate_argv). The user's Production must be the installed .deb's daemon under
systemd before the run, and it and its Settings and Training data must be unchanged after it.

Usage:  python3 -m tests.e2e.candidate_e2e dist/votype_<ver>_<arch>.deb local/fixtures/e2e_replay.json
Results: local/e2e-results/<timestamp>/ (contains the user's transcripts; never commit them).
"""

import csv
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from tests.gate.desktop_gate import PRODUCTION_STATUS_LINE
from tests.quota import is_quota_error
from tests.votype_cmd import candidate_argv

REPO = Path(__file__).resolve().parents[2]
DISPLAY = ":95"
UNUSED_PORT_URLS = {
    "secondary-asr": "http://127.0.0.1:8059/v1",
    "primary-asr": "http://127.0.0.1:8049/v1",
    "polishing-endpoint": "http://127.0.0.1:8319/v1",
}
REAL_URLS = {
    "primary-asr": "http://127.0.0.1:8040/v1",
    "secondary-asr": "http://127.0.0.1:8050/v1",
    "polishing-endpoint": "http://127.0.0.1:8317/v1",
}
IDLE_TIMEOUT_S = 120
TEST_KITTY_SOCKET_DIR = "/tmp"
PRODUCTION_ROOT = Path.home() / ".config/voice-input"
LEGACY_LAUNCHER = Path.home() / ".local/bin/voice-input"  # the old install, still on the host (bd knq)
INSTALLED_ROOT = Path("/")  # the installed .deb: /usr/bin/votype
ABSENT = "absent"
TRADITIONAL_SAMPLE = set("這個們還會對說時麼為們個進現發點樣經過還與應當實")


class QuotaExhausted(Exception):
    pass


@dataclass
class Env:
    deb: Path
    out: Path
    extracted: Path = Path()  # the Candidate .deb extracted by scripts/run-candidate.sh
    config: Path = Path()
    bus: str = ""
    procs: list = field(default_factory=list)
    kitty_socket: str = ""
    daemon: subprocess.Popen | None = None
    marker_n: int = 0
    cleanup_paths: list = field(default_factory=list)

    def child_env(self) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "DBUS_SESSION_BUS_ADDRESS")}
        # No accessibility bus: an at-spi bus started here would take over the user's
        # /run/user/<uid>/at-spi/bus_N socket and delete it on teardown.
        return {**env, "DISPLAY": DISPLAY, "DBUS_SESSION_BUS_ADDRESS": self.bus,
                "NO_AT_BRIDGE": "1", "GTK_A11Y": "none"}


def run(cmd, env=None, check=True, timeout=60) -> subprocess.CompletedProcess:
    return subprocess.run([str(c) for c in cmd], env=env, capture_output=True, text=True,
                          check=check, timeout=timeout)


# --- setup / teardown ------------------------------------------------------------------------

def pre_checks() -> None:
    for name in ("primary-asr", "secondary-asr"):
        health = REAL_URLS[name].rsplit("/v1", 1)[0] + "/health"
        code = run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "-m", "5", health], check=False).stdout
        if code != "200":
            sys.exit(f"pre-check: {name} health {code}")
    source = run(["pactl", "get-default-source"]).stdout.strip()
    if run(["pactl", "get-source-mute", source]).stdout.strip() != "Mute: no":
        sys.exit("pre-check: microphone is muted")
    if run(["pgrep", "-x", "Xvfb"], check=False).stdout.strip():
        for line in run(["pgrep", "-a", "Xvfb"]).stdout.splitlines():
            if f" {DISPLAY} " in f" {line} ":
                sys.exit(f"pre-check: display {DISPLAY} already in use: {line}")


def first_lines(argv: list, count: int = 2) -> list[str] | str:
    """The first lines a command prints, or "absent" when the program does not exist."""
    try:
        return run(argv, check=False).stdout.strip().splitlines()[:count]
    except FileNotFoundError:
        return ABSENT


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ABSENT


def line_count(path: Path) -> int | str:
    if not path.is_file():
        return ABSENT
    with open(path, encoding="utf-8") as f:
        return sum(1 for _ in f)


def cgroup_leaf(pid: str) -> str:
    """The last path segment of the process's cgroup ("votype.service" under systemd), or "absent"."""
    try:
        lines = Path(f"/proc/{int(pid)}/cgroup").read_text().splitlines()
    except (OSError, ValueError):
        return ABSENT
    return lines[-1].rsplit("/", 1)[-1] if lines else ""


def production_snapshot() -> dict:
    """What the user's Production looks like: the .deb's daemon (status, systemd MainPID and cgroup), its
    Settings and Training data, and the legacy install (bd knq), which may be gone ("absent")."""
    try:
        main_pid = run(["systemctl", "--user", "show", "-p", "MainPID", "--value", "votype"], check=False).stdout.strip()
    except FileNotFoundError:
        main_pid = ABSENT
    return {"daemon_pids": run(["pgrep", "-f", "voice_input.py _daemon"], check=False).stdout.split(),
            "status": first_lines([LEGACY_LAUNCHER, "status"]),
            "deb_status": first_lines(candidate_argv(INSTALLED_ROOT, "status")),
            "main_pid": main_pid, "cgroup": cgroup_leaf(main_pid),
            "settings_sha256": file_digest(PRODUCTION_ROOT / "settings.db"),
            "csv_lines": line_count(PRODUCTION_ROOT / "transcriptions.csv")}


def production_problems(snapshot: dict) -> list[str]:
    """Why SNAPSHOT is not a running Production daemon managed by systemd (then nothing it shows is a
    useful "before" state)."""
    status = snapshot["deb_status"]
    first = status[0] if isinstance(status, list) and status else ""
    problems = []
    if PRODUCTION_STATUS_LINE.match(first) is None:
        problems.append(f"`/usr/bin/votype status` first line is {first!r}, not the Production root")
    if snapshot["main_pid"] in ("", "0", ABSENT):
        problems.append(f"systemd runs no votype daemon (MainPID {snapshot['main_pid']!r})")
    if snapshot["cgroup"] != "votype.service":
        problems.append(f"the daemon's cgroup ends in {snapshot['cgroup']!r}, not votype.service")
    return problems


def setup(env: Env) -> None:
    candidate_dir = env.out / "candidate"
    result = run([REPO / "scripts/run-candidate.sh", env.deb], env={**os.environ, "VOTYPE_CANDIDATE_DIR": str(candidate_dir)})
    match = re.search(r"root=(\S+) config=(\S+)", result.stderr)
    env.extracted = Path(match.group(1))
    env.config = Path(match.group(2))

    env.procs.append(subprocess.Popen(["Xvfb", DISPLAY, "-screen", "0", "1280x800x24"],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    time.sleep(1)
    bus = run(["dbus-daemon", "--session", "--fork", "--print-address=1", "--print-pid=1"]).stdout.split()
    env.bus, bus_pid = bus[0], int(bus[1])
    env.procs.append(bus_pid)
    log = open(env.out / "desktop.log", "w")
    env.procs.append(subprocess.Popen(["metacity", "--replace"], env=env.child_env(), stdout=log, stderr=log))
    time.sleep(1)
    # Never under /tmp/kitty-socket*: the legacy Production daemon types into the first such
    # socket in sort order, so a test kitty there steals the user's dictation (2026-10-02).
    kitty = subprocess.Popen(["kitty", "--title", "e2e-target", "-o", "confirm_os_window_close=0",
                              "-o", "allow_remote_control=yes",
                              "-o", f"listen_on=unix:{TEST_KITTY_SOCKET_DIR}/votype-e2e-kitty-{{kitty_pid}}", "cat"],
                             env=env.child_env(), stdout=log, stderr=log)
    env.procs.append(kitty)
    socket_path = Path(f"{TEST_KITTY_SOCKET_DIR}/votype-e2e-kitty-{kitty.pid}")
    env.kitty_socket = f"unix:{socket_path}"
    env.cleanup_paths.append(socket_path)
    for _ in range(40):
        if socket_path.is_socket():
            break
        time.sleep(0.25)
    active = ""
    for _ in range(40):  # Kitty can take seconds to map and focus its window after the socket appears
        active = run(["xdotool", "getactivewindow", "getwindowname"], env=env.child_env(), check=False).stdout.strip()
        if active == "e2e-target":
            break
        time.sleep(0.25)
    if active != "e2e-target":
        sys.exit(f"setup: focused window on {DISPLAY} is {active!r}")
    start_daemon(env)


def start_daemon(env: Env) -> None:
    env.daemon = subprocess.Popen(candidate_argv(env.extracted, "--root", env.config, "daemon", "--no-tray"),
                                  env=env.child_env(),
                                  stdout=open(env.out / "daemon.log", "a"), stderr=subprocess.STDOUT)
    for _ in range(40):
        if status(env) == "idle":
            return
        time.sleep(0.25)
    sys.exit("setup: candidate daemon did not become idle")


def teardown(env: Env) -> None:
    if env.daemon and env.daemon.poll() is None:
        env.daemon.terminate()
        env.daemon.wait(10)
    for proc in reversed(env.procs):
        if isinstance(proc, int):
            os.kill(proc, signal.SIGTERM)
        elif proc.poll() is None:
            proc.terminate()
    time.sleep(0.5)
    for path in env.cleanup_paths:
        path.unlink(missing_ok=True)


def foreign_kitty_sockets() -> list[str]:
    """/tmp/kitty-socket* not owned by a kitty on the user's display: each one hijacks Production typing."""
    foreign = []
    for path in Path("/tmp").glob("kitty-socket*"):
        pid = path.name.rsplit("-", 1)[-1]
        try:
            environ = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        except OSError:
            foreign.append(f"{path} (no process)")
            continue
        if b"DISPLAY=:1" not in environ:
            foreign.append(str(path))
    return foreign


# --- driving + reading state ------------------------------------------------------------------

def votype(env: Env, *args, check=True) -> subprocess.CompletedProcess:
    return run(candidate_argv(env.extracted, "--root", env.config, *args), env=env.child_env(), check=check)


def status(env: Env) -> str:
    out = votype(env, "status", check=False).stdout
    match = re.search(r"^Daemon: (\S+)", out, re.M)
    return match.group(1) if match else "not-running"


def kitty_text(env: Env) -> str:
    return run(["kitty", "@", "--to", env.kitty_socket, "get-text", "--extent", "all"]).stdout


def new_marker(env: Env) -> str:
    env.marker_n += 1
    marker = f"<<E2E-{env.marker_n:03d}>>"
    run(["kitty", "@", "--to", env.kitty_socket, "send-text", "--", f"\n{marker}\n"])
    time.sleep(0.3)
    return marker


def typed_since(env: Env, marker: str) -> str:
    text = kitty_text(env)
    after = text.rsplit(marker, 1)[-1] if marker in text else ""
    return "".join(after.split("\n")).strip()


def csv_rows(env: Env) -> list[dict]:
    path = env.config / "transcriptions.csv"
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def error_log(env: Env) -> str:
    path = env.config / "errors.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def recorder_children() -> list[str]:
    return [line for line in run(["pgrep", "-a", "pw-record"], check=False).stdout.splitlines()]


def wait_status(env: Env, wanted: str, timeout_s: float) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if status(env) == wanted:
            return True
        time.sleep(0.2)
    return False


def utterance(env: Env, wav: str | None) -> dict:
    """One real Recording: toggle, play through the speakers, toggle, wait, read the window."""
    marker = new_marker(env)
    rows_before, errors_before = len(csv_rows(env)), len(error_log(env))
    votype(env, "toggle")
    if not wait_status(env, "recording", 10):
        return {"ok": False, "why": "never reached recording"}
    time.sleep(0.4)
    if wav:
        run(["paplay", wav], timeout=120)
    time.sleep(0.8)
    stopped = time.time()
    votype(env, "toggle")
    idle = wait_status(env, "idle", IDLE_TIMEOUT_S)
    latency = time.time() - stopped
    time.sleep(0.5)
    new_errors = error_log(env)[errors_before:]
    if is_quota_error(new_errors):
        raise QuotaExhausted(new_errors)
    rows = csv_rows(env)
    return {"ok": idle, "typed": typed_since(env, marker), "latency_s": round(latency, 2),
            "row": rows[-1] if len(rows) > rows_before else None, "errors": new_errors.strip()}


# --- scoring ------------------------------------------------------------------------------------

def _norm(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", text.lower())


def cer(ref: str, out: str) -> float:
    a, b = _norm(ref), _norm(out)
    if not a:
        return 0.0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1] / len(a)


def english_terms(ref: str) -> list[str]:
    return re.findall(r"[A-Za-z][A-Za-z0-9.+\-]*", ref)


# --- scenarios ----------------------------------------------------------------------------------

def scenario_replay(env: Env, items: list[dict], results: dict) -> None:
    rows = []
    for item in items:
        r = utterance(env, item["wav"])
        out = r.get("typed", "")
        terms = item["key_terms"] or english_terms(item["ref"])
        hit = sum(1 for t in terms if t.lower() in out.lower())
        rows.append({"wav": Path(item["wav"]).name, "ref": item["ref"], "out": out, "ok": r["ok"] and bool(out),
                     "cer": round(cer(item["ref"], out), 3) if item["ref"] else None,
                     "terms": len(terms), "term_hits": hit, "key_terms": bool(item["key_terms"]),
                     "latency_s": r["latency_s"], "errors": r["errors"]})
        print(f"  {rows[-1]['wav']}: ok={rows[-1]['ok']} cer={rows[-1]['cer']} {r['latency_s']}s", flush=True)
    json.dump(rows, open(env.out / "replay.json", "w"), ensure_ascii=False, indent=1)
    typed_all = all(r["ok"] for r in rows)
    key = [r for r in rows if r["key_terms"]]
    key_rate = sum(r["term_hits"] for r in key) / max(1, sum(r["terms"] for r in key))
    cers = [r["cer"] for r in rows if r["cer"] is not None]
    results["replay_every_recording_typed"] = (typed_all, f"{sum(r['ok'] for r in rows)}/{len(rows)}")
    results["replay_key_terms_80pct"] = (key_rate >= 0.8, f"{key_rate:.0%}")
    results["replay_mean_cer_info"] = (True, f"{sum(cers) / max(1, len(cers)):.1%} (info)")
    results["replay_no_errors"] = (not any(r["errors"] for r in rows), f"{sum(bool(r['errors']) for r in rows)} with errors")


def scenario_failures(env: Env, sample: str, results: dict) -> None:
    def broken(key: str) -> dict:
        votype(env, "settings", "set", key, UNUSED_PORT_URLS[key])
        try:
            return utterance(env, sample)
        finally:
            votype(env, "settings", "set", key, REAL_URLS[key])

    r = broken("secondary-asr")
    results["secondary_down_types_polished_primary"] = (
        bool(r["typed"]) and "secondary ASR service failed" in r["errors"] and r["row"]["failed_step"] == "secondary_asr",
        r["errors"][:120])
    r = broken("primary-asr")
    results["primary_down_types_nothing"] = (
        r["typed"] == "" and "primary ASR service failed" in r["errors"], r["errors"][:120])
    r = broken("polishing-endpoint")
    results["polish_down_types_primary_raw"] = (
        bool(r["typed"]) and "Polishing endpoint failed" in r["errors"] and r["row"]["primary_asr"].strip() != "",
        r["errors"][:120])
    r = utterance(env, sample)
    results["recovers_after_failures"] = (bool(r["typed"]) and not r["errors"], r["typed"][:60])


def scenario_polish_off(env: Env, sample: str, results: dict) -> None:
    votype(env, "settings", "set", "polish", "off")
    try:
        votype(env, "settings", "set", "single-asr", "secondary-asr")
        r = utterance(env, sample)
        simplified = not (set(r["typed"]) & TRADITIONAL_SAMPLE)
        results["polish_off_whisper_simplified"] = (
            bool(r["typed"]) and simplified and r["row"]["polish"] == "off" and r["row"]["asr_model"] == "small",
            r["typed"][:60])
        votype(env, "settings", "set", "single-asr", "primary-asr")
        r = utterance(env, sample)
        results["polish_off_sensevoice"] = (
            bool(r["typed"]) and r["row"]["polish"] == "off" and r["row"]["asr_model"] == "sensevoice-small",
            r["typed"][:60])
    finally:
        votype(env, "settings", "set", "polish", "on")
        votype(env, "settings", "set", "single-asr", "primary-asr")
    r = utterance(env, sample)
    results["polish_on_again_both_asr"] = (bool(r["typed"]) and r["row"]["secondary_asr"].strip() != "", r["typed"][:60])


def scenario_model_switch(env: Env, sample: str, results: dict) -> None:
    default = votype(env, "settings", "show").stdout
    model = re.search(r"polishing-model\s*=\s*(\S+)", default).group(1)
    votype(env, "settings", "set", "polishing-model", "gpt-5.6-luna")
    try:
        r = utterance(env, sample)
        results["model_switch_recorded_in_csv"] = (r["row"] and r["row"]["post_processor"] == "gpt-5.6-luna",
                                                   r["row"]["post_processor"] if r["row"] else "no row")
    finally:
        votype(env, "settings", "set", "polishing-model", model)


def scenario_edges(env: Env, sample: str, results: dict) -> None:
    r = utterance(env, None)  # silence
    results["silence_types_nothing_no_error"] = (r["typed"] == "" and not r["errors"] and r["ok"], r["errors"][:80])
    for _ in range(6):  # rapid toggles
        votype(env, "toggle", check=False)
        time.sleep(0.15)
    if status(env) == "recording":
        votype(env, "toggle", check=False)
    settled = wait_status(env, "idle", IDLE_TIMEOUT_S)
    time.sleep(1)
    results["rapid_toggles_settle_idle_no_orphans"] = (settled and not recorder_children(), str(recorder_children()))

    votype(env, "toggle")
    wait_status(env, "recording", 10)
    env.daemon.send_signal(signal.SIGKILL)
    env.daemon.wait(10)
    time.sleep(1)
    orphans = recorder_children()
    start_daemon(env)
    r = utterance(env, sample)
    results["kill9_mid_recording_no_orphan_and_restart_works"] = (not orphans and bool(r["typed"]), str(orphans))
    second = run(candidate_argv(env.extracted, "--root", env.config, "daemon", "--no-tray"), env=env.child_env(),
                 check=False, timeout=15)
    results["second_daemon_refused"] = (second.returncode != 0, second.stderr.strip()[:80])


def main() -> int:
    deb, replay_file = Path(sys.argv[1]).resolve(), Path(sys.argv[2])
    items = json.load(open(replay_file))
    smoke = "--smoke" in sys.argv[3:]  # the release smoke test: one real Recording, no other scenarios
    out = REPO / "local/e2e-results" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True)
    pre_checks()
    if foreign_kitty_sockets():
        sys.exit(f"pre-check: foreign kitty sockets would steal Production typing: {foreign_kitty_sockets()}")
    prod_before = production_snapshot()
    if production_problems(prod_before):
        sys.exit(f"pre-check: Production is not running as installed: {production_problems(prod_before)}")
    env = Env(deb=deb, out=out)
    results: dict = {}
    sample = next(i["wav"] for i in items if "153430" in i["wav"])
    try:
        setup(env)
        print("one real Recording (1 Polish request)", flush=True)
        probe = utterance(env, sample)
        json.dump(probe, open(out / "smoke.json", "w"), ensure_ascii=False, indent=1)
        results["recording_typed_into_window"] = (bool(probe["typed"]), probe.get("typed", "")[:80])
        results["training_data_row_written"] = (probe.get("row") is not None, str(bool(probe.get("row"))))
        results["no_failure_reported"] = (not probe.get("errors"), probe.get("errors", "")[:80])
        results["daemon_back_to_idle_no_orphan_recorder"] = (
            status(env) == "idle" and not recorder_children(), str(recorder_children()))
        if not probe["typed"]:
            raise RuntimeError(f"smoke recording failed: {probe}")
        if not smoke:
            print("replay", flush=True)
            scenario_replay(env, items, results)
        for name, fn in () if smoke else (("failures", scenario_failures), ("polish off", scenario_polish_off),
                         ("model switch", scenario_model_switch), ("edges", scenario_edges)):
            print(name, flush=True)
            fn(env, sample, results)
    except QuotaExhausted as exc:
        results["quota"] = (False, f"stopped at first quota error: {str(exc)[:200]}")
    finally:
        teardown(env)
    prod_after = production_snapshot()
    results["no_foreign_kitty_socket_left"] = (not foreign_kitty_sockets(), str(foreign_kitty_sockets()))
    results["production_untouched"] = (prod_before == prod_after, f"{prod_before} -> {prod_after}")

    features = {"project": "votype", "last_run": datetime.now().isoformat(timespec="seconds"),
                "candidate": deb.name,
                "features": [{"id": k, "layer": "L1", "passes": bool(v[0]), "detail": v[1], "blocking": True}
                             for k, v in results.items()]}
    json.dump(features, open(out / "e2e_features.json", "w"), ensure_ascii=False, indent=1)
    for f in features["features"]:
        print(f"{'PASS' if f['passes'] else 'FAIL'}  {f['id']}: {f['detail']}")
    print(f"results: {out}")
    return 0 if all(f["passes"] for f in features["features"]) else 1


if __name__ == "__main__":
    sys.exit(main())
