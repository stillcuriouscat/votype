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

from tests.thin.conftest import SAMPLE_RATE, all_on, store, store_services
from votype import asr, chinese, cli, pipeline, polish, settings
from votype.config import ConfigRoot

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


def sentence_text(k: int) -> str:
    return f"这是第{k}句完整的测试语音内容。"  # 15+ characters: not a Short Transcript on its own


def secondary_text(k: int) -> str:
    return f"sentence {k}."


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch):
    monkeypatch.setattr(pipeline, "PIECE_RETRY_DELAYS_S", (0.0, 0.0, 0.0), raising=False)  # absent before retries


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


def run_cli(recording, config_root, api_key_file, primary, secondary, polishing) -> int:
    store_services(config_root, primary[1].base_url, secondary[1].base_url, polishing[1].base_url, api_key_file)
    return cli.main([
        "--root", str(config_root), "transcribe", str(recording),
        "--primary-asr", primary[1].base_url, "--secondary-asr", secondary[1].base_url,
        "--polishing-endpoint", polishing[1].base_url, "--polishing-model", "test-model",
        "--api-key-file", str(api_key_file),
    ])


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


# --- cutting at pauses, order, one Polish request -----------------------------------

def test_long_recording_is_typed_in_full_with_one_polish_request(services, long_recording, config_root,
                                                                 api_key_file, notifications, capsys):
    recording = long_recording(sentences(60))  # 60 x 5.6 s + 1 s = 337 s: over the 300 s service limit
    primary, secondary, polishing = services()

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    typed = capsys.readouterr().out
    assert typed == f"【{whole(range(60))}】\n"  # SPLIT_MARK absent: every cut fell in a pause
    assert notifications == []
    for fake in (primary[0], secondary[0]):
        assert len(fake.durations) == 2
        assert all(d <= PIECE_MAX_S for d in fake.durations)
        assert sum(fake.durations) == pytest.approx(337.0, abs=0.05)  # no audio lost or doubled
    assert len(polishing[1].requests) == 1


def test_the_polish_request_holds_the_whole_joined_transcript(services, long_recording, config_root,
                                                              api_key_file, capsys):
    recording = long_recording(sentences(110))  # 617 s: 3 pieces
    primary, secondary, polishing = services()

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    (request,) = polishing[1].requests
    assert user_message(request) == (f"Chinese ASR: {whole(range(110))}\n"
                                     f"English ASR: {' '.join(secondary_text(k) for k in range(110))}")


def test_recording_of_290_s_or_less_is_sent_whole(services, long_recording, config_root, api_key_file, capsys):
    recording = long_recording(sentences(50, speech_s=5.0, pause_s=0.76))  # 289 s
    primary, secondary, polishing = services()

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    for service in (primary[1], secondary[1]):
        assert len(service.requests) == 1
        assert service.requests[0].multipart_fields()["file"] == recording.read_bytes()
    assert len(polishing[1].requests) == 1


def test_a_recording_of_one_piece_is_not_retried(services, long_recording, config_root, api_key_file,
                                                 notifications, capsys):
    recording = long_recording(sentences(10))  # 57 s
    primary, secondary, polishing = services(primary=FakeAsr(fail_first={3: 1}))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 1

    assert len(primary[1].requests) == 1
    assert capsys.readouterr().out == ""
    assert len(notifications) == 1 and "piece hiccup" in notifications[0][1]
    assert "pieces" not in notifications[0][1]  # reported exactly as before pieces existed


def test_cut_lands_in_the_only_pause(services, long_recording, config_root, api_key_file, capsys):
    parts = [("speech", 0, 269.5), ("pause", 0.6), ("speech", 1, 40.0)]  # the pause is at 270.0-270.6 s
    recording = long_recording(parts)
    primary, secondary, polishing = services()

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    first, _second = sorted(primary[0].durations, reverse=True)
    assert 270.0 <= first <= 270.6
    assert capsys.readouterr().out.strip() == f"【{sentence_text(0)}{sentence_text(1)}】"


def test_speech_without_any_pause_is_still_cut_into_pieces_of_at_most_290_s(services, long_recording,
                                                                           config_root, api_key_file, capsys):
    recording = long_recording([("speech", 0, 600.0)])
    primary, secondary, polishing = services()

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert len(primary[0].durations) == 3
    assert all(d <= PIECE_MAX_S for d in primary[0].durations)
    assert sum(primary[0].durations) == pytest.approx(601.0, abs=0.05)


def test_texts_are_joined_in_recording_order_when_later_pieces_answer_first(fake_service, long_recording,
                                                                            config_root, api_key_file, capsys):
    class EarlyPiecesSlow(FakeAsr):
        def __call__(self, request):
            _duration, found = decode(wav_of(request))
            time.sleep(0.3 if found and found[0][0] < 50 else 0.0)
            return super().__call__(request)

    recording = long_recording(sentences(110))  # 3 pieces
    fakes = [EarlyPiecesSlow(), EarlyPiecesSlow(text=secondary_text, separator=" "), FakePolish()]
    primary, secondary, polishing = [(fake, fake_service(fake)) for fake in fakes]

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert numbers_in(capsys.readouterr().out) == list(range(110))


def test_english_words_at_a_cut_are_kept_apart(services, long_recording, config_root, api_key_file, capsys):
    recording = long_recording(sentences(60))  # 2 pieces
    primary, secondary, polishing = services(primary=FakeAsr(text=lambda k: f"word{k}"))

    run_cli(recording, config_root, api_key_file, primary, secondary, polishing)

    assert re.search(r"word\d+ word\d+", records(config_root)[0]["primary_asr"])  # a space at the cut


def test_one_hour_recording_is_typed_in_full(services, long_recording, config_root, api_key_file,
                                             notifications, capsys):
    recording = long_recording(sentences(640))  # 640 x 5.6 s + 1 s = 3585 s, just under 60 minutes
    primary, secondary, polishing = services()

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert capsys.readouterr().out == f"【{whole(range(640))}】\n"
    assert notifications == []
    assert len(primary[0].durations) >= 13
    assert all(d <= PIECE_MAX_S for d in primary[0].durations)
    assert len(polishing[1].requests) == 1
    assert len(records(config_root)) == 1


def test_one_piece_in_flight_per_asr_service_both_services_at_once(services, long_recording, config_root,
                                                                    api_key_file, capsys):
    total = InFlight()
    recording = long_recording(sentences(110))  # 3 pieces
    primary, secondary, polishing = services(FakeAsr(delay_s=0.2, total=total),
                                             secondary_asr(delay_s=0.2, total=total))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert primary[0].in_flight.max == 1  # a second ~5 minute piece in flight only doubles each request
    assert secondary[0].in_flight.max == 1
    assert total.max == 2


# --- retries and failures -------------------------------------------------------------

def test_a_failed_piece_request_is_retried_until_it_succeeds(services, long_recording, config_root,
                                                             api_key_file, notifications, capsys):
    recording = long_recording(sentences(110))  # 3 pieces
    primary, secondary, polishing = services(primary=FakeAsr(fail_first={60: TRIES_PER_PIECE - 1}),
                                             secondary=secondary_asr(fail_first={5: 2}))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert capsys.readouterr().out == f"【{whole(range(110))}】\n"
    assert notifications == []
    assert primary[0].tries_of(60) == TRIES_PER_PIECE
    assert secondary[0].tries_of(5) == 3
    assert len(primary[1].requests) == 3 + TRIES_PER_PIECE - 1


def test_primary_failing_for_one_piece_after_its_retries(services, long_recording, config_root, api_key_file,
                                                         notifications, capsys):
    parts = sentences(110)  # 617 s: 3 pieces
    recording = long_recording(parts)
    primary, secondary, polishing = services(primary=FakeAsr(fail_for={60}))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert primary[0].tries_of(60) == TRIES_PER_PIECE
    assert len(notifications) == 1
    message = notifications[0][1]
    assert "primary ASR service failed for 1 of 3 pieces (each tried 4 times)" in message
    assert "piece boom" in message and "Their text is missing; typing the other pieces." in message
    (start, end), = spans(message)
    assert start <= sentence_start_s(parts, 60) < end  # names the failed piece's time range
    assert (config_root / "errors.log").read_text(encoding="utf-8").count("piece boom") == 1
    numbers = numbers_in(capsys.readouterr().out)
    assert 60 not in numbers and numbers == sorted(numbers) and numbers[0] == 0 and numbers[-1] == 109
    assert len(polishing[1].requests) == 1
    assert records(config_root)[0]["failed_step"] == "primary_asr_pieces"


def test_primary_failing_for_every_piece_types_nothing(services, long_recording, config_root, api_key_file,
                                                       notifications, capsys):
    recording = long_recording(sentences(60))  # 2 pieces
    primary, secondary, polishing = services(primary=FakeAsr(fail_for=set(range(60))))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 1

    assert capsys.readouterr().out == ""
    assert len(primary[1].requests) == 2 * TRIES_PER_PIECE
    assert polishing[1].requests == []
    assert len(notifications) == 1
    assert "failed for 2 of 2 pieces (each tried 4 times): HTTP 500" in notifications[0][1]
    assert "(all pieces)" in notifications[0][1] and "Nothing was typed." in notifications[0][1]
    assert records(config_root)[0]["failed_step"] == "primary_asr"


def test_primary_timing_out_for_one_piece(services, long_recording, config_root, api_key_file, notifications,
                                          capsys, monkeypatch):
    monkeypatch.setattr(asr, "ASR_TIMEOUT_S", SHORT_TIMEOUT_S)
    monkeypatch.setattr(asr, "ASR_TIMEOUT_S_PER_AUDIO_S", 0.0, raising=False)
    parts = sentences(60)  # 2 pieces
    recording = long_recording(parts)
    primary, secondary, polishing = services(primary=FakeAsr(slow_for={2}))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert primary[0].tries_of(2) == TRIES_PER_PIECE
    assert len(notifications) == 1
    message = notifications[0][1]
    assert f"no response within {SHORT_TIMEOUT_S:g} s" in message
    (start, end), = spans(message)
    assert start <= sentence_start_s(parts, 2) < end
    numbers = numbers_in(capsys.readouterr().out)
    assert numbers and 2 not in numbers and numbers[-1] == 59


def test_secondary_failing_for_one_piece_polishes_without_its_secondary_text(
        services, long_recording, config_root, api_key_file, notifications, capsys):
    recording = long_recording(sentences(60))  # 2 pieces
    primary, secondary, polishing = services(secondary=secondary_asr(fail_for={55}))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert capsys.readouterr().out == f"【{whole(range(60))}】\n"
    (request,) = polishing[1].requests
    english = user_message(request).split("\n")[1]
    assert english.startswith("English ASR: sentence 0.") and secondary_text(55) not in english
    assert len(notifications) == 1
    assert "secondary ASR service failed for 1 of 2 pieces" in notifications[0][1]
    assert "Polishing without the secondary ASR text of those pieces." in notifications[0][1]


def test_polish_failing_types_the_whole_primary_text(services, long_recording, config_root, api_key_file,
                                                     notifications, capsys):
    recording = long_recording(sentences(60))
    primary, secondary, polishing = services(polishing=FakePolish(status=500))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert capsys.readouterr().out == whole(range(60)) + "\n"
    assert len(polishing[1].requests) == 1  # Polish is not retried
    assert len(notifications) == 1
    assert notifications[0][1].startswith("Polishing endpoint failed: HTTP 500")
    assert records(config_root)[0]["failed_step"] == "polish"


def test_adjacent_failed_pieces_are_named_as_one_range(services, long_recording, config_root, api_key_file,
                                                       notifications, capsys):
    parts = sentences(220)  # 1233 s: 5 pieces
    recording = long_recording(parts)
    primary, secondary, polishing = services(primary=FakeAsr(fail_for={60, 110}))  # pieces 2 and 3

    run_cli(recording, config_root, api_key_file, primary, secondary, polishing)

    (start, end), = spans(notifications[0][1])
    assert start <= sentence_start_s(parts, 60) and sentence_start_s(parts, 110) < end


# --- timeouts -----------------------------------------------------------------------

def test_asr_timeout_grows_with_the_audio(services, long_recording, config_root, api_key_file, notifications,
                                          capsys, monkeypatch):
    monkeypatch.setattr(asr, "ASR_TIMEOUT_S", SHORT_TIMEOUT_S)
    monkeypatch.setattr(asr, "ASR_TIMEOUT_S_PER_AUDIO_S", 0.015, raising=False)  # a 289 s piece: 4.3 s
    recording = long_recording(sentences(50, speech_s=5.0, pause_s=0.76))  # 289 s, sent whole
    primary, secondary, polishing = services(primary=FakeAsr(slow_for={3}))  # answers after 3 s

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert notifications == []
    assert capsys.readouterr().out == f"【{whole(range(50))}】\n"


def test_short_recording_keeps_the_normal_asr_timeout(services, long_recording, config_root, api_key_file,
                                                      notifications, capsys, monkeypatch):
    monkeypatch.setattr(asr, "ASR_TIMEOUT_S", SHORT_TIMEOUT_S)
    monkeypatch.setattr(asr, "ASR_TIMEOUT_S_PER_AUDIO_S", 0.015, raising=False)  # 57 s: still 1 s
    recording = long_recording(sentences(10))
    primary, secondary, polishing = services(primary=FakeAsr(slow_for={3}))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 1

    assert len(notifications) == 1 and f"no response within {SHORT_TIMEOUT_S:g} s" in notifications[0][1]


def test_long_recording_polish_timeout_grows_with_the_text(services, long_recording, config_root, api_key_file,
                                                           notifications, capsys, monkeypatch):
    monkeypatch.setattr(polish, "POLISH_TIMEOUT_S", 0.5)
    monkeypatch.setattr(polish, "LONG_POLISH_BASE_S", 0.5, raising=False)
    monkeypatch.setattr(polish, "LONG_POLISH_S_PER_CHAR", 0.002, raising=False)  # 960 primary characters: 2.4 s in all
    recording = long_recording(sentences(60))  # 2 pieces
    primary, secondary, polishing = services(polishing=FakePolish(delay_s=1.5))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert capsys.readouterr().out == f"【{whole(range(60))}】\n"
    assert notifications == []


def test_recording_of_one_piece_keeps_the_normal_polish_timeout(services, long_recording, config_root,
                                                                api_key_file, notifications, capsys, monkeypatch):
    monkeypatch.setattr(polish, "POLISH_TIMEOUT_S", 0.5)
    monkeypatch.setattr(polish, "LONG_POLISH_BASE_S", 0.5, raising=False)
    monkeypatch.setattr(polish, "LONG_POLISH_S_PER_CHAR", 0.002, raising=False)
    recording = long_recording(sentences(50))  # 281 s: one piece
    primary, secondary, polishing = services(polishing=FakePolish(delay_s=1.5))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert capsys.readouterr().out == whole(range(50)) + "\n"
    assert len(notifications) == 1 and "no response within 0.5 s" in notifications[0][1]


def run_cli_with_stored_timeouts(recording, config_root, api_key_file, primary, secondary, polishing,
                                 **timeouts) -> int:
    """`votype transcribe` with only the stored Settings, timeouts included (R9)."""
    store(config_root, all_on(primary[1].base_url, secondary[1].base_url, polishing[1].base_url, api_key_file,
                              **timeouts))
    return cli.main(["--root", str(config_root), "transcribe", str(recording)])


def test_long_recording_polish_timeout_comes_from_the_stored_settings(services, long_recording, config_root,
                                                                     api_key_file, notifications, capsys):
    recording = long_recording(sentences(60))  # 2 pieces, 960 primary characters: 0.5 + 1.92 s
    primary, secondary, polishing = services(polishing=FakePolish(delay_s=1.5))

    assert run_cli_with_stored_timeouts(recording, config_root, api_key_file, primary, secondary, polishing,
                                        polish_timeout_s=0.5, long_polish_base_s=0.5,
                                        long_polish_s_per_char=0.002) == 0

    assert capsys.readouterr().out == f"【{whole(range(60))}】\n"
    assert notifications == []


def test_long_recording_polish_times_out_by_the_stored_settings(services, long_recording, config_root,
                                                                api_key_file, notifications, capsys):
    recording = long_recording(sentences(60))  # 2 pieces
    primary, secondary, polishing = services(polishing=FakePolish(delay_s=1.5))

    assert run_cli_with_stored_timeouts(recording, config_root, api_key_file, primary, secondary, polishing,
                                        long_polish_base_s=0.5, long_polish_s_per_char=0.0) == 0

    assert capsys.readouterr().out == whole(range(60)) + "\n"
    assert len(notifications) == 1 and "no response within 0.5 s" in notifications[0][1]


# --- Training data and Short Transcript ---------------------------------------------

def test_one_csv_row_per_recording_with_the_joined_texts(services, long_recording, config_root, api_key_file,
                                                         capsys):
    recording = long_recording(sentences(110))
    primary, secondary, polishing = services()

    run_cli(recording, config_root, api_key_file, primary, secondary, polishing)

    rows = records(config_root)
    assert len(rows) == 1
    row = rows[0]
    assert row["audio_path"] == str(recording.resolve())
    assert row["primary_asr"] == whole(range(110))
    assert row["secondary_asr"] == " ".join(secondary_text(k) for k in range(110))
    assert row["polished"] == capsys.readouterr().out.strip()
    assert (row["post_processor"], row["failed_step"], row["polish"]) == ("test-model", "", "on")


def test_long_recording_with_a_short_primary_text_is_a_short_transcript(services, long_recording, config_root,
                                                                       api_key_file, capsys):
    recording = long_recording([("speech", 0, 1.0), ("pause", 300.0), ("speech", 1, 1.0)])
    primary, secondary, polishing = services(primary=FakeAsr(text=lambda k: "好"))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert capsys.readouterr().out == "好好\n"
    assert polishing[1].requests == []
    assert records(config_root)[0]["polish"] == "short"


def test_silent_piece_adds_nothing_to_either_text(services, long_recording, config_root, api_key_file, capsys):
    parts = sentences(10) + [("pause", 600.0)] + sentences(10, first=10)  # the middle piece hears only a pause
    recording = long_recording(parts)
    primary, secondary, polishing = services()

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert len(primary[0].durations) == 3
    assert capsys.readouterr().out == f"【{whole(range(20))}】\n"  # no "。" from the pause
    assert HALLUCINATION not in records(config_root)[0]["secondary_asr"]  # Whisper's pause sentence is dropped


def test_short_piece_inside_a_long_recording_is_polished_with_the_rest(services, long_recording, config_root,
                                                                       api_key_file, capsys):
    parts = sentences(50) + [("pause", 20.0), ("speech", 99, 1.0)]  # the last piece holds only sentence 99
    recording = long_recording(parts)
    short_last = FakeAsr(text=lambda k: "好的" if k == 99 else sentence_text(k))
    primary, secondary, polishing = services(primary=short_last)

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert len(primary[0].durations) == 2
    assert capsys.readouterr().out == f"【{whole(range(50))}好的】\n"
    assert len(polishing[1].requests) == 1


# --- Polish off ---------------------------------------------------------------------

@pytest.fixture
def polish_off(config_root, monkeypatch):
    """Factory: polish_off(single_url, other_url) stores Polish off with the primary as the single ASR."""
    monkeypatch.setattr(chinese, "to_simplified", lambda text: text)  # the sandbox has no libopencc

    def store(single_url, other_url):
        settings.save(ConfigRoot(config_root), settings.Settings(
            primary_asr=single_url, secondary_asr=other_url, secondary_asr_on=True))  # Polish off

    return store


def run_polish_off(recording, config_root) -> int:
    return cli.main(["--root", str(config_root), "transcribe", str(recording)])


def test_polish_off_long_recording_is_typed_in_full(fake_service, polish_off, long_recording, config_root,
                                                    notifications, capsys):
    single, other = FakeAsr(), FakeAsr()
    polish_off(fake_service(single).base_url, fake_service(other).base_url)
    recording = long_recording(sentences(60) + [("pause", 600.0)] + sentences(5, first=60))  # piece 3: a pause

    assert run_polish_off(recording, config_root) == 0

    assert capsys.readouterr().out == whole(range(65)) + "\n"  # the silent piece adds no "。"
    assert len(single.durations) == 4 and other.durations == []
    assert notifications == []


def test_polish_off_single_asr_failing_for_one_piece(fake_service, polish_off, long_recording, config_root,
                                                     notifications, capsys):
    single = FakeAsr(fail_for={3})
    polish_off(fake_service(single).base_url, fake_service(FakeAsr()).base_url)
    recording = long_recording(sentences(60))  # 2 pieces

    assert run_polish_off(recording, config_root) == 0

    assert single.tries_of(3) == TRIES_PER_PIECE
    assert len(notifications) == 1 and "failed for 1 of 2 pieces (each tried 4 times)" in notifications[0][1]
    numbers = numbers_in(capsys.readouterr().out)
    assert numbers and 3 not in numbers and numbers[-1] == 59
    assert records(config_root)[0]["failed_step"] == "single_asr_pieces"
