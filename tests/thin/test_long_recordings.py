"""R1: a Recording of up to 60 minutes is transcribed completely and typed in full.

Only the audio is cut, and only as much as the ASR services need: pieces of at most 290 s, each cut
at a pause, go to the ASR services (one piece in flight per service, both services at once); the
texts are joined in order and the whole Transcript is polished in ONE request, whose timeout grows
with the text. An ASR request for a piece that fails is retried three times; a piece that still
fails is reported once, naming its time range, and the other pieces' text is typed. A Recording of
290 s or less is sent whole, once, as before.

The fake ASR services behave like the real SenseVoice service: they reject audio longer than 300 s
with HTTP 413 (before pieces existed, every Recording over 5 minutes was rejected that way and
nothing was typed). The synthetic Recordings are "sentences" (square-wave bursts) separated by quiet
pauses. Each sentence encodes its number in its waveform, so a fake ASR service can say which
sentences a piece holds, in order, and whether a cut split one of them (it touches the piece's edge).

Black-box: `votype transcribe` runs as a process (tests/votype_cmd.py) inside a RealSession, so failures
reach dunst through the real notify-send and are read back from the session bus. The retry delays are
the real ones (1 + 2 + 4 s); short timeouts are settings rows.
"""

import array
import collections
import csv
import io
import re
import threading
import time
import wave
from pathlib import Path

import pytest

from tests import settings_db, votype_cmd
from tests.thin.conftest import SAMPLE_RATE

PIECE_MAX_S = 290.0
SERVICE_LIMIT_S = 300.0  # sensevoice.service --max-audio-seconds 300
TRIES_PER_PIECE = 4  # the first request and three retries (user decision 2026-10-05)
PAUSE_AMPLITUDE = 20  # a quiet room's noise floor
SPEECH_THRESHOLD = 200
CHUNK = SAMPLE_RATE // 100  # 10 ms
SPLIT_MARK = "<split>"
HALLUCINATION = "謝謝觀看"  # what Whisper says in a pause
SPAN = re.compile(r"(?:(\d+):)?(\d+):(\d\d)-(?:(\d+):)?(\d+):(\d\d)")
SHORT_TIMEOUT_S = 1.0
# votype runs with the real retry delays (1 + 2 + 4 s per piece that fails): the default 30 s limit of a run
# is too short on a busy host.
ONE_PIECE_RETRIES_RUN_S = 60.0  # one piece retried (+7 s)
TWO_PIECES_RETRIES_RUN_S = 90.0  # two pieces retried (+14 s)
HOUR_RUN_S = 120.0  # the 60 minute Recording


def run_limit(run_s: float):
    """pytest's own limit for a test whose votype run may take `run_s`."""
    return pytest.mark.timeout(run_s + 60)


def sentence_text(k: int) -> str:
    return f"这是第{k}句完整的测试语音内容。"  # 15+ characters: not a Short Transcript on its own


def secondary_text(k: int) -> str:
    return f"sentence {k}."


# --- synthetic Recordings -------------------------------------------------------

def _half_period(k: int) -> int:
    return 2 + k // 50


def _amplitude(k: int) -> int:
    return 500 + 400 * (k % 50)


def _burst(amplitude: int, half_period: int, seconds: float) -> array.array:
    period = array.array("h", [amplitude] * half_period + [-amplitude] * half_period)
    return period * (int(seconds * SAMPLE_RATE) // (2 * half_period))


def _pause(seconds: float) -> array.array:
    return _burst(PAUSE_AMPLITUDE, 1, seconds)


def speech_recording(path: Path, parts: list) -> Path:
    """parts: ("speech", k, seconds) or ("pause", seconds). Starts and ends with a pause."""
    samples = _pause(0.5)
    for part in parts:
        if part[0] == "speech":
            _, k, seconds = part
            samples += _burst(_amplitude(k), _half_period(k), seconds)
        else:
            samples += _pause(part[1])
    samples += _pause(0.5)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(samples.tobytes())
    return path


def sentences(count: int, first: int = 0, speech_s: float = 5.0, pause_s: float = 0.6) -> list:
    parts = []
    for k in range(first, first + count):
        parts += [("speech", k, speech_s), ("pause", pause_s)]
    return parts


@pytest.fixture
def long_recording(tmp_path):
    """Factory: long_recording(parts) -> WAV path. Deleted after the test: the sandbox /tmp is small."""
    paths = []

    def make(parts, name="long.wav"):
        paths.append(speech_recording(tmp_path / name, parts))
        return paths[-1]

    yield make
    for path in paths:
        path.unlink(missing_ok=True)


# --- fake services --------------------------------------------------------------

def wav_of(request) -> bytes:
    """The uploaded WAV, cut out of the multipart body directly (the email parser is slow for an hour)."""
    body = request.body
    return body[body.index(b"RIFF"):body.rindex(b"\r\n--", 0, len(body) - 4)]


def decode(wav_bytes: bytes) -> tuple[float, list]:
    """(duration in s, [(sentence number, touches the piece's edge)]) of one piece."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wav:
        samples = array.array("h", wav.readframes(wav.getnframes()))
    duration = len(samples) / SAMPLE_RATE
    loud = [abs(samples[i]) > SPEECH_THRESHOLD for i in range(0, len(samples), CHUNK)]  # square waves: 1 sample
    found, start = [], None
    for index, is_loud in enumerate(loud + [False]):
        if is_loud and start is None:
            start = index
        elif not is_loud and start is not None:
            first = start * CHUNK
            while samples[first] <= SPEECH_THRESHOLD:  # the chunk may begin with the pause
                first += 1
            head = samples[first:first + 1600]
            amplitude = max(head)
            crossings = sum(1 for a, b in zip(head, head[1:]) if (a > 0) != (b > 0))
            half_period = round(len(head) / max(crossings, 1))
            k = (half_period - 2) * 50 + (amplitude - 500) // 400
            found.append((k, start == 0 or index == len(loud)))
            start = None
    return duration, found


class InFlight:
    """Counts requests in flight, here and in total across services sharing `total`."""

    def __init__(self, total=None):
        self.now = self.max = 0
        self.total = total
        self.lock = threading.Lock()

    def __enter__(self):
        with self.lock:
            self.now += 1
            self.max = max(self.max, self.now)
        if self.total is not None:
            self.total.__enter__()

    def __exit__(self, *_exc):
        with self.lock:
            self.now -= 1
        if self.total is not None:
            self.total.__exit__()


class FakeAsr:
    """A fake ASR service: text per decoded sentence, HTTP 413 above 300 s, failures and delays per piece.

    fail_for: sentence numbers whose piece always fails; fail_first: {sentence number: failed tries
    before the piece succeeds}; slow_for: sentence numbers whose piece answers after the timeout.
    """

    def __init__(self, text=sentence_text, separator="", silence="。", fail_for=(), fail_first=None,
                 slow_for=(), delay_s=0.0, total=None):
        self.text, self.separator, self.silence = text, separator, silence
        self.fail_for, self.fail_first, self.slow_for = set(fail_for), dict(fail_first or {}), set(slow_for)
        self.delay_s = delay_s
        self.durations: list[float] = []
        self.tries: collections.Counter = collections.Counter()  # first sentence of the piece -> requests
        self.in_flight = InFlight(total)

    def __call__(self, request):
        with self.in_flight:
            duration, found = decode(wav_of(request))
            numbers = [k for k, _ in found]
            key = numbers[0] if numbers else None
            with self.in_flight.lock:
                self.durations.append(duration)
                self.tries[key] += 1
                tries = self.tries[key]
            time.sleep(self.delay_s)
            if duration > SERVICE_LIMIT_S:
                return 413, {"error": "audio duration exceeds configured limit"}
            if set(numbers) & self.fail_for:
                return 500, {"error": "piece boom"}
            if any(tries <= self.fail_first.get(k, 0) for k in numbers):
                return 500, {"error": "piece hiccup"}
            if set(numbers) & self.slow_for:
                time.sleep(3 * SHORT_TIMEOUT_S)
            if not found:
                return 200, {"text": self.silence}
            texts = [self.text(k) + (SPLIT_MARK if split else "") for k, split in found]
            return 200, {"text": self.separator.join(texts)}

    def tries_of(self, k: int) -> int:
        """Requests for the piece holding sentence k (pieces are keyed by their first sentence)."""
        return self.tries[max(first for first in self.tries if first is not None and first <= k)]


def user_message(request) -> str:
    return request.json()["messages"][1]["content"]


class FakePolish:
    """Polish reply: the primary text in 【】, so typed text shows what was polished."""

    def __init__(self, status=200, delay_s=0.0):
        self.status, self.delay_s = status, delay_s

    def __call__(self, request):
        time.sleep(self.delay_s)
        if self.status != 200:
            return self.status, {"error": "polish boom"}
        primary = user_message(request).split("\n")[0].removeprefix("Chinese ASR: ")
        choice = {"message": {"role": "assistant", "content": f"【{primary}】"}, "finish_reason": "stop"}
        return 200, {"choices": [choice]}


def secondary_asr(**kwargs) -> FakeAsr:
    return FakeAsr(text=secondary_text, separator=" ", silence=HALLUCINATION, **kwargs)


@pytest.fixture
def services(fake_service):
    """Factory: services(primary=FakeAsr(), secondary=secondary_asr(), polishing=FakePolish()) -> fakes."""

    def start(primary=None, secondary=None, polishing=None):
        primary = primary or FakeAsr()
        secondary = secondary or secondary_asr()
        polishing = polishing or FakePolish()
        return (primary, fake_service(primary)), (secondary, fake_service(secondary)), \
            (polishing, fake_service(polishing))

    return start


@pytest.fixture
def session(real_desktop):
    return real_desktop


def setting_rows(**named: str) -> dict[str, str]:
    """{"asr-timeout-s": "1.0"} from asr_timeout_s="1.0"."""
    return {name.replace("_", "-"): value for name, value in named.items()}


@pytest.fixture
def run_cli(session, config_root, api_key_file):
    """Factory: run_cli(recording, primary, secondary, polishing, timeout=30, flags=True, **rows) ->
    CompletedProcess of `votype transcribe` in the RealSession.

    The three services are stored as on, with `rows` (e.g. asr_timeout_s="1.0") on top; with flags they
    are also given on the command line, else the stored Settings alone apply."""

    def run(recording, primary, secondary, polishing, timeout=votype_cmd.DEFAULT_TIMEOUT_S, flags=True,
            **rows: str):
        settings_db.write_rows(config_root, settings_db.all_on_rows(
            primary[1].base_url, secondary[1].base_url, polishing[1].base_url, api_key_file))
        settings_db.update_rows(config_root, setting_rows(**rows))
        flag_args = ["--primary-asr", primary[1].base_url, "--secondary-asr", secondary[1].base_url,
                     "--polishing-endpoint", polishing[1].base_url, "--polishing-model", "test-model",
                     "--api-key-file", api_key_file] if flags else []
        return votype_cmd.run("--root", config_root, "transcribe", recording, *flag_args, env=session.env,
                              timeout=timeout)

    return run


def numbers_in(text: str) -> list[int]:
    return [int(n) for n in re.findall(r"第(\d+)句", text)]


def records(config_root) -> list[dict]:
    with open(config_root / "transcriptions.csv", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def spans(message: str) -> list[tuple[int, int]]:
    def seconds(h, m, s):
        return int(h or 0) * 3600 + int(m) * 60 + int(s)
    return [(seconds(*match[:3]), seconds(*match[3:])) for match in SPAN.findall(message)]


def sentence_start_s(parts: list, k: int) -> float:
    at = 0.5
    for part in parts:
        if part[0] == "speech" and part[1] == k:
            return at
        at += part[-1]
    raise ValueError(k)


def whole(numbers) -> str:
    return "".join(sentence_text(k) for k in numbers)


def bodies(session) -> list[str]:
    """The bodies of every notification sent so far (read after a barrier notification)."""
    return [notification.body for notification in session.notifications_before_barrier()]


def assert_nothing_reported(session, config_root) -> None:
    """No notification on the session bus and no errors.log."""
    assert session.notifications_before_barrier() == []
    assert not (config_root / "errors.log").exists()


# --- cutting at pauses, order, one Polish request -----------------------------------

def test_long_recording_is_typed_in_full_with_one_polish_request(session, services, long_recording, run_cli,
                                                                 config_root):
    recording = long_recording(sentences(60))  # 60 x 5.6 s + 1 s = 337 s: over the 300 s service limit
    primary, secondary, polishing = services()

    result = run_cli(recording, primary, secondary, polishing)

    assert result.returncode == 0
    assert result.stdout == f"【{whole(range(60))}】\n"  # SPLIT_MARK absent: every cut fell in a pause
    assert_nothing_reported(session, config_root)
    for fake in (primary[0], secondary[0]):
        assert len(fake.durations) == 2
        assert all(d <= PIECE_MAX_S for d in fake.durations)
        assert sum(fake.durations) == pytest.approx(337.0, abs=0.05)  # no audio lost or doubled
    assert len(polishing[1].requests) == 1


def test_the_polish_request_holds_the_whole_joined_transcript(services, long_recording, run_cli):
    recording = long_recording(sentences(110))  # 617 s: 3 pieces
    primary, secondary, polishing = services()

    assert run_cli(recording, primary, secondary, polishing).returncode == 0

    (request,) = polishing[1].requests
    assert user_message(request) == (f"Chinese ASR: {whole(range(110))}\n"
                                     f"English ASR: {' '.join(secondary_text(k) for k in range(110))}")


def test_recording_of_290_s_or_less_is_sent_whole(services, long_recording, run_cli):
    recording = long_recording(sentences(50, speech_s=5.0, pause_s=0.76))  # 289 s
    primary, secondary, polishing = services()

    assert run_cli(recording, primary, secondary, polishing).returncode == 0

    for service in (primary[1], secondary[1]):
        assert len(service.requests) == 1
        assert service.requests[0].multipart_fields()["file"] == recording.read_bytes()
    assert len(polishing[1].requests) == 1


def test_a_recording_of_one_piece_is_not_retried(session, services, long_recording, run_cli):
    recording = long_recording(sentences(10))  # 57 s
    primary, secondary, polishing = services(primary=FakeAsr(fail_first={3: 1}))

    result = run_cli(recording, primary, secondary, polishing)  # run() fails on a Traceback

    assert result.returncode == 1
    assert len(primary[1].requests) == 1
    assert result.stdout == ""
    reported = bodies(session)
    assert len(reported) == 1 and "piece hiccup" in reported[0]
    assert "pieces" not in reported[0]  # reported exactly as before pieces existed


def test_cut_lands_in_the_only_pause(services, long_recording, run_cli):
    parts = [("speech", 0, 269.5), ("pause", 0.6), ("speech", 1, 40.0)]  # the pause is at 270.0-270.6 s
    recording = long_recording(parts)
    primary, secondary, polishing = services()

    result = run_cli(recording, primary, secondary, polishing)

    assert result.returncode == 0
    first, _second = sorted(primary[0].durations, reverse=True)
    assert 270.0 <= first <= 270.6
    assert result.stdout.strip() == f"【{sentence_text(0)}{sentence_text(1)}】"


def test_speech_without_any_pause_is_still_cut_into_pieces_of_at_most_290_s(services, long_recording, run_cli):
    recording = long_recording([("speech", 0, 600.0)])
    primary, secondary, polishing = services()

    assert run_cli(recording, primary, secondary, polishing).returncode == 0

    assert len(primary[0].durations) == 3
    assert all(d <= PIECE_MAX_S for d in primary[0].durations)
    assert sum(primary[0].durations) == pytest.approx(601.0, abs=0.05)


def test_texts_are_joined_in_recording_order_when_later_pieces_answer_first(fake_service, long_recording,
                                                                            run_cli):
    class EarlyPiecesSlow(FakeAsr):
        def __call__(self, request):
            _duration, found = decode(wav_of(request))
            time.sleep(0.3 if found and found[0][0] < 50 else 0.0)
            return super().__call__(request)

    recording = long_recording(sentences(110))  # 3 pieces
    fakes = [EarlyPiecesSlow(), EarlyPiecesSlow(text=secondary_text, separator=" "), FakePolish()]
    primary, secondary, polishing = [(fake, fake_service(fake)) for fake in fakes]

    result = run_cli(recording, primary, secondary, polishing)

    assert result.returncode == 0
    assert numbers_in(result.stdout) == list(range(110))


def test_english_words_at_a_cut_are_kept_apart(services, long_recording, run_cli, config_root):
    recording = long_recording(sentences(60))  # 2 pieces
    primary, secondary, polishing = services(primary=FakeAsr(text=lambda k: f"word{k}"))

    run_cli(recording, primary, secondary, polishing)

    assert re.search(r"word\d+ word\d+", records(config_root)[0]["primary_asr"])  # a space at the cut


@run_limit(HOUR_RUN_S)
def test_one_hour_recording_is_typed_in_full(session, services, long_recording, run_cli, config_root):
    recording = long_recording(sentences(640))  # 640 x 5.6 s + 1 s = 3585 s, just under 60 minutes
    primary, secondary, polishing = services()

    result = run_cli(recording, primary, secondary, polishing, timeout=HOUR_RUN_S)

    assert result.returncode == 0
    assert result.stdout == f"【{whole(range(640))}】\n"  # one line of about 17 000 characters
    assert_nothing_reported(session, config_root)
    assert len(primary[0].durations) >= 13
    assert all(d <= PIECE_MAX_S for d in primary[0].durations)
    assert len(polishing[1].requests) == 1
    assert len(records(config_root)) == 1


def test_one_piece_in_flight_per_asr_service_both_services_at_once(services, long_recording, run_cli):
    total = InFlight()
    recording = long_recording(sentences(110))  # 3 pieces
    primary, secondary, polishing = services(FakeAsr(delay_s=0.2, total=total),
                                             secondary_asr(delay_s=0.2, total=total))

    assert run_cli(recording, primary, secondary, polishing).returncode == 0

    assert primary[0].in_flight.max == 1  # a second ~5 minute piece in flight only doubles each request
    assert secondary[0].in_flight.max == 1
    assert total.max == 2


# --- retries and failures -------------------------------------------------------------

@run_limit(ONE_PIECE_RETRIES_RUN_S)
def test_a_failed_piece_request_is_retried_until_it_succeeds(session, services, long_recording, run_cli,
                                                             config_root):
    recording = long_recording(sentences(110))  # 3 pieces
    primary, secondary, polishing = services(primary=FakeAsr(fail_first={60: TRIES_PER_PIECE - 1}),
                                             secondary=secondary_asr(fail_first={5: 2}))

    result = run_cli(recording, primary, secondary, polishing, timeout=ONE_PIECE_RETRIES_RUN_S)

    assert result.returncode == 0
    assert result.stdout == f"【{whole(range(110))}】\n"
    assert_nothing_reported(session, config_root)
    assert primary[0].tries_of(60) == TRIES_PER_PIECE
    assert secondary[0].tries_of(5) == 3
    assert len(primary[1].requests) == 3 + TRIES_PER_PIECE - 1


@run_limit(ONE_PIECE_RETRIES_RUN_S)
def test_primary_failing_for_one_piece_after_its_retries(session, services, long_recording, run_cli, config_root):
    parts = sentences(110)  # 617 s: 3 pieces
    recording = long_recording(parts)
    primary, secondary, polishing = services(primary=FakeAsr(fail_for={60}))

    result = run_cli(recording, primary, secondary, polishing, timeout=ONE_PIECE_RETRIES_RUN_S)

    assert result.returncode == 0
    assert primary[0].tries_of(60) == TRIES_PER_PIECE
    reported = bodies(session)
    assert len(reported) == 1
    message = reported[0]
    assert "primary ASR service failed for 1 of 3 pieces (each tried 4 times)" in message
    assert "piece boom" in message and "Their text is missing; typing the other pieces." in message
    (start, end), = spans(message)
    assert start <= sentence_start_s(parts, 60) < end  # names the failed piece's time range
    assert (config_root / "errors.log").read_text(encoding="utf-8").count("piece boom") == 1
    numbers = numbers_in(result.stdout)
    assert 60 not in numbers and numbers == sorted(numbers) and numbers[0] == 0 and numbers[-1] == 109
    assert len(polishing[1].requests) == 1
    assert records(config_root)[0]["failed_step"] == "primary_asr_pieces"


@run_limit(TWO_PIECES_RETRIES_RUN_S)
def test_primary_failing_for_every_piece_types_nothing(session, services, long_recording, run_cli, config_root):
    recording = long_recording(sentences(60))  # 2 pieces
    primary, secondary, polishing = services(primary=FakeAsr(fail_for=set(range(60))))

    result = run_cli(recording, primary, secondary, polishing, timeout=TWO_PIECES_RETRIES_RUN_S)  # no Traceback

    assert result.returncode == 1
    assert result.stdout == ""
    assert len(primary[1].requests) == 2 * TRIES_PER_PIECE
    assert polishing[1].requests == []
    reported = bodies(session)
    assert len(reported) == 1
    assert "failed for 2 of 2 pieces (each tried 4 times): HTTP 500" in reported[0]
    assert "(all pieces)" in reported[0] and "Nothing was typed." in reported[0]
    assert records(config_root)[0]["failed_step"] == "primary_asr"


@run_limit(ONE_PIECE_RETRIES_RUN_S)
def test_primary_timing_out_for_one_piece(session, services, long_recording, run_cli):
    parts = sentences(60)  # 2 pieces
    recording = long_recording(parts)
    primary, secondary, polishing = services(primary=FakeAsr(slow_for={2}))

    result = run_cli(recording, primary, secondary, polishing, timeout=ONE_PIECE_RETRIES_RUN_S,
                     asr_timeout_s=f"{SHORT_TIMEOUT_S}", asr_timeout_s_per_audio_s="0")

    assert result.returncode == 0
    assert primary[0].tries_of(2) == TRIES_PER_PIECE
    reported = bodies(session)
    assert len(reported) == 1
    message = reported[0]
    assert f"no response within {SHORT_TIMEOUT_S:g} s" in message
    (start, end), = spans(message)
    assert start <= sentence_start_s(parts, 2) < end
    numbers = numbers_in(result.stdout)
    assert numbers and 2 not in numbers and numbers[-1] == 59


@run_limit(ONE_PIECE_RETRIES_RUN_S)
def test_secondary_failing_for_one_piece_polishes_without_its_secondary_text(session, services, long_recording,
                                                                             run_cli):
    recording = long_recording(sentences(60))  # 2 pieces
    primary, secondary, polishing = services(secondary=secondary_asr(fail_for={55}))

    result = run_cli(recording, primary, secondary, polishing, timeout=ONE_PIECE_RETRIES_RUN_S)

    assert result.returncode == 0
    assert result.stdout == f"【{whole(range(60))}】\n"
    (request,) = polishing[1].requests
    english = user_message(request).split("\n")[1]
    assert english.startswith("English ASR: sentence 0.") and secondary_text(55) not in english
    reported = bodies(session)
    assert len(reported) == 1
    assert "secondary ASR service failed for 1 of 2 pieces" in reported[0]
    assert "Polishing without the secondary ASR text of those pieces." in reported[0]


def test_polish_failing_types_the_whole_primary_text(session, services, long_recording, run_cli, config_root):
    recording = long_recording(sentences(60))
    primary, secondary, polishing = services(polishing=FakePolish(status=500))

    result = run_cli(recording, primary, secondary, polishing)

    assert result.returncode == 0
    assert result.stdout == whole(range(60)) + "\n"
    assert len(polishing[1].requests) == 1  # Polish is not retried
    reported = bodies(session)
    assert len(reported) == 1
    assert reported[0].startswith("Polishing endpoint failed: HTTP 500")
    assert records(config_root)[0]["failed_step"] == "polish"


@run_limit(TWO_PIECES_RETRIES_RUN_S)
def test_adjacent_failed_pieces_are_named_as_one_range(session, services, long_recording, run_cli):
    parts = sentences(220)  # 1233 s: 5 pieces
    recording = long_recording(parts)
    primary, secondary, polishing = services(primary=FakeAsr(fail_for={60, 110}))  # pieces 2 and 3

    run_cli(recording, primary, secondary, polishing, timeout=TWO_PIECES_RETRIES_RUN_S)

    (start, end), = spans(bodies(session)[0])
    assert start <= sentence_start_s(parts, 60) and sentence_start_s(parts, 110) < end


# --- timeouts -----------------------------------------------------------------------

ASR_TIMEOUT_ROWS = {"asr_timeout_s": f"{SHORT_TIMEOUT_S}", "asr_timeout_s_per_audio_s": "0.015"}  # 289 s: 4.3 s
# The Polish timeout of a Recording sent whole, and of a long one: 0.5 s + 0.002 s per primary character.
POLISH_TIMEOUT_ROWS = {"polish_timeout_s": "0.5", "long_polish_base_s": "0.5", "long_polish_s_per_char": "0.002"}


def test_asr_timeout_grows_with_the_audio(session, services, long_recording, run_cli, config_root):
    recording = long_recording(sentences(50, speech_s=5.0, pause_s=0.76))  # 289 s, sent whole
    primary, secondary, polishing = services(primary=FakeAsr(slow_for={3}))  # answers after 3 s

    result = run_cli(recording, primary, secondary, polishing, **ASR_TIMEOUT_ROWS)

    assert result.returncode == 0
    assert_nothing_reported(session, config_root)
    assert result.stdout == f"【{whole(range(50))}】\n"


def test_short_recording_keeps_the_normal_asr_timeout(session, services, long_recording, run_cli):
    recording = long_recording(sentences(10))  # 57 s: still 1 s
    primary, secondary, polishing = services(primary=FakeAsr(slow_for={3}))

    result = run_cli(recording, primary, secondary, polishing, **ASR_TIMEOUT_ROWS)  # run() fails on a Traceback

    assert result.returncode == 1
    reported = bodies(session)
    assert len(reported) == 1 and f"no response within {SHORT_TIMEOUT_S:g} s" in reported[0]


def test_long_recording_polish_timeout_grows_with_the_text(session, services, long_recording, run_cli, config_root):
    recording = long_recording(sentences(60))  # 2 pieces, 950 primary characters: 0.5 + 1.9 s
    primary, secondary, polishing = services(polishing=FakePolish(delay_s=1.5))

    result = run_cli(recording, primary, secondary, polishing, **POLISH_TIMEOUT_ROWS)

    assert result.returncode == 0
    assert result.stdout == f"【{whole(range(60))}】\n"
    assert_nothing_reported(session, config_root)


def test_long_recording_polish_timeout_reads_the_per_character_setting(session, services, long_recording, run_cli,
                                                                       config_root):
    """The reverse of the test above: with 0.0005 s per character the same Recording gets 0.5 + 0.475 s,
    less than the 1.5 s Polish takes, so Polish times out: both long-Recording rows are read and used."""
    recording = long_recording(sentences(60))
    primary, secondary, polishing = services(polishing=FakePolish(delay_s=1.5))

    result = run_cli(recording, primary, secondary, polishing,
                     **{**POLISH_TIMEOUT_ROWS, "long_polish_s_per_char": "0.0005"})

    assert result.returncode == 0
    assert result.stdout == whole(range(60)) + "\n"
    reported = bodies(session)
    assert len(reported) == 1 and "no response within" in reported[0]
    assert records(config_root)[0]["failed_step"] == "polish"


def test_recording_of_one_piece_keeps_the_normal_polish_timeout(session, services, long_recording, run_cli):
    recording = long_recording(sentences(50))  # 281 s: one piece
    primary, secondary, polishing = services(polishing=FakePolish(delay_s=1.5))

    result = run_cli(recording, primary, secondary, polishing, **POLISH_TIMEOUT_ROWS)

    assert result.returncode == 0
    assert result.stdout == whole(range(50)) + "\n"
    reported = bodies(session)
    assert len(reported) == 1 and "no response within 0.5 s" in reported[0]


def test_long_recording_polish_timeout_comes_from_the_stored_settings(session, services, long_recording, run_cli):
    recording = long_recording(sentences(60))  # 2 pieces, 950 primary characters: 0.5 + 1.9 s
    primary, secondary, polishing = services(polishing=FakePolish(delay_s=1.5))

    result = run_cli(recording, primary, secondary, polishing, flags=False, **POLISH_TIMEOUT_ROWS)

    assert result.returncode == 0
    assert result.stdout == f"【{whole(range(60))}】\n"
    assert session.notifications_before_barrier() == []


def test_long_recording_polish_times_out_by_the_stored_settings(session, services, long_recording, run_cli):
    recording = long_recording(sentences(60))  # 2 pieces
    primary, secondary, polishing = services(polishing=FakePolish(delay_s=1.5))

    result = run_cli(recording, primary, secondary, polishing, flags=False, long_polish_base_s="0.5",
                     long_polish_s_per_char="0")

    assert result.returncode == 0
    assert result.stdout == whole(range(60)) + "\n"
    reported = bodies(session)
    assert len(reported) == 1 and "no response within 0.5 s" in reported[0]


# --- Training data and Short Transcript ---------------------------------------------

def test_one_csv_row_per_recording_with_the_joined_texts(services, long_recording, run_cli, config_root):
    recording = long_recording(sentences(110))
    primary, secondary, polishing = services()

    result = run_cli(recording, primary, secondary, polishing)

    rows = records(config_root)
    assert len(rows) == 1
    row = rows[0]
    assert row["audio_path"] == str(recording.resolve())
    assert row["primary_asr"] == whole(range(110))
    assert row["secondary_asr"] == " ".join(secondary_text(k) for k in range(110))
    assert row["polished"] == result.stdout.strip()
    assert (row["post_processor"], row["failed_step"], row["polish"]) == ("test-model", "", "on")


def test_long_recording_with_a_short_primary_text_is_a_short_transcript(services, long_recording, run_cli,
                                                                       config_root):
    recording = long_recording([("speech", 0, 1.0), ("pause", 300.0), ("speech", 1, 1.0)])
    primary, secondary, polishing = services(primary=FakeAsr(text=lambda k: "好"))

    result = run_cli(recording, primary, secondary, polishing)

    assert result.returncode == 0
    assert result.stdout == "好好\n"
    assert polishing[1].requests == []
    assert records(config_root)[0]["polish"] == "short"


def test_silent_piece_adds_nothing_to_either_text(services, long_recording, run_cli, config_root):
    parts = sentences(10) + [("pause", 600.0)] + sentences(10, first=10)  # the middle piece hears only a pause
    recording = long_recording(parts)
    primary, secondary, polishing = services()

    result = run_cli(recording, primary, secondary, polishing)

    assert result.returncode == 0
    assert len(primary[0].durations) == 3
    assert result.stdout == f"【{whole(range(20))}】\n"  # no "。" from the pause
    assert HALLUCINATION not in records(config_root)[0]["secondary_asr"]  # Whisper's pause sentence is dropped


def test_short_piece_inside_a_long_recording_is_polished_with_the_rest(services, long_recording, run_cli):
    parts = sentences(50) + [("pause", 20.0), ("speech", 99, 1.0)]  # the last piece holds only sentence 99
    recording = long_recording(parts)
    short_last = FakeAsr(text=lambda k: "好的" if k == 99 else sentence_text(k))
    primary, secondary, polishing = services(primary=short_last)

    result = run_cli(recording, primary, secondary, polishing)

    assert result.returncode == 0
    assert len(primary[0].durations) == 2
    assert result.stdout == f"【{whole(range(50))}好的】\n"
    assert len(polishing[1].requests) == 1


# --- Polish off ---------------------------------------------------------------------

@pytest.fixture
def polish_off(session, config_root):
    """Factory: polish_off(single_url, other_url, recording, timeout=30) stores Polish off with the primary
    as the single ASR (the secondary on) and runs `votype transcribe` with the stored Settings alone."""

    def run(single_url, other_url, recording, timeout=votype_cmd.DEFAULT_TIMEOUT_S):
        settings_db.write_rows(config_root, primary_asr=single_url, secondary_asr=other_url,
                               secondary_asr_state=settings_db.ON, polish=settings_db.OFF,
                               phoneme_service_state=settings_db.OFF, single_asr=settings_db.PRIMARY_ASR)
        return votype_cmd.run("--root", config_root, "transcribe", recording, env=session.env, timeout=timeout)

    return run


def test_polish_off_long_recording_is_typed_in_full(session, fake_service, polish_off, long_recording,
                                                    config_root):
    single, other = FakeAsr(), FakeAsr()
    recording = long_recording(sentences(60) + [("pause", 600.0)] + sentences(5, first=60))  # piece 3: a pause

    result = polish_off(fake_service(single).base_url, fake_service(other).base_url, recording)

    assert result.returncode == 0
    assert result.stdout == whole(range(65)) + "\n"  # the silent piece adds no "。"; the real OpenCC kept it
    assert len(single.durations) == 4 and other.durations == []
    assert_nothing_reported(session, config_root)


@run_limit(ONE_PIECE_RETRIES_RUN_S)
def test_polish_off_single_asr_failing_for_one_piece(session, fake_service, polish_off, long_recording,
                                                     config_root):
    single = FakeAsr(fail_for={3})
    recording = long_recording(sentences(60))  # 2 pieces

    result = polish_off(fake_service(single).base_url, fake_service(FakeAsr()).base_url, recording,
                        timeout=ONE_PIECE_RETRIES_RUN_S)

    assert result.returncode == 0
    assert single.tries_of(3) == TRIES_PER_PIECE
    reported = bodies(session)
    assert len(reported) == 1 and "failed for 1 of 2 pieces (each tried 4 times)" in reported[0]
    numbers = numbers_in(result.stdout)
    assert numbers and 3 not in numbers and numbers[-1] == 59
    assert records(config_root)[0]["failed_step"] == "single_asr_pieces"
