"""No signal: a Recording whose samples are all exactly zero means the microphone delivered nothing.

Incident 2026-10-02 21:10-21:25: the wireless transmitter was off, the receiver stayed plugged in,
and every Recording was digital zero. Votype typed nothing and said nothing. A quiet room is never
exactly zero (the quietest real Recording that day: RMS 16, peak 165), so the rule is exact.

| Recording                 | requests | typed   | reported                 | CSV failed_step |
|---------------------------|----------|---------|--------------------------|-----------------|
| all samples zero          | none     | nothing | once: no signal          | no_signal       |
| low noise floor (silence) | as usual | nothing | nothing (silence)        | ""              |
"""

import csv
import random

import pytest

from tests.thin.conftest import LONG_PRIMARY, SAMPLE_RATE, all_on, asr_reply, polish_reply, store, write_wav
from votype import cli, settings
from votype.config import ConfigRoot

NO_SIGNAL_MESSAGE = "Microphone delivered no signal"


def zeros(seconds: float) -> list[int]:
    return [0] * int(seconds * SAMPLE_RATE)


def room_noise(seconds: float) -> list[int]:
    """Like the quietest real Recording of 2026-10-02 (RMS ~16, peak ~165)."""
    rng = random.Random(20261002)
    samples = [round(rng.gauss(0, 16)) for _ in range(int(seconds * SAMPLE_RATE))]
    samples[len(samples) // 2] = 165
    return samples


@pytest.fixture
def services(fake_service):
    return (fake_service(asr_reply(LONG_PRIMARY)), fake_service(asr_reply("secondary text")),
            fake_service(polish_reply("润色。")))


def run_cli(recording, config_root, api_key_file, services):
    primary, secondary, polishing = services
    stored = settings.load(ConfigRoot(config_root))
    polish_enabled = stored.polish_enabled if stored else True  # keeps a Polish switch the test stored
    store(config_root, all_on(primary.base_url, secondary.base_url, polishing.base_url, api_key_file,
                              polish_enabled=polish_enabled))
    return cli.main([
        "--root", str(config_root), "transcribe", str(recording),
        "--primary-asr", primary.base_url, "--secondary-asr", secondary.base_url,
        "--polishing-endpoint", polishing.base_url, "--polishing-model", "test-model",
        "--api-key-file", str(api_key_file),
    ])


def rows(config_root) -> list[dict]:
    with open(config_root / "transcriptions.csv", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def requests_made(services) -> int:
    return sum(len(service.requests) for service in services)


@pytest.mark.parametrize("polish", [True, False], ids=["polish-on", "polish-off"])
def test_all_zero_recording_is_reported_once_and_sends_nothing(polish, tmp_path, config_root, api_key_file,
                                                               services, notifications, capsys):
    store(config_root, settings.Settings(primary_asr="http://127.0.0.1:1/v1", polish_enabled=polish))
    recording = write_wav(tmp_path / "dead-mic.wav", zeros(2.1))

    exit_code = run_cli(recording, config_root, api_key_file, services)

    assert exit_code != 0
    assert capsys.readouterr().out == ""
    assert requests_made(services) == 0
    assert len(notifications) == 1, notifications
    body = notifications[0][1]
    assert NO_SIGNAL_MESSAGE in body and "Nothing was typed" in body
    assert body in (config_root / "errors.log").read_text(encoding="utf-8")
    row = rows(config_root)[-1]
    assert row["failed_step"] == "no_signal"
    assert row["primary_asr"] == row["secondary_asr"] == row["polished"] == ""
    assert row["polish"] == ("on" if polish else "off")
    assert recording.exists()  # still Training data: kept like every other Recording


def test_low_noise_silence_is_not_no_signal(tmp_path, config_root, api_key_file, fake_service,
                                            notifications, capsys):
    primary, secondary, polishing = (fake_service(asr_reply("")), fake_service(asr_reply("you")),
                                     fake_service(polish_reply("润色。")))
    recording = write_wav(tmp_path / "quiet-room.wav", room_noise(1.2))

    exit_code = run_cli(recording, config_root, api_key_file, (primary, secondary, polishing))

    assert exit_code == 0
    assert capsys.readouterr().out.strip() == ""
    assert notifications == []
    assert len(primary.requests) == 1 and len(secondary.requests) == 1
    assert polishing.requests == []
    assert rows(config_root)[-1]["failed_step"] == ""


def test_a_single_non_zero_sample_counts_as_signal(tmp_path, config_root, api_key_file, services,
                                                   notifications, capsys):
    samples = zeros(1.0)
    samples[-1] = 1
    recording = write_wav(tmp_path / "almost-zero.wav", samples)

    assert run_cli(recording, config_root, api_key_file, services) == 0

    assert capsys.readouterr().out.strip() == "润色。"
    assert notifications == []
    assert requests_made(services) == 3
