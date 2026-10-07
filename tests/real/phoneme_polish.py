"""Real-service check of R7: the Phoneme service's IPA reaches the Polish request (1 Polish request).

One real Recording goes through votype itself (`votype --root <tmp> transcribe`, the build VOTYPE_CMD
names) with the real ASR services, the real Phoneme service and the real Polishing endpoint; local
recording proxies in front of the Phoneme service and the Polishing endpoint keep what votype sent and
got back. Two runs, each on a new config root:
  probe run (no quota: a local Polishing endpoint answers "好")
    phonemes       the Phoneme service answers IPA for the Recording
  real run (real Polish, 1 request)
    polish request votype sent exactly one Polish request; its last user-message line is "Phonemes (IPA): "
                   + the IPA of this run's Phoneme replies, joined as votype joins pieces' texts, and the
                   system prompt ends with the note of votype/resources/polish-phonemes.txt
    output         the CSV row has no failed step, nothing was reported (errors.log, stderr), and the
                   polished text is not empty and holds no IPA letter
    key terms      informational: which of --key-term the polished text holds (Polish output varies)

Usage (host, repo root; the Docker sandbox has no network), for example with a Recording of the A/B test
where the phonemes helped ("XVFB" was heard as "XBFB"):
  python3 -m tests.real.phoneme_polish ~/.config/voice-input/recording_20260929_165452.wav --key-term Xvfb
Uses the Polishing endpoint quota: no retry, and a quota error (429, usage_limit_reached) fails the check.
Prints one PASS/FAIL line per check; exits 1 if any check fails.
"""

import argparse
import json
import sys
import tempfile
from pathlib import Path

from tests import settings_db
from tests.quota import is_quota_error
from tests.real import services
from tests.real.services import Checks, FixedTextPolish, RecordingProxy, Transcription

PHONEME_LINE = "Phonemes (IPA): "
IPA_LETTERS = set("ɐɑɒæɓʙβɔɕçɗɖðʤəɘɚɛɜɝɞɟʄɡɠɢʛɦɧħɥʜɨɪʝɭɬɫɮʟɱɯɰŋɳɲɴøɵɸθœɶʘɹɺɾɻʀʁɽʂʃʈʧʉʊʋⱱʌɣɤʍχʎʏʑʐʒʔʡʕʢǀǁǂǃˈˌːˑʼʴʰʱʲʷˠˤ˞")


def ipa_of(phonemes: RecordingProxy) -> tuple[str | None, str]:
    """(the IPA votype got from the Phoneme service, as it joins it; None if a request failed), detail."""
    if not phonemes.replies:
        return None, "no reply from the Phoneme service"
    if any(status != 200 for status in phonemes.statuses):
        return None, f"Phoneme service statuses {phonemes.statuses}: {phonemes.replies[-1][:200]!r}"
    try:
        return services.join_texts([str(json.loads(reply)["text"]) for reply in phonemes.replies]), ""
    except (ValueError, KeyError, TypeError) as exc:
        return None, f"unreadable Phoneme service reply ({exc}): {phonemes.replies[-1][:200]!r}"


def transcribe_with(args: argparse.Namespace, polishing_endpoint: str, api_key_file: Path,
                    phonemes: RecordingProxy) -> Transcription:
    with tempfile.TemporaryDirectory(prefix="votype-phoneme-") as tmp:
        root = Path(tmp)
        settings_db.write_rows(root, primary_asr=args.primary_asr, secondary_asr=args.secondary_asr,
                               secondary_asr_state=settings_db.ON, phoneme_service=phonemes.endpoint,
                               phoneme_service_state=settings_db.ON, polish=settings_db.ON,
                               polishing_endpoint=polishing_endpoint, polishing_model=args.polishing_model,
                               api_key_file=str(api_key_file))
        return services.transcribe(root, args.recording)


def probe(checks: Checks, args: argparse.Namespace) -> bool:
    """The Phoneme service answers IPA for the Recording (the Polishing endpoint is local: no quota)."""
    with tempfile.TemporaryDirectory(prefix="votype-phoneme-key-") as tmp, \
            RecordingProxy(args.phoneme_service) as phonemes, FixedTextPolish() as polishing:
        key_file = Path(tmp) / "api-key"
        key_file.write_text("unused-key\n")
        transcribe_with(args, polishing.endpoint, key_file, phonemes)
    ipa, why = ipa_of(phonemes)
    if ipa is None:
        checks.check(False, "phonemes", f"Phoneme service failed: {why}")
        return False
    checks.check(bool(ipa) and bool(set(ipa) & IPA_LETTERS), "phonemes", f"{len(ipa)} characters: {ipa[:80]}")
    return True


def run(checks: Checks, args: argparse.Namespace) -> None:
    if not probe(checks, args):
        return
    with RecordingProxy(args.phoneme_service) as phonemes, \
            RecordingProxy(args.polishing_endpoint, services.POLISH_RELAY_TIMEOUT_S) as polishing:
        result = transcribe_with(args, polishing.endpoint, args.api_key_file, phonemes)
    reported = result.errors + result.stderr
    if is_quota_error(reported):
        checks.check(False, "polish request", f"stopped: Polish quota exhausted ({reported.strip()[:200]})")
        return
    if len(polishing.requests) != 1:
        checks.check(False, "polish request",
                     f"{len(polishing.requests)} Polish requests (want 1); {result.failure() or 'nothing reported'}")
        return
    system, user = (message["content"] for message in json.loads(polishing.requests[0])["messages"])
    ipa, why = ipa_of(phonemes)
    last_line = user.split("\n")[-1]
    note = services.phoneme_note()
    checks.check(ipa is not None and last_line == PHONEME_LINE + ipa and system.endswith("\n\n" + note),
                 "polish request", f"last line {last_line[:100]!r}; this run's IPA {(ipa or why)[:100]!r}; "
                 f"system prompt ends with the phoneme note: {system.endswith(chr(10) * 2 + note)}")
    polished = result.row.get("polished", "")
    leaked = sorted(set(polished) & IPA_LETTERS)
    failure = result.failure()
    checks.check(not failure and bool(polished) and not leaked, "output",
                 f"{polished!r}; failed step {result.row.get('failed_step')!r}; IPA letters {leaked}"
                 f"{f'; {failure}' if failure else ''}")
    found = [term for term in args.key_term if term.lower() in polished.lower()]
    print(f"INFO  key terms: {found} of {args.key_term}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("recording", type=Path, help="WAV Recording (16 kHz mono)")
    parser.add_argument("--key-term", action="append", default=[], help="a term the final text should hold (info)")
    parser.add_argument("--primary-asr", default=services.PRIMARY_ASR_URL)
    parser.add_argument("--secondary-asr", default=services.SECONDARY_ASR_URL)
    parser.add_argument("--phoneme-service", default=services.PHONEME_SERVICE_URL)
    parser.add_argument("--polishing-endpoint", default=services.POLISHING_ENDPOINT)
    parser.add_argument("--polishing-model", default=services.POLISHING_MODEL)
    parser.add_argument("--api-key-file", type=Path, default=services.API_KEY_FILE)
    args = parser.parse_args(argv)
    args.recording = args.recording.expanduser().resolve()
    args.api_key_file = args.api_key_file.expanduser().resolve()
    checks = Checks()
    run(checks, args)
    print(f"{'FAILED' if checks.failed else 'PASSED'}: {checks.failed} failed check(s)")
    return 1 if checks.failed else 0


if __name__ == "__main__":
    sys.exit(main())
