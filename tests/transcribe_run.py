"""`votype --root R transcribe WAV [flags]` as a process in a RealSession, for black-box tests of the pipeline.

    rows = settings_db.all_on_rows(primary.base_url, secondary.base_url, polishing.base_url, key_file)
    result = run_transcribe(real_desktop, root, wav, rows=rows,
                            flags=service_flags(primary, secondary, polishing, key_file))
    assert result.stdout == "text\n"
    assert real_desktop.notifications_before_barrier() == [] and not (root / "errors.log").exists()

The settings rows are written to <root>/settings.db first (tests/settings_db.py), then votype runs with the
session's environment: its real notify-send reaches the session's notification server. stdout and stderr
are UTF-8 text; a crash (tests/votype_cmd.py) fails the test.
"""

import csv
import shutil
import subprocess
from pathlib import Path

from tests import settings_db, votype_cmd
from tests.real_session import RealSession

CSV_NAME = "transcriptions.csv"
ERRORS_LOG = "errors.log"


def service_flags(primary, secondary, polishing, api_key_file: Path | str, model: str = "test-model") -> list[str]:
    """The flags naming the three fake services (FakeService) for one run."""
    return ["--primary-asr", primary.base_url, "--secondary-asr", secondary.base_url,
            "--polishing-endpoint", polishing.base_url, "--polishing-model", model,
            "--api-key-file", str(api_key_file)]


def run_transcribe(session: RealSession | None, root: Path, recording: Path | str, *, rows: dict | None = None,
                   flags: list[str] = (), timeout: float = votype_cmd.DEFAULT_TIMEOUT_S
                   ) -> subprocess.CompletedProcess:
    """Write `rows` (all settings, as votype's save writes them) unless None, then run transcribe to its end.

    With a session, votype runs in it and its notify-send must be a real one on the session's PATH.
    """
    if rows is not None:
        settings_db.write_rows(Path(root), rows)
    env = None
    if session is not None:
        env = session.env
        assert shutil.which("notify-send", path=env.get("PATH")), "no notify-send on the session's PATH"
    return votype_cmd.run("--root", root, "transcribe", recording, *flags, env=env, timeout=timeout)


def csv_records(root: Path) -> list[dict]:
    """The rows of <root>/transcriptions.csv as dicts (csv.DictReader); [] before votype wrote it."""
    path = Path(root) / CSV_NAME
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def csv_rows(root: Path) -> list[list[str]]:
    """Every line of <root>/transcriptions.csv, the header included (csv.reader)."""
    with open(Path(root) / CSV_NAME, newline="", encoding="utf-8") as f:
        return list(csv.reader(f))
