"""Real-service check of R7: the Phoneme service's IPA reaches the Polish request (1 Polish request).

One real Recording goes through votype's own pipeline (`pipeline.run`) with the real ASR services,
the real Phoneme service and the real Polishing endpoint, relayed by a local recording proxy so the
Polish request votype sent can be checked:
  phonemes       the Phoneme service answers IPA for the Recording (asked directly once, as the pipeline does)
  polish request its last user-message line is "Phonemes (IPA): " + exactly that IPA, and the system prompt
                 ends with the note of votype/resources/polish-phonemes.txt
  output         Polish succeeded (no failed step) and the final text holds no IPA letter
  key terms      informational: which of --key-term the final text holds (Polish output varies)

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

from tests.quota import is_quota_error
from tests.real import services
from tests.real.polish_contract import Checks, RecordingProxy
from votype import pipeline, polish, settings
from votype.asr import AsrService, transcribe
from votype.audio import trim_leading_clipping
from votype.config import ConfigRoot
from votype.http_client import ServiceError
from votype.reporting import Reporter

PHONEME_LINE = "Phonemes (IPA): "
IPA_LETTERS = set("ɐɑɒæɓʙβɔɕçɗɖðʤəɘɚɛɜɝɞɟʄɡɠɢʛɦɧħɥʜɨɪʝɭɬɫɮʟɱɯɰŋɳɲɴøɵɸθœɶʘɹɺɾɻʀʁɽʂʃʈʧʉʊʋⱱʌɣɤʍχʎʏʑʐʒʔʡʕʢǀǁǂǃˈˌːˑʼʴʰʱʲʷˠˤ˞")


def phonemes_of(recording: Path, url: str) -> str:
    service = AsrService(settings.SERVICE_NAMES[settings.PHONEME_SERVICE], url, services.PHONEME_MODEL)
    return transcribe(service, trim_leading_clipping(recording))


def run(checks: Checks, args: argparse.Namespace) -> None:
    try:
        ipa = phonemes_of(args.recording, args.phoneme_service)
    except ServiceError as exc:
        checks.check(False, "phonemes", f"Phoneme service failed: {exc.reason}")
        return
    checks.check(bool(ipa) and bool(set(ipa) & IPA_LETTERS), "phonemes", f"{len(ipa)} characters: {ipa[:80]}")
    proxy = RecordingProxy(args.polishing_endpoint)
    reported: list[str] = []
    try:
        with tempfile.TemporaryDirectory() as temp:
            root = ConfigRoot(Path(temp))
            user_settings = settings.Settings(
                primary_asr=args.primary_asr, secondary_asr=args.secondary_asr, secondary_asr_on=True,
                polishing_endpoint=proxy.endpoint, polish_enabled=True, polishing_model=args.polishing_model,
                api_key_file=str(args.api_key_file), phoneme_service=args.phoneme_service, phoneme_service_on=True)
            pipeline_settings = pipeline.settings_from(user_settings)
            reporter = Reporter(root.error_log, notify=lambda _summary, body: reported.append(body),
                                secrets=(pipeline_settings.polishing.api_key,))
            result = pipeline.run(args.recording, pipeline_settings, root, reporter=reporter)
    finally:
        proxy.close()
    if any(is_quota_error(message) for message in reported):
        checks.check(False, "polish request", f"stopped: Polish quota exhausted ({reported})")
        return
    if len(proxy.requests) != 1:
        checks.check(False, "polish request", f"{len(proxy.requests)} Polish requests (want 1); reported: {reported}")
        return
    system, user = (message["content"] for message in json.loads(proxy.requests[0])["messages"])
    last_line = user.split("\n")[-1]
    checks.check(last_line == PHONEME_LINE + ipa and system.endswith("\n\n" + polish.phoneme_note()),
                 "polish request", f"last line {last_line[:100]!r}; system prompt ends with the phoneme note: "
                 f"{system.endswith(polish.phoneme_note())}")
    leaked = sorted(set(result.final_text) & IPA_LETTERS)
    checks.check(not result.failures and result.final_text and not leaked, "output",
                 f"{result.final_text!r}; failed steps {list(result.failed_steps)}; IPA letters {leaked}")
    found = [term for term in args.key_term if term.lower() in result.final_text.lower()]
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
    args.recording = args.recording.expanduser()
    checks = Checks()
    run(checks, args)
    print(f"{'FAILED' if checks.failed else 'PASSED'}: {checks.failed} failed check(s)")
    return 1 if checks.failed else 0


if __name__ == "__main__":
    sys.exit(main())
