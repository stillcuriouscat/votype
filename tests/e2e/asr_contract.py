"""Real-service contract of the ASR services Votype relies on (no Polish call, no quota).

Votype types the primary ASR text as is for a Short Transcript, with Polish off and when Polish
fails, so that text must already be clean. These checks send real Recordings to the real ASR
services (default 127.0.0.1:8040 and :8050) and fail when a service change breaks that:
  - speech: the primary text has Chinese punctuation (SenseVoice use_itn, affb8f6 2026-03-18),
    no special tags such as <|zh|><|HAPPY|> (0135d6b 2026-03-14), and Arabic digits for the numbers
    spoken (inverse text normalisation);
  - a quiet room: the whole pipeline types nothing and reports nothing, although the secondary ASR
    service (Whisper) hallucinates text such as "謝謝觀看" on such Recordings. The Polishing endpoint
    is a closed port: any attempt to polish shows up as a reported failure.

Usage:  python3 tests/e2e/asr_contract.py [--fixtures local/fixtures/asr_contract]
The fixtures directory holds manifest.json and the Recordings it names (the user's own speech:
local/ is never committed). Prints one PASS/FAIL line per check; exits 1 if any check fails.
Run on the host by the pre-release check; standard library + the votype package only.
"""

import argparse
import json
import re
import socket
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from votype import config, pipeline  # noqa: E402 - after the sys.path entry for a source checkout
from votype.asr import AsrService, transcribe  # noqa: E402
from votype.config import ConfigRoot  # noqa: E402
from votype.http_client import ServiceError  # noqa: E402
from votype.polish import PolishingSettings  # noqa: E402
from votype.reporting import Reporter  # noqa: E402

DEFAULT_FIXTURES = REPO / "local" / "fixtures" / "asr_contract"
CHINESE_PUNCTUATION = re.compile(r"[，。？！、；：]")
SPECIAL_TAG = "<|"


def closed_port_url() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}/v1"


class Checks:
    def __init__(self) -> None:
        self.failed = 0

    def check(self, name: str, ok: bool, detail: str) -> None:
        self.failed += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}", flush=True)


def check_speech(checks: Checks, primary: AsrService, fixtures: Path, case: dict) -> None:
    name = Path(case["wav"]).stem
    try:
        text = transcribe(primary, (fixtures / case["wav"]).read_bytes())
    except ServiceError as exc:
        checks.check(f"speech_{name}_transcribed", False, str(exc))
        return
    checks.check(f"speech_{name}_has_chinese_punctuation", bool(CHINESE_PUNCTUATION.search(text)), text)
    checks.check(f"speech_{name}_has_no_special_tags", SPECIAL_TAG not in text, text)
    missing = [digits for digits in case["digits"] if digits not in text]
    checks.check(f"speech_{name}_numbers_in_arabic_digits", not missing, f"missing {missing} in {text}")


def check_quiet_room(checks: Checks, settings: pipeline.PipelineSettings, recording: Path) -> None:
    reported = []
    with tempfile.TemporaryDirectory(prefix="votype-asr-contract-") as tmp:
        root = ConfigRoot(Path(tmp))
        reporter = Reporter(root.error_log, notify=lambda _summary, body: reported.append(body))
        result = pipeline.run(recording, settings, root, reporter=reporter)
    checks.check(f"quiet_{recording.stem}_types_nothing_reports_nothing",
                 result.final_text == "" and not result.failures and not reported,
                 f"typed={result.final_text!r} transcript={result.transcript} reported={reported}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURES)
    parser.add_argument("--primary-asr", default="http://127.0.0.1:8040/v1")
    parser.add_argument("--secondary-asr", default="http://127.0.0.1:8050/v1")
    args = parser.parse_args()
    manifest = json.loads((args.fixtures / "manifest.json").read_text(encoding="utf-8"))
    primary = AsrService("primary ASR service", args.primary_asr, config.DEFAULT_PRIMARY_ASR_MODEL)
    secondary = AsrService("secondary ASR service", args.secondary_asr, config.DEFAULT_SECONDARY_ASR_MODEL)
    settings = pipeline.PipelineSettings(
        primary=primary, secondary=secondary,
        polishing=PolishingSettings(closed_port_url(), "no-polish-expected", "unused-key"),
        system_prompt="unused: no Polish request is expected")

    checks = Checks()
    for case in manifest["speech"]:
        check_speech(checks, primary, args.fixtures, case)
    for wav in manifest["quiet"]:
        check_quiet_room(checks, settings, args.fixtures / wav)
    print("ASR CONTRACT: PASS" if not checks.failed else f"ASR CONTRACT: FAIL ({checks.failed} checks)")
    return 1 if checks.failed else 0


if __name__ == "__main__":
    sys.exit(main())
