"""R1 against the REAL ASR services: long Recordings are transcribed completely and in order.

The regression test the 2026-10-02 rewrite lost (old tests/test_long_audio_regression.py), now run
through votype itself (`votype --root <tmp> transcribe`, the build VOTYPE_CMD names): it trims and
cuts the Recording (pieces of up to 290 s, as long as the services take), sends every piece to the
real primary (SenseVoice, :8040) and secondary (Whisper, :8050) service, with retries, and joins the
texts; the texts are read from the new transcriptions.csv row. A local endpoint answers Polish ("好"),
so no Polish quota is used unless --polish is given. Recording proxies in front of the ASR services
count the requests.

Cases:
  37s, 187s   the real Recordings of the 2026-03-14 bug; each service must return >= 30 / >= 500
              characters (the old tests' thresholds; the bug gave 3 characters / one sentence).
  5/30/60min  real Recordings from the Production config root (read only) joined back to back. Each
              source clip is first transcribed alone (one votype run per clip); its text is the clip's
              order marker. The long text must contain every clip's text, in order (see check_order). For
              the secondary (Whisper, -l zh) only clips of Chinese speech are markers: on English
              speech it invents a different Chinese text on every run, though the audio is there; it
              may miss up to 3% of the markers (see MAX_MISSING_SHARE), the primary none.
  --polish [M] additionally, on the assembled M-minute Recording (default 5; assemble it first with
              --minutes M), three votype runs, each on a new config root:
              (a) real Polishing endpoint: ONE Polish request for the whole Transcript, nothing reported,
                  output not cut off (see MIN_POLISH_RATIO); a quota error fails the check;
              (b) an endpoint that never answers, default timeouts: votype gives up after exactly the
                  long-text timeout LONG_POLISH_BASE_S + LONG_POLISH_S_PER_CHAR per primary character
                  (about 100 s for 5 minutes; no quota);
              (c) the same with short timeout settings stored: the long-text timeout comes from the stored
                  long-polish-base-s and long-polish-s-per-char, not from polish-timeout-s (no quota).

Usage (host, repo root; the Docker sandbox has no network):
  python3 -m tests.real.long_recordings [--minutes 5 30 60] [--fixtures local/fixtures/long] [--polish [M]]
Exit status 0 when every check passes. Nothing is written outside --cache (assembled Recordings and
per-clip texts; they hold the user's speech, never commit them) and temporary config roots.
"""

import argparse
import difflib
import json
import re
import sys
import tempfile
import wave
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from tests import settings_db, votype_cmd
from tests.opencc_t2s import to_simplified
from tests.quota import is_quota_error
from tests.real import services
from tests.real.services import BlackHoleEndpoint, Checks, FixedTextPolish, RecordingProxy, Transcription

REPO = Path(__file__).resolve().parents[2]
PRODUCTION_ROOT = Path.home() / ".config" / "voice-input"
DEFAULT_CACHE = Path.home() / ".cache" / "votype-tests" / "long-recordings"
FIXTURES = {"37s": ("long_speech_37s.wav", 30), "187s": ("long_speech_187s_truncated.wav", 500)}
PRIMARY, SECONDARY = "primary ASR service", "secondary ASR service"
SERVICES = (PRIMARY, SECONDARY)
CSV_COLUMN = {PRIMARY: "primary_asr", SECONDARY: "secondary_asr"}
FAILED_STEPS = {PRIMARY: {"primary_asr", "primary_asr_pieces"}, SECONDARY: {"secondary_asr"}}
CLIP_MIN_S, CLIP_MAX_S = 5.0, 60.0  # source clips: real dictation, each well inside one piece
MARKER_MIN_CHARS = 10  # a clip whose own text is shorter cannot serve as an order marker
ANCHOR_CHARS = 4  # only a match this long moves the walk on: "这个" occurs in every clip
DIAGONAL_SLACK_CHARS = 30  # how far a clip's matches may drift from its main alignment
WINDOW_SLACK_CHARS = 200  # text the long Recording may hold beyond a clip's own text (context, a cut)
CLIP_FOUND_RECALL = 0.5  # a clip counts as present when half of its own text is found in place
MIN_TOTAL_RECALL = 0.85  # of all clips' characters, found in order
# Missing markers allowed per service. Whisper (-l zh) can loop on invented text after English speech
# and drop the next clip even without any cut (measured 2026-10-05: an English clip followed by a
# Chinese one, sent whole); the primary text, which is typed when Polish fails, must miss nothing.
MAX_MISSING_SHARE = (0.0, 0.03)
CHINESE_SHARE = 0.5  # Whisper runs with -l zh: on English speech it invents a different Chinese text each run
# Polish removes filler words and repetitions, as the Legacy version's prompts said ("删口头禅…和重复",
# "短语级回读去重"; kept in votype/resources/polish-system.txt). On the 60 minute Transcript it returned
# 0.81-0.85 of the primary length (2026-10-05), every passage still present; completeness is this
# ratio, not character recall. Far less means text was dropped or cut off.
MIN_POLISH_RATIO, MAX_POLISH_RATIO = 0.7, 1.3
# The long-text Polish timeout's defaults (R9 settings long-polish-base-s and long-polish-s-per-char).
LONG_POLISH_BASE_S, LONG_POLISH_S_PER_CHAR = 60, 0.03
# (c): short values stored in settings.db; the normal timeout differs, so using it instead shows.
STORED_TIMEOUTS = {"polish-timeout-s": "5", "long-polish-base-s": "1", "long-polish-s-per-char": "0.001"}
STORED_NORMAL_TIMEOUT_S, STORED_LONG_BASE_S, STORED_LONG_S_PER_CHAR = 5, 1, 0.001


@dataclass(frozen=True)
class Clip:
    path: Path
    duration_s: float


@dataclass(frozen=True)
class Urls:
    """The services the votype runs use."""

    primary: str
    secondary: str
    polishing: str
    model: str
    key_file: Path


def wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as wav:
        return wav.getnframes() / wav.getframerate()


def assembled_path(cache: Path, minutes: float) -> Path:
    return cache / f"assembled_{minutes:g}min.wav"


def norm(text: str) -> str:
    return "".join(c for c in to_simplified(text).lower() if c.isalnum())


def store(root: Path, urls: Urls) -> None:
    settings_db.write_rows(root, primary_asr=urls.primary, secondary_asr=urls.secondary,
                           secondary_asr_state=settings_db.ON, polish=settings_db.ON,
                           polishing_endpoint=urls.polishing, polishing_model=urls.model,
                           api_key_file=str(urls.key_file), phoneme_service_state=settings_db.OFF)


@dataclass
class LongRun:
    """One votype run with recording proxies in front of both ASR services and a local Polishing endpoint."""

    run: Transcription
    requests: dict[str, int]  # per ASR service: the requests it got (one per piece, plus retries)

    def texts(self) -> dict[str, str]:
        return {service: self.run.row.get(CSV_COLUMN[service], "") for service in SERVICES}

    def failure(self) -> str:
        """Why the run counts as failed (any service failed for any piece, anything reported), or ""."""
        failure = self.run.failure()
        if self.run.returncode != 0:
            failure = f"exit code {self.run.returncode}; {failure}"
        return failure


def transcribe_long(recording: Path, args: argparse.Namespace, root: Path | None = None) -> LongRun:
    """`votype transcribe RECORDING` on ROOT (default: a new temporary root) with the real ASR services
    behind recording proxies and Polish answered locally."""
    with ExitStack() as stack:
        if root is None:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="votype-long-")))
        primary = stack.enter_context(RecordingProxy(args.primary_asr))
        secondary = stack.enter_context(RecordingProxy(args.secondary_asr))
        polishing = stack.enter_context(FixedTextPolish())
        key_file = root / "unused-api-key"
        key_file.write_text("unused-key\n")
        store(root, Urls(primary.endpoint, secondary.endpoint, polishing.endpoint, services.POLISHING_MODEL, key_file))
        run = services.transcribe(root, recording)
    return LongRun(run, {PRIMARY: len(primary.requests), SECONDARY: len(secondary.requests)})


def chinese_chars(text: str) -> str:
    return "".join(c for c in to_simplified(text) if "一" <= c <= "鿿")


def check_order(clip_texts: list[str], text: str, markers: set[int]) -> tuple[float, list[int]]:
    """(recall of the markers' characters, indexes of missing markers), walking `text` in order.

    For each clip, its own text is aligned against the next stretch of `text` (from where the
    previous anchored clip ended); the matched characters are found in place, and the walk moves on
    to the end of the clip's last match of ANCHOR_CHARS or more on its main alignment. Clips that
    are not markers, or found no anchor, still widen the next window by their own length: their
    audio is there. Only Chinese characters are compared: an English term in a clip comes out
    differently with different context (2026-10-05: "ze data retention" alone, "天选" inside the
    60 minute Recording), so a clip with fewer than MARKER_MIN_CHARS of them is no marker.
    """
    text = chinese_chars(text)
    cursor, lag, found_chars, total_chars, missing = 0, 0, 0, 0, []
    for index, clip_text in enumerate(chinese_chars(t) for t in clip_texts):
        if index not in markers or len(clip_text) < MARKER_MIN_CHARS:
            lag += len(clip_text)
            continue
        window = text[cursor:cursor + 2 * (len(clip_text) + lag) + WINDOW_SLACK_CHARS]
        blocks = [b for b in difflib.SequenceMatcher(None, clip_text, window, autojunk=False).get_matching_blocks()
                  if b.size >= 2]
        matched = sum(b.size for b in blocks)
        found_chars += matched
        total_chars += len(clip_text)
        if matched < CLIP_FOUND_RECALL * len(clip_text):
            missing.append(index)
        anchors = _main_diagonal([b for b in blocks if b.size >= ANCHOR_CHARS])
        if anchors:
            cursor += anchors[-1].b + anchors[-1].size
            lag = 0
        else:
            lag += len(clip_text)
    return found_chars / total_chars, missing


def _main_diagonal(anchors: list[difflib.Match]) -> list[difflib.Match]:
    """The anchors on the clip's main alignment: a stray match further on must not move the walk."""
    if not anchors:
        return []
    offsets = sorted(b.b - b.a for b in anchors for _ in range(b.size))
    median = offsets[len(offsets) // 2]
    return [b for b in anchors if abs(b.b - b.a - median) <= DIAGONAL_SLACK_CHARS]


def is_chinese_speech(primary_text: str) -> bool:
    """Most of the primary text is Chinese characters (SenseVoice transcribes English as English)."""
    letters = [c for c in primary_text if c.isalnum()]
    return sum("一" <= c <= "鿿" for c in letters) >= CHINESE_SHARE * len(letters)


def source_clips(root: Path) -> list[Clip]:
    clips = []
    for path in sorted(root.glob("recording_*.wav")):
        try:
            duration = wav_duration(path)
        except (wave.Error, EOFError):
            continue
        if CLIP_MIN_S <= duration <= CLIP_MAX_S:
            clips.append(Clip(path, duration))
    return clips


def votype_version() -> str:
    """X of `votype --version` ("votype X"): the clip texts are cached per votype version."""
    result = votype_cmd.run("--version", check_crash=False)
    match = re.fullmatch(r"votype (\S+)", result.stdout.strip())
    if result.returncode != 0 or match is None:
        raise RuntimeError(f"votype --version: exit {result.returncode}, {result.stdout!r} {result.stderr!r}")
    return match.group(1)


def marker_texts(long_run: LongRun) -> dict[str, str | None]:
    """{service: the clip's text}; None for a service the run reports as failed (or no row, a crash)."""
    if not long_run.run.rows or long_run.run.crash:
        return dict.fromkeys(SERVICES)
    failed = set(long_run.run.row.get("failed_step", "").split("+"))
    return {service: None if failed & FAILED_STEPS[service] else long_run.run.row.get(CSV_COLUMN[service], "")
            for service in SERVICES}


def clip_markers(clips: list[Clip], args: argparse.Namespace, cache: Path) -> dict[str, dict[str, str | None]]:
    """{clip path: {service name: text of the clip alone}}, cached per clip and votype version."""
    cache_file = cache / f"clip-texts-{votype_version()}.json"
    known = json.loads(cache_file.read_text(encoding="utf-8")) if cache_file.exists() else {}
    todo = [clip for clip in clips if str(clip.path) not in known]
    with tempfile.TemporaryDirectory(prefix="votype-long-clips-") as tmp:
        for clip in todo:  # one votype run after the other, on one config root
            known[str(clip.path)] = marker_texts(transcribe_long(clip.path, args, Path(tmp)))
    cache_file.write_text(json.dumps(known, ensure_ascii=False, indent=1), encoding="utf-8")
    return known


def assemble(clips: list[Clip], minutes: float, cache: Path) -> tuple[Path, list[Clip]]:
    chosen, total = [], 0.0
    for clip in clips:
        if total >= minutes * 60:
            break
        chosen.append(clip)
        total += clip.duration_s
    if total < minutes * 60 * 0.98:
        raise RuntimeError(f"only {total:.0f} s of usable Recordings for {minutes} minutes")
    out = assembled_path(cache, minutes)
    with wave.open(str(out), "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(16000)
        for clip in chosen:
            with wave.open(str(clip.path), "rb") as source:
                target.writeframes(source.readframes(source.getnframes()))
    return out, chosen


def run_fixtures(checks: Checks, args: argparse.Namespace) -> None:
    for name, (filename, min_chars) in FIXTURES.items():
        path = args.fixtures / filename
        if not path.exists():
            checks.check(False, name, f"fixture missing: {path}")
            continue
        long_run = transcribe_long(path, args)
        failure = long_run.failure()
        if failure:
            checks.check(False, name, f"{failure}; errors.log: {long_run.run.errors.strip()[:500]}")
            continue
        texts = long_run.texts()
        for service in SERVICES:
            text = texts[service]
            checks.check(len(text) >= min_chars, f"{name} {service}",
                         f"{len(text)} chars (>= {min_chars}), {long_run.requests[service]} request(s), "
                         f"{long_run.run.elapsed_s:.1f} s; ends {text[-20:]!r}")


def run_assembled(checks: Checks, args: argparse.Namespace, minutes: float, clips: list[Clip],
                  markers: dict[str, dict[str, str | None]]) -> None:
    usable = [c for c in clips if all(len(norm(markers[str(c.path)][s] or "")) >= MARKER_MIN_CHARS for s in SERVICES)]
    recording, chosen = assemble(usable, minutes, args.cache)
    duration = sum(c.duration_s for c in chosen)
    long_run = transcribe_long(recording, args)
    failure = long_run.failure()
    if failure:
        checks.check(False, f"{minutes:g}min", f"{failure}; errors.log: {long_run.run.errors.strip()[:500]}")
        return
    texts = long_run.texts()
    recording.with_suffix(".texts.json").write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")
    chosen_texts = [markers[str(c.path)] for c in chosen]
    chinese_clips = {i for i, clip_texts in enumerate(chosen_texts) if is_chinese_speech(clip_texts[PRIMARY])}
    for service, marker_clips, max_missing in zip(SERVICES, (set(range(len(chosen))), chinese_clips),
                                                  MAX_MISSING_SHARE):
        expected = [clip_texts[service] for clip_texts in chosen_texts]
        recall, missing = check_order(expected, texts[service], marker_clips)
        used = sum(len(chinese_chars(expected[i])) >= MARKER_MIN_CHARS for i in marker_clips)
        ok = len(missing) <= max_missing * used and recall >= MIN_TOTAL_RECALL
        checks.check(ok, f"{minutes:g}min {service}",
                     f"{duration:.0f} s from {len(chosen)} clips ({used} markers), "
                     f"{long_run.requests[service]} requests, votype run {long_run.run.elapsed_s:.1f} s; "
                     f"in-order recall {recall:.3f} (>= {MIN_TOTAL_RECALL}), "
                     f"missing clips {missing} (<= {max_missing:.0%} of markers)")


def polish_run(recording: Path, args: argparse.Namespace, polishing_endpoint: str,
               timeouts: dict[str, str] | None = None) -> Transcription:
    """votype on RECORDING with the real ASR services and this Polishing endpoint, on a new root;
    TIMEOUTS are stored as settings rows (none: the defaults)."""
    with tempfile.TemporaryDirectory(prefix="votype-long-polish-") as tmp:
        root = Path(tmp)
        store(root, Urls(args.primary_asr, args.secondary_asr, polishing_endpoint, args.polishing_model,
                         args.api_key_file))
        if timeouts:
            settings_db.update_rows(root, timeouts)
        return services.transcribe(root, recording)


def run_polish(checks: Checks, args: argparse.Namespace, recording: Path) -> None:
    """A long Recording's Polish is ONE request for the whole Transcript, with the timeout for long text."""
    name = f"polish {recording.name}"
    check_real_polish(checks, name, args, recording)
    check_long_timeout(checks, f"{name} default long-text timeout", recording, args, None,
                       LONG_POLISH_BASE_S, LONG_POLISH_S_PER_CHAR)
    check_long_timeout(checks, f"{name} stored long-text timeout", recording, args, STORED_TIMEOUTS,
                       STORED_LONG_BASE_S, STORED_LONG_S_PER_CHAR)


def check_real_polish(checks: Checks, name: str, args: argparse.Namespace, recording: Path) -> None:
    """(a) the real Polishing endpoint: one request, nothing reported, the output not cut off."""
    with RecordingProxy(args.polishing_endpoint, services.POLISH_RELAY_TIMEOUT_S * 5) as proxy:
        real = polish_run(recording, args, proxy.endpoint)
    reported = real.errors + real.stderr
    if is_quota_error(reported):
        checks.check(False, name, f"stopped: Polish quota exhausted ({reported.strip()[:200]})")
    else:
        primary, polished = real.row.get("primary_asr", ""), real.row.get("polished", "")
        ratio = len(polished) / max(len(primary), 1)
        failure = real.failure()
        checks.check(not failure and len(proxy.requests) == 1 and MIN_POLISH_RATIO <= ratio <= MAX_POLISH_RATIO,
                     name, f"{real.elapsed_s:.1f} s end to end, {len(proxy.requests)} Polish request(s) (want 1), "
                     f"polished {len(polished)} chars / primary {len(primary)} (ratio {ratio:.2f}, "
                     f"{MIN_POLISH_RATIO}-{MAX_POLISH_RATIO}){f'; {failure}' if failure else ''}")


def check_long_timeout(checks: Checks, name: str, recording: Path, args: argparse.Namespace,
                       timeouts: dict[str, str] | None, base_s: float, s_per_char: float) -> None:
    """An endpoint that never answers: votype's report names exactly the long-text timeout for this
    run's primary text, base_s + s_per_char per character (formatted as votype prints it, :g)."""
    with BlackHoleEndpoint() as endpoint:
        run = polish_run(recording, args, endpoint.endpoint, timeouts)
    primary = run.row.get("primary_asr", "")
    expected_s = base_s + s_per_char * len(primary)
    message = f"no response within {expected_s:g} s"
    ok = endpoint.requests == 1 and message in run.errors and bool(primary)
    if timeouts is not None:
        ok = ok and expected_s != STORED_NORMAL_TIMEOUT_S
    checks.check(ok, name, f"{endpoint.requests} Polish request(s) (want 1); want {message!r} "
                           f"({base_s:g} + {s_per_char:g} x {len(primary)} chars) in errors.log: "
                           f"{run.errors.strip()[:300]!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--minutes", type=float, nargs="*", default=[5, 30, 60])
    parser.add_argument("--fixtures", type=Path, default=REPO / "local" / "fixtures" / "long")
    parser.add_argument("--recordings", type=Path, default=PRODUCTION_ROOT, help="read only")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--primary-asr", default=services.PRIMARY_ASR_URL)
    parser.add_argument("--secondary-asr", default=services.SECONDARY_ASR_URL)
    parser.add_argument("--polish", type=float, nargs="?", const=5, metavar="MINUTES",
                        help="also run votype with real Polish on the assembled Recording of MINUTES (default 5; "
                             "one Polish request for the whole text), then twice against an endpoint that "
                             "never answers (the long-text timeout, default and stored)")
    parser.add_argument("--polishing-endpoint", default=services.POLISHING_ENDPOINT)
    parser.add_argument("--polishing-model", default=services.POLISHING_MODEL)
    parser.add_argument("--api-key-file", type=Path, default=services.API_KEY_FILE)
    args = parser.parse_args(argv)
    args.fixtures, args.cache = args.fixtures.resolve(), args.cache.expanduser().resolve()
    args.api_key_file = args.api_key_file.expanduser().resolve()
    args.cache.mkdir(parents=True, exist_ok=True)
    checks = Checks()
    run_fixtures(checks, args)
    if args.minutes:
        clips = source_clips(args.recordings)
        markers = clip_markers(clips, args, args.cache)
        for minutes in args.minutes:
            run_assembled(checks, args, minutes, clips, markers)
    if args.polish is not None:
        run_polish(checks, args, assembled_path(args.cache, args.polish))
    print(f"{'FAILED' if checks.failed else 'PASSED'}: {checks.failed} failed check(s)")
    return 1 if checks.failed else 0


if __name__ == "__main__":
    sys.exit(main())
