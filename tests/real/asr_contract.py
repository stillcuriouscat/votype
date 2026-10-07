"""Real-service contract of the ASR services Votype relies on (no Polish call, no quota).

Votype types the primary ASR text as is for a Short Transcript, with Polish off and when Polish
fails, so that text must already be clean. These checks send real Recordings to the real ASR
services (default 127.0.0.1:8040 and :8050) through votype itself (`votype --root <tmp> transcribe`,
the build VOTYPE_CMD names) and fail when a service change breaks that:
  - speech: the primary text has Chinese punctuation (SenseVoice use_itn, affb8f6 2026-03-18),
    no special tags such as <|zh|><|HAPPY|> (0135d6b 2026-03-14), and Arabic digits for the numbers
    spoken (inverse text normalisation). Polish is off; the text is what the primary ASR service
    answered, read from a recording proxy in front of it;
  - a quiet room: votype types nothing and reports nothing, although the secondary ASR service
    (Whisper) hallucinates text such as "謝謝觀看" on such Recordings. The Polishing endpoint is a
    closed port: any attempt to polish shows up as a reported failure.

Usage (host, repo root; the Docker sandbox has no network):
  python3 -m tests.real.asr_contract [--fixtures local/fixtures/asr_contract]
The fixtures directory holds manifest.json and the Recordings it names (the user's own speech:
local/ is never committed). Prints one PASS/FAIL line per check; exits 1 if any check fails.
Run on the host by scripts/pre-release-check; standard library only. votype runs without the
user's display and session bus (tests/real/services.host_env): nothing reaches the desktop.
"""

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

from tests import settings_db
from tests.real import services
from tests.real.services import Checks, RecordingProxy

DEFAULT_FIXTURES = Path(__file__).resolve().parents[2] / "local" / "fixtures" / "asr_contract"
CHINESE_PUNCTUATION = re.compile(r"[，。？！、；：]")
SPECIAL_TAG = "<|"


def check_speech(checks: Checks, primary_url: str, fixtures: Path, case: dict) -> None:
    name = Path(case["wav"]).stem
    with tempfile.TemporaryDirectory(prefix="votype-asr-contract-") as tmp, RecordingProxy(primary_url) as proxy:
        root = Path(tmp)
        settings_db.write_rows(root, primary_asr=proxy.endpoint, polish=settings_db.OFF,
                               single_asr=settings_db.PRIMARY_ASR, secondary_asr_state=settings_db.OFF,
                               phoneme_service_state=settings_db.OFF)
        run = services.transcribe(root, fixtures / case["wav"])
        texts = proxy.ok_texts()
    text = services.join_texts(texts)
    failure = run.failure()
    if run.returncode != 0:
        failure = f"exit code {run.returncode}; {failure}"
    if not texts:
        failure = f"no 200 reply from the primary ASR service (statuses {proxy.statuses}); {failure}"
    if failure:
        checks.check(False, f"speech_{name}_transcribed", failure)
        return
    checks.check(bool(CHINESE_PUNCTUATION.search(text)), f"speech_{name}_has_chinese_punctuation", text)
    checks.check(SPECIAL_TAG not in text, f"speech_{name}_has_no_special_tags", text)
    missing = [digits for digits in case["digits"] if digits not in text]
    checks.check(not missing, f"speech_{name}_numbers_in_arabic_digits", f"missing {missing} in {text}")


def check_quiet_room(checks: Checks, primary_url: str, secondary_url: str, recording: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="votype-asr-contract-") as tmp, \
            RecordingProxy(primary_url) as primary, RecordingProxy(secondary_url) as secondary:
        root = Path(tmp)
        key_file = root / "api-key"
        key_file.write_text("unused-key\n")
        settings_db.write_rows(root, primary_asr=primary.endpoint, secondary_asr=secondary.endpoint,
                               secondary_asr_state=settings_db.ON, phoneme_service_state=settings_db.OFF,
                               polish=settings_db.ON, polishing_endpoint=services.free_port_url(),
                               polishing_model="no-polish-expected", api_key_file=str(key_file))
        run = services.transcribe(root, recording)  # exits 1 when there is no output: not checked
        asked = (len(primary.requests), len(secondary.requests))
    ok = (len(run.rows) == 1 and run.row.get("polished") == "" and run.stdout.strip() == "" and run.stderr == ""
          and not run.errors and run.crash is None and min(asked) >= 1)
    checks.check(ok, f"quiet_{recording.stem}_types_nothing_reports_nothing",
                 f"rows {len(run.rows)} polished={run.row.get('polished')!r} primary={run.row.get('primary_asr')!r} "
                 f"secondary={run.row.get('secondary_asr')!r} stdout={run.stdout.strip()!r} "
                 f"stderr={run.stderr.strip()[:200]!r} errors.log={run.errors.strip()[:200]!r} crash={run.crash} "
                 f"requests (primary, secondary)={asked}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURES)
    parser.add_argument("--primary-asr", default=services.PRIMARY_ASR_URL)
    parser.add_argument("--secondary-asr", default=services.SECONDARY_ASR_URL)
    args = parser.parse_args(argv)
    manifest = json.loads((args.fixtures / "manifest.json").read_text(encoding="utf-8"))
    checks = Checks()
    for case in manifest["speech"]:
        check_speech(checks, args.primary_asr, args.fixtures, case)
    for wav in manifest["quiet"]:
        check_quiet_room(checks, args.primary_asr, args.secondary_asr, args.fixtures / wav)
    print("ASR CONTRACT: PASS" if not checks.failed else f"ASR CONTRACT: FAIL ({checks.failed} checks)")
    return 1 if checks.failed else 0


if __name__ == "__main__":
    sys.exit(main())
