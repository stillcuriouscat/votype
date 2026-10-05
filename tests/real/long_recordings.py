"""R1 against the REAL ASR services: long Recordings are transcribed completely and in order.

The regression test the 2026-10-02 rewrite lost (old tests/test_long_audio_regression.py), now run
through votype's own code: the Recording is trimmed and cut exactly as `pipeline.run` does (pieces
of up to 290 s, as long as the services take), every piece goes to the real primary (SenseVoice,
:8040) and secondary (Whisper, :8050) service, with retries, and the texts are joined. Read-only use
of the services, no Polish quota unless --polish is given.

Cases:
  37s, 187s   the real Recordings of the 2026-03-14 bug; each service must return >= 30 / >= 500
              characters (the old tests' thresholds; the bug gave 3 characters / one sentence).
  5/30/60min  real Recordings from the Production config root (read only) joined back to back. Each
              source clip is first transcribed alone by the same service; its text is the clip's order
              marker. The long text must contain every clip's text, in order (see check_order). For
              the secondary (Whisper, -l zh) only clips of Chinese speech are markers: on English
              speech it invents a different Chinese text on every run, though the audio is there; it
              may miss up to 3% of the markers (see MAX_MISSING_SHARE), the primary none.
  --polish [M] additionally runs the whole pipeline (`pipeline.run`, real Polishing endpoint) on the
              assembled M-minute Recording (default 5; assemble it first with --minutes M): ONE Polish
              request for the whole Transcript with the long-text timeout, no retry, output not cut
              off (see MIN_POLISH_RATIO); a quota error fails the check.

Usage (host, repo root; the Docker sandbox has no network):
  python3 -m tests.real.long_recordings [--minutes 5 30 60] [--fixtures local/fixtures/long] [--polish [M]]
Exit status 0 when every check passes. Nothing is written outside --cache (assembled Recordings and
per-clip texts; they hold the user's speech, never commit them) and a temporary config root.
"""

import argparse
import difflib
import json
import sys
import tempfile
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

from tests.real import services as real_services
from votype import audio, chinese, config, pipeline, polish
from votype.asr import AsrService
from votype.reporting import Reporter
from votype.settings import PRIMARY_ASR

REPO = Path(__file__).resolve().parents[2]
PRODUCTION_ROOT = Path.home() / ".config" / "voice-input"
DEFAULT_CACHE = Path.home() / ".cache" / "votype-tests" / "long-recordings"
FIXTURES = {"37s": ("long_speech_37s.wav", 30), "187s": ("long_speech_187s_truncated.wav", 500)}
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
QUOTA_MARKERS = ("429", "usage_limit_reached")


@dataclass(frozen=True)
class Clip:
    path: Path
    duration_s: float


def wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as wav:
        return wav.getnframes() / wav.getframerate()


def assembled_path(cache: Path, minutes: float) -> Path:
    return cache / f"assembled_{minutes:g}min.wav"


def norm(text: str) -> str:
    return "".join(c for c in chinese.to_simplified(text).lower() if c.isalnum())


def transcribe_recording(primary: AsrService, secondary: AsrService,
                         wav_bytes: bytes) -> tuple[dict[str, str], int]:
    """votype's steps before Polish: cut, both services per piece (with retries), join.

    Returns ({service: text}, number of pieces).
    """
    pieces = audio.cut(wav_bytes)
    results = pipeline.transcribe_both(primary, secondary, pieces)
    texts = {}
    for service, outcomes in zip((primary, secondary), results):
        errors = [error for _text, error in outcomes if error is not None]
        if errors:
            raise RuntimeError(f"{service.name} failed for {len(errors)} of {len(pieces)} pieces: {errors[0]}")
        texts[service.name] = pipeline.join_texts([text for text, _error in outcomes])
    return texts, len(pieces)


def chinese_chars(text: str) -> str:
    return "".join(c for c in chinese.to_simplified(text) if "\u4e00" <= c <= "\u9fff")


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
    return sum("\u4e00" <= c <= "\u9fff" for c in letters) >= CHINESE_SHARE * len(letters)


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


def clip_markers(clips: list[Clip], services: list[AsrService], cache: Path) -> dict[str, dict[str, str | None]]:
    """{clip path: {service name: text of the clip alone}}, cached per clip."""
    cache_file = cache / "clip-texts.json"
    known = json.loads(cache_file.read_text(encoding="utf-8")) if cache_file.exists() else {}
    todo = [clip for clip in clips if str(clip.path) not in known]

    def transcribe_clip(clip: Clip) -> tuple[str, dict[str, str | None]]:
        data = audio.trim_leading_clipping(clip.path)
        texts = {}
        for service in services:
            [(text, error)] = pipeline.transcribe_all(service, [audio.Piece(0.0, clip.duration_s, data)])
            texts[service.name] = text if error is None else None
        return str(clip.path), texts

    with ThreadPoolExecutor(max_workers=pipeline.ASR_REQUESTS_PER_SERVICE) as pool:
        for path, texts in pool.map(transcribe_clip, todo):
            known[path] = texts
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


class Checks:
    def __init__(self) -> None:
        self.failed = 0

    def check(self, ok: bool, label: str, detail: str) -> None:
        if not ok:
            self.failed += 1
        print(f"{'PASS' if ok else 'FAIL'}  {label}: {detail}", flush=True)


def run_fixtures(checks: Checks, services: list[AsrService], fixtures: Path) -> None:
    for name, (filename, min_chars) in FIXTURES.items():
        path = fixtures / filename
        if not path.exists():
            checks.check(False, name, f"fixture missing: {path}")
            continue
        start = time.monotonic()
        try:
            texts, pieces = transcribe_recording(*services, audio.trim_leading_clipping(path))
        except RuntimeError as exc:
            checks.check(False, name, str(exc))
            continue
        elapsed = time.monotonic() - start
        for service in services:
            text = texts[service.name]
            checks.check(len(text) >= min_chars, f"{name} {service.name}",
                         f"{len(text)} chars (>= {min_chars}), {pieces} piece(s), {elapsed:.1f} s; ends {text[-20:]!r}")


def run_assembled(checks: Checks, services: list[AsrService], minutes: float, clips: list[Clip],
                  markers: dict[str, dict[str, str | None]], cache: Path) -> None:
    usable = [c for c in clips if all(len(norm(markers[str(c.path)][s.name] or "")) >= MARKER_MIN_CHARS
                                      for s in services)]
    recording, chosen = assemble(usable, minutes, cache)
    duration = sum(c.duration_s for c in chosen)
    start = time.monotonic()
    try:
        texts, pieces = transcribe_recording(*services, recording.read_bytes())
    except RuntimeError as exc:
        checks.check(False, f"{minutes:g}min", str(exc))
        return
    elapsed = time.monotonic() - start
    recording.with_suffix(".texts.json").write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")
    chosen_texts = [markers[str(c.path)] for c in chosen]
    chinese_clips = {i for i, clip_texts in enumerate(chosen_texts) if is_chinese_speech(clip_texts[services[0].name])}
    for service, marker_clips, max_missing in zip(services, (set(range(len(chosen))), chinese_clips),
                                                  MAX_MISSING_SHARE):
        expected = [clip_texts[service.name] for clip_texts in chosen_texts]
        recall, missing = check_order(expected, texts[service.name], marker_clips)
        used = sum(len(chinese_chars(expected[i])) >= MARKER_MIN_CHARS for i in marker_clips)
        ok = len(missing) <= max_missing * used and recall >= MIN_TOTAL_RECALL
        checks.check(ok, f"{minutes:g}min {service.name}",
                     f"{duration:.0f} s from {len(chosen)} clips ({used} markers), {pieces} pieces, "
                     f"both services {elapsed:.1f} s; in-order recall {recall:.3f} (>= {MIN_TOTAL_RECALL}), "
                     f"missing clips {missing} (<= {max_missing:.0%} of markers)")


def run_polish(checks: Checks, services: list[AsrService], recording: Path, key_file: Path) -> None:
    """The whole pipeline on a long Recording, real Polish included, in a throwaway config root.

    Polish must be ONE request for the whole Transcript, with the timeout for long text.
    """
    reported = []
    with mock.patch.object(pipeline, "polish", wraps=pipeline.polish) as polish_spy, \
            tempfile.TemporaryDirectory(prefix="votype-long-") as root_dir:
        root = config.ConfigRoot(Path(root_dir))
        api_key = config.read_api_key(key_file)
        settings = pipeline.PipelineSettings(
            primary=services[0], secondary=services[1],
            polishing=polish.PolishingSettings(real_services.POLISHING_ENDPOINT, real_services.POLISHING_MODEL,
                                               api_key),
            system_prompt=polish.default_system_prompt(), single_asr=PRIMARY_ASR)
        reporter = Reporter(root.error_log, notify=lambda _summary, body: reported.append(body), secrets=(api_key,))
        start = time.monotonic()
        result = pipeline.run(recording, settings, root, reporter=reporter)
        elapsed = time.monotonic() - start
    requests = [call.args[3] if len(call.args) > 3 else call.kwargs.get("timeout_s")  # one timeout per request
                for call in polish_spy.call_args_list]
    if any(marker in message for message in reported for marker in QUOTA_MARKERS):
        checks.check(False, "polish", f"stopped: Polish quota exhausted ({reported[0][:200]})")
        return
    primary = result.transcript.primary if result.transcript else ""
    ratio = len(result.final_text) / max(len(primary), 1)
    expected_timeout = polish.long_polish_timeout_s(result.transcript) if result.transcript else None
    ok = not reported and requests == [expected_timeout] and MIN_POLISH_RATIO <= ratio <= MAX_POLISH_RATIO
    checks.check(ok, f"polish {recording.name}",
                 f"{elapsed:.1f} s end to end, {len(requests)} Polish request(s) with timeout "
                 f"{requests[0] if requests else None} s (expected 1 with {expected_timeout} s), final "
                 f"{len(result.final_text)} chars / primary {len(primary)} (ratio {ratio:.2f}, "
                 f"{MIN_POLISH_RATIO}-{MAX_POLISH_RATIO}), failures {reported}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--minutes", type=float, nargs="*", default=[5, 30, 60])
    parser.add_argument("--fixtures", type=Path, default=REPO / "local" / "fixtures" / "long")
    parser.add_argument("--recordings", type=Path, default=PRODUCTION_ROOT, help="read only")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--primary-asr", default=real_services.PRIMARY_ASR_URL)
    parser.add_argument("--secondary-asr", default=real_services.SECONDARY_ASR_URL)
    parser.add_argument("--polish", type=float, nargs="?", const=5, metavar="MINUTES",
                        help="also run the whole pipeline with real Polish on the assembled Recording "
                             "of MINUTES (default 5; one Polish request for the whole text)")
    parser.add_argument("--api-key-file", type=Path, default=real_services.API_KEY_FILE)
    args = parser.parse_args(argv)
    services = [AsrService("primary ASR service", args.primary_asr, real_services.PRIMARY_MODEL),
                AsrService("secondary ASR service", args.secondary_asr, real_services.SECONDARY_MODEL)]
    args.cache.mkdir(parents=True, exist_ok=True)
    checks = Checks()
    run_fixtures(checks, services, args.fixtures)
    if args.minutes:
        clips = source_clips(args.recordings)
        markers = clip_markers(clips, services, args.cache)
        for minutes in args.minutes:
            run_assembled(checks, services, minutes, clips, markers, args.cache)
    if args.polish is not None:
        run_polish(checks, services, assembled_path(args.cache, args.polish), args.api_key_file)
    print(f"{'FAILED' if checks.failed else 'PASSED'}: {checks.failed} failed check(s)")
    return 1 if checks.failed else 0


if __name__ == "__main__":
    sys.exit(main())
