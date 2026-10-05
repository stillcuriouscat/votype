"""R1: a Recording of up to 60 minutes is transcribed completely and typed in full.

Votype cuts a long Recording at pauses into pieces of at most 60 s, sends each piece to the ASR
services and to Polish, and joins the texts in order. The fake ASR services here behave like the
real SenseVoice service: they reject audio longer than 300 s with HTTP 413 (before pieces existed,
every Recording over 5 minutes was rejected that way and nothing was typed).

The synthetic Recordings are "sentences" (square-wave bursts) separated by quiet pauses. Each
sentence encodes its number in its waveform, so a fake ASR service can say which sentences a piece
holds, in order, and whether a cut split one of them (the sentence touches the piece's edge).

Two policies wait for the user's decision (R1; Q3 and Q3b). Flip a constant to test the other one.
"""

import array
import csv
import io
import re
import threading
import time
import wave
from pathlib import Path

import pytest

from tests.thin.conftest import SAMPLE_RATE, store_services
from votype import asr, chinese, cli, polish, settings
from votype.config import ConfigRoot

# Q3: when the primary ASR service fails for some pieces (not all), the other pieces' text is typed.
TYPE_OTHER_PIECES_ON_PIECE_FAILURE = True
# Q3b: a short piece (under 15 characters) inside a long Recording is typed as is, without Polish.
SHORT_PIECE_TYPED_AS_IS = True

PIECE_MAX_S = 60.0
SERVICE_LIMIT_S = 300.0  # sensevoice.service --max-audio-seconds 300
PAUSE_AMPLITUDE = 20  # a quiet room's noise floor
SPEECH_THRESHOLD = 200
CHUNK = SAMPLE_RATE // 100  # 10 ms
SPLIT_MARK = "<split>"
SPAN = re.compile(r"(?:(\d+):)?(\d+):(\d\d)-(?:(\d+):)?(\d+):(\d\d)")
SHORT_TIMEOUT_S = 1.0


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


class FakeAsr:
    """A fake ASR service: text per decoded sentence, HTTP 413 above 300 s, optional failures/delays."""

    def __init__(self, text=sentence_text, fail_for=(), slow_for=(), delay_s=0.0, separator=""):
        self.text, self.fail_for, self.slow_for, self.delay_s = text, set(fail_for), set(slow_for), delay_s
        self.separator = separator  # between the sentences of one piece
        self.durations: list[float] = []
        self.in_flight = self.max_in_flight = 0
        self.lock = threading.Lock()

    def __call__(self, request):
        with self.lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            duration, found = decode(wav_of(request))
            with self.lock:
                self.durations.append(duration)
            time.sleep(self.delay_s)
            if duration > SERVICE_LIMIT_S:
                return 413, {"error": "audio duration exceeds configured limit"}
            numbers = {k for k, _ in found}
            if numbers & self.fail_for:
                return 500, {"error": "piece boom"}
            if numbers & self.slow_for:
                time.sleep(3 * SHORT_TIMEOUT_S)
            if not found:
                return 200, {"text": "。"}  # what an ASR service hears in a pause
            texts = [self.text(k) + (SPLIT_MARK if split else "") for k, split in found]
            return 200, {"text": self.separator.join(texts)}
        finally:
            with self.lock:
                self.in_flight -= 1


def user_message(request) -> str:
    return request.json()["messages"][1]["content"]


class FakePolish:
    """Polish reply: the primary text in 【】, so typed text shows which pieces were polished."""

    def __init__(self, fail_for=(), delay_s=0.0):
        self.fail_for, self.delay_s = set(fail_for), delay_s
        self.in_flight = self.max_in_flight = 0
        self.lock = threading.Lock()

    def __call__(self, request):
        with self.lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            time.sleep(self.delay_s)
            primary = user_message(request).split("\n")[0].removeprefix("Chinese ASR: ")
            if any(sentence_text(k) in primary for k in self.fail_for):
                return 500, {"error": "polish boom"}
            choice = {"message": {"role": "assistant", "content": f"【{primary}】"}, "finish_reason": "stop"}
            return 200, {"choices": [choice]}
        finally:
            with self.lock:
                self.in_flight -= 1


@pytest.fixture
def services(fake_service):
    """Factory: services(primary=FakeAsr(), secondary=FakeAsr(...), polishing=FakePolish()) -> fakes."""

    def start(primary=None, secondary=None, polishing=None):
        primary = primary or FakeAsr()
        secondary = secondary or FakeAsr(separator=" ", text=secondary_text)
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


# --- cutting at pauses, order -----------------------------------------------------

def test_five_minute_recording_is_typed_in_full_in_order(services, long_recording, config_root, api_key_file,
                                                         notifications, capsys):
    parts = sentences(60)  # 60 x 5.6 s + 1 s = 337 s: over the 300 s service limit
    recording = long_recording(parts)
    primary, secondary, polishing = services()

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    typed = capsys.readouterr().out
    assert numbers_in(typed) == list(range(60))
    assert SPLIT_MARK not in typed  # every cut fell in a pause: no sentence was split
    assert notifications == []
    for fake in (primary[0], secondary[0]):
        assert len(fake.durations) == 6
        assert all(d <= PIECE_MAX_S for d in fake.durations)
        assert sum(fake.durations) == pytest.approx(337.0, abs=0.05)  # no audio lost or doubled
    assert len(polishing[1].requests) == 6
    assert typed.count("【") == 6


def test_each_polish_request_holds_one_piece_with_its_secondary_text(services, long_recording, config_root,
                                                                     api_key_file, capsys):
    recording = long_recording(sentences(25))  # 141 s: 3 pieces
    primary, secondary, polishing = services()

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    messages = sorted((user_message(r) for r in polishing[1].requests), key=lambda m: numbers_in(m)[0])
    assert len(messages) == 3
    covered = []
    for message in messages:
        chinese, english = message.split("\n")
        numbers = numbers_in(chinese)
        assert english == "English ASR: " + " ".join(secondary_text(k) for k in numbers)
        covered += numbers
    assert covered == list(range(25))


def test_recording_of_60_s_or_less_is_sent_whole(services, long_recording, config_root, api_key_file, capsys):
    recording = long_recording(sentences(10, speech_s=5.0, pause_s=0.8))  # 59 s
    primary, secondary, polishing = services()

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    for service in (primary[1], secondary[1]):
        assert len(service.requests) == 1
        assert service.requests[0].multipart_fields()["file"] == recording.read_bytes()
    assert len(polishing[1].requests) == 1


def test_cut_lands_in_the_only_pause(services, long_recording, config_root, api_key_file, capsys):
    parts = [("speech", 0, 46.5), ("pause", 0.6), ("speech", 1, 22.0)]  # the pause is at 47.0-47.6 s
    recording = long_recording(parts)
    primary, secondary, polishing = services()

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    first, second = sorted(primary[0].durations, reverse=True)
    assert 47.0 <= first <= 47.6
    assert capsys.readouterr().out.strip() == f"【{sentence_text(0)}】【{sentence_text(1)}】"


def test_speech_without_any_pause_is_still_cut_into_pieces_of_at_most_60_s(services, long_recording,
                                                                          config_root, api_key_file, capsys):
    recording = long_recording([("speech", 0, 130.0)])
    primary, secondary, polishing = services()

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert len(primary[0].durations) == 3
    assert all(d <= PIECE_MAX_S for d in primary[0].durations)
    assert sum(primary[0].durations) == pytest.approx(131.0, abs=0.05)


def test_texts_are_joined_in_recording_order_when_later_pieces_answer_first(fake_service, long_recording,
                                                                            config_root, api_key_file, capsys):
    class EarlyPiecesSlow(FakeAsr):
        def __call__(self, request):
            _duration, found = decode(wav_of(request))
            time.sleep(0.3 if found and found[0][0] < 10 else 0.0)
            return super().__call__(request)

    recording = long_recording(sentences(40))  # 225 s: 4 pieces
    fakes = [EarlyPiecesSlow(), EarlyPiecesSlow(separator=" ", text=secondary_text), FakePolish()]
    primary, secondary, polishing = [(fake, fake_service(fake)) for fake in fakes]

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert numbers_in(capsys.readouterr().out) == list(range(40))


def test_english_words_at_a_cut_are_kept_apart(services, long_recording, config_root, api_key_file, capsys):
    recording = long_recording(sentences(15))  # 85 s: 2 pieces
    english = FakeAsr(text=lambda k: f"word{k}")  # pieces end and start with ASCII letters
    primary, secondary, polishing = services(primary=english)

    run_cli(recording, config_root, api_key_file, primary, secondary, polishing)

    row = records(config_root)[0]
    assert re.search(r"word\d+ word\d+", row["primary_asr"])  # the cut: a space, not "word9word10"


def test_one_hour_recording_is_typed_in_full(services, long_recording, config_root, api_key_file,
                                             notifications, capsys):
    parts = sentences(640)  # 640 x 5.6 s + 1 s = 3585 s, just under 60 minutes
    recording = long_recording(parts)
    primary, secondary, polishing = services()

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    typed = capsys.readouterr().out
    assert numbers_in(typed) == list(range(640))
    assert SPLIT_MARK not in typed
    assert notifications == []
    assert len(primary[0].durations) >= 60
    assert all(d <= PIECE_MAX_S for d in primary[0].durations)
    assert len(records(config_root)) == 1


# --- concurrency ------------------------------------------------------------------

def test_at_most_two_pieces_in_flight_per_asr_service_and_four_polish_requests(services, long_recording,
                                                                               config_root, api_key_file,
                                                                               capsys):
    recording = long_recording(sentences(70))  # 393 s: 7 pieces
    primary, secondary, polishing = services(FakeAsr(delay_s=0.2),
                                             FakeAsr(separator=" ", text=secondary_text, delay_s=0.2),
                                             FakePolish(delay_s=0.3))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert primary[0].max_in_flight == 2  # sensevoice.service serves at most 2 connections
    assert secondary[0].max_in_flight == 2
    assert polishing[0].max_in_flight == 4


# --- failures ---------------------------------------------------------------------

def test_primary_failing_for_one_piece(services, long_recording, config_root, api_key_file, notifications,
                                       capsys):
    parts = sentences(30)  # 169 s: 3 pieces
    recording = long_recording(parts)
    primary, secondary, polishing = services(primary=FakeAsr(fail_for={15}))

    code = run_cli(recording, config_root, api_key_file, primary, secondary, polishing)

    typed = capsys.readouterr().out
    assert len(notifications) == 1
    message = notifications[0][1]
    assert "primary ASR service failed for 1 of 3 pieces" in message and "piece boom" in message
    (start, end), = spans(message)
    assert start <= sentence_start_s(parts, 15) < end  # names the failed piece's time range
    assert (config_root / "errors.log").read_text(encoding="utf-8").count("piece boom") == 1
    if TYPE_OTHER_PIECES_ON_PIECE_FAILURE:
        assert code == 0
        numbers = numbers_in(typed)
        assert 15 not in numbers and numbers == sorted(numbers) and len(numbers) >= 15
        assert records(config_root)[0]["failed_step"] == "primary_asr_pieces"
    else:
        assert code == 1 and typed == ""


def test_primary_failing_for_every_piece_types_nothing(services, long_recording, config_root, api_key_file,
                                                       notifications, capsys):
    recording = long_recording(sentences(20))  # 113 s: 2 pieces
    primary, secondary, polishing = services(primary=FakeAsr(fail_for=set(range(20))))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 1

    assert capsys.readouterr().out == ""
    assert polishing[1].requests == []
    assert len(notifications) == 1
    assert "failed for 2 of 2 pieces: HTTP 500" in notifications[0][1]
    assert "(all pieces)" in notifications[0][1] and "Nothing was typed." in notifications[0][1]
    assert records(config_root)[0]["failed_step"] == "primary_asr"


def test_primary_timing_out_for_one_piece(services, long_recording, config_root, api_key_file, notifications,
                                          capsys, monkeypatch):
    monkeypatch.setattr(asr, "ASR_TIMEOUT_S", SHORT_TIMEOUT_S)
    parts = sentences(20)  # 113 s: 2 pieces
    recording = long_recording(parts)
    primary, secondary, polishing = services(primary=FakeAsr(slow_for={2}))

    code = run_cli(recording, config_root, api_key_file, primary, secondary, polishing)

    assert len(notifications) == 1
    message = notifications[0][1]
    assert f"no response within {SHORT_TIMEOUT_S:g} s" in message
    (start, end), = spans(message)
    assert start <= sentence_start_s(parts, 2) < end
    if TYPE_OTHER_PIECES_ON_PIECE_FAILURE:
        assert code == 0
        numbers = numbers_in(capsys.readouterr().out)
        assert numbers and 2 not in numbers and numbers[-1] == 19
    else:
        assert code == 1


def test_secondary_failing_for_one_piece_polishes_that_piece_from_the_primary_alone(
        services, long_recording, config_root, api_key_file, notifications, capsys):
    recording = long_recording(sentences(20))  # 2 pieces
    primary, secondary, polishing = services(secondary=FakeAsr(separator=" ", text=secondary_text, fail_for={18}))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert numbers_in(capsys.readouterr().out) == list(range(20))
    messages = [user_message(r) for r in polishing[1].requests]
    assert sorted("English ASR:" in m for m in messages) == [False, True]
    assert all("English ASR:" not in m for m in messages if sentence_text(18) in m)
    assert len(notifications) == 1
    assert "secondary ASR service failed for 1 of 2 pieces" in notifications[0][1]
    assert "Polishing the primary ASR text alone for those pieces." in notifications[0][1]


def test_polish_failing_for_one_piece_types_that_piece_unpolished(services, long_recording, config_root,
                                                                  api_key_file, notifications, capsys,
                                                                  monkeypatch):
    monkeypatch.setattr(polish, "POLISH_TIMEOUT_S", 5.0)
    recording = long_recording(sentences(30))  # 3 pieces
    primary, secondary, polishing = services(polishing=FakePolish(fail_for={1}))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    typed = capsys.readouterr().out.strip()
    assert numbers_in(typed) == list(range(30))
    assert typed.startswith(sentence_text(0))  # the first piece: primary text, not in 【】
    assert typed.count("【") == 2
    assert len(notifications) == 1
    assert "Polishing endpoint failed for 1 of 3 pieces" in notifications[0][1]
    assert "Using the primary ASR text unpolished for those pieces." in notifications[0][1]
    assert records(config_root)[0]["failed_step"] == "polish"


def test_adjacent_failed_pieces_are_named_as_one_range(services, long_recording, config_root, api_key_file,
                                                       notifications, capsys):
    parts = sentences(40)  # 225 s: 4 pieces
    recording = long_recording(parts)
    primary, secondary, polishing = services(primary=FakeAsr(fail_for={12, 22}))  # pieces 2 and 3

    run_cli(recording, config_root, api_key_file, primary, secondary, polishing)

    (start, end), = spans(notifications[0][1])
    assert start <= sentence_start_s(parts, 12) and sentence_start_s(parts, 22) < end


# --- Training data and Short Transcript ---------------------------------------------

def test_one_csv_row_per_recording_with_the_joined_texts(services, long_recording, config_root, api_key_file,
                                                         capsys):
    recording = long_recording(sentences(30))
    primary, secondary, polishing = services()

    run_cli(recording, config_root, api_key_file, primary, secondary, polishing)

    rows = records(config_root)
    assert len(rows) == 1
    row = rows[0]
    assert row["audio_path"] == str(recording.resolve())
    assert row["primary_asr"] == "".join(sentence_text(k) for k in range(30))
    assert row["secondary_asr"] == " ".join(secondary_text(k) for k in range(30))
    assert row["polished"] == capsys.readouterr().out.strip()
    assert (row["post_processor"], row["failed_step"], row["polish"]) == ("test-model", "", "on")


def test_long_recording_with_a_short_primary_text_is_a_short_transcript(services, long_recording, config_root,
                                                                       api_key_file, capsys):
    recording = long_recording([("speech", 0, 1.0), ("pause", 70.0), ("speech", 1, 1.0)])
    primary, secondary, polishing = services(primary=FakeAsr(text=lambda k: "好"))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert capsys.readouterr().out == "好好\n"
    assert polishing[1].requests == []
    assert records(config_root)[0]["polish"] == "short"


def test_silent_piece_adds_nothing_and_is_not_polished(services, long_recording, config_root, api_key_file,
                                                       capsys):
    parts = sentences(10) + [("pause", 75.0)] + sentences(10, first=10)  # a middle piece hears only a pause
    recording = long_recording(parts)
    primary, secondary, polishing = services()

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert numbers_in(capsys.readouterr().out) == list(range(20))
    assert len(primary[0].durations) == len(polishing[1].requests) + 1
    assert re.fullmatch(r"(【[^【】]+】)+", records(config_root)[0]["polished"])  # no "。" from the pause


def test_short_piece_inside_a_long_recording(services, long_recording, config_root, api_key_file, capsys):
    parts = sentences(10) + [("pause", 6.0), ("speech", 99, 1.0)]  # the last piece holds only sentence 99
    recording = long_recording(parts)
    short = FakeAsr(text=lambda k: "好的" if k == 99 else sentence_text(k))
    primary, secondary, polishing = services(primary=short)

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    typed = capsys.readouterr().out.strip()
    if SHORT_PIECE_TYPED_AS_IS:
        assert len(polishing[1].requests) == 1
        assert typed.endswith("】好的")
    else:
        assert len(polishing[1].requests) == 2
        assert typed.endswith("【好的】")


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
    recording = long_recording(sentences(60))  # 337 s

    assert run_polish_off(recording, config_root) == 0

    assert numbers_in(capsys.readouterr().out) == list(range(60))
    assert len(single.durations) == 6 and other.durations == []
    assert notifications == []


def test_polish_off_single_asr_failing_for_one_piece(fake_service, polish_off, long_recording, config_root,
                                                     notifications, capsys):
    polish_off(fake_service(FakeAsr(fail_for={3})).base_url, fake_service(FakeAsr()).base_url)
    recording = long_recording(sentences(20))  # 2 pieces

    code = run_polish_off(recording, config_root)

    assert len(notifications) == 1 and "failed for 1 of 2 pieces" in notifications[0][1]
    if TYPE_OTHER_PIECES_ON_PIECE_FAILURE:
        assert code == 0
        numbers = numbers_in(capsys.readouterr().out)
        assert numbers and 3 not in numbers and numbers[-1] == 19
        assert records(config_root)[0]["failed_step"] == "single_asr_pieces"
    else:
        assert code == 1
