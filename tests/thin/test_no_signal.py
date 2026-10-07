"""No signal: a Recording whose samples are all exactly zero means the microphone delivered nothing.

Incident 2026-10-02 21:10-21:25: the wireless transmitter was off, the receiver stayed plugged in,
and every Recording was digital zero. Votype typed nothing and said nothing. A quiet room is never
exactly zero (the quietest real Recording that day: RMS 16, peak 165), so the rule is exact.

| Recording                 | requests | typed   | reported                 | CSV failed_step |
|---------------------------|----------|---------|--------------------------|-----------------|
| all samples zero          | none     | nothing | once: no signal          | no_signal       |
| low noise floor (silence) | as usual | nothing | nothing (silence)        | ""              |

votype runs as a process (`votype transcribe`) in a RealSession: its real notify-send reaches the session's
notification server, read back after a barrier (tests/real_session.py).
"""

import random

import pytest

from tests import settings_db
from tests.fake_http import LONG_PRIMARY, asr_reply, polish_reply
from tests.real_session import SAMPLE_RATE, write_wav
from tests.transcribe_run import ERRORS_LOG, csv_records, run_transcribe, service_flags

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


def run_cli(session, recording, config_root, api_key_file, services):
    """settings.db: the three services on, keeping a Polish switch the test stored; the same services named
    by flags."""
    primary, secondary, polishing = services
    stored = settings_db.read_rows(config_root) or {}
    polish = stored.get(settings_db.POLISH, settings_db.ON)
    rows = settings_db.all_on_rows(primary.base_url, secondary.base_url, polishing.base_url, api_key_file,
                                   polish=polish)
    return run_transcribe(session, config_root, recording, rows=rows,
                          flags=service_flags(primary, secondary, polishing, api_key_file))


def requests_made(services) -> int:
    return sum(len(service.requests) for service in services)


@pytest.mark.parametrize("polish", ["on", "off"], ids=["polish-on", "polish-off"])
def test_all_zero_recording_is_reported_once_and_sends_nothing(polish, tmp_path, config_root, api_key_file,
                                                               services, real_desktop):
    settings_db.write_rows(config_root, primary_asr="http://127.0.0.1:1/v1", polish=polish)
    recording = write_wav(tmp_path / "dead-mic.wav", zeros(2.1))

    result = run_cli(real_desktop, recording, config_root, api_key_file, services)

    assert result.returncode != 0  # and no crash (Traceback, panic): votype_cmd.run checks it
    assert result.stdout == ""
    assert requests_made(services) == 0
    notifications = real_desktop.notifications_before_barrier()
    assert len(notifications) == 1, notifications
    body = notifications[0].body
    assert NO_SIGNAL_MESSAGE in body and "Nothing was typed" in body
    assert body in (config_root / ERRORS_LOG).read_text(encoding="utf-8")
    row = csv_records(config_root)[-1]
    assert row["failed_step"] == "no_signal"
    assert row["primary_asr"] == row["secondary_asr"] == row["polished"] == ""
    assert row["polish"] == polish
    assert recording.exists()  # still Training data: kept like every other Recording


def test_low_noise_silence_is_not_no_signal(tmp_path, config_root, api_key_file, fake_service, real_desktop):
    primary, secondary, polishing = (fake_service(asr_reply("")), fake_service(asr_reply("you")),
                                     fake_service(polish_reply("润色。")))
    recording = write_wav(tmp_path / "quiet-room.wav", room_noise(1.2))

    result = run_cli(real_desktop, recording, config_root, api_key_file, (primary, secondary, polishing))

    assert result.returncode == 0
    assert result.stdout.strip() == ""
    assert real_desktop.notifications_before_barrier() == []
    assert not (config_root / ERRORS_LOG).exists()
    assert len(primary.requests) == 1 and len(secondary.requests) == 1
    assert polishing.requests == []
    assert csv_records(config_root)[-1]["failed_step"] == ""


def test_a_single_non_zero_sample_counts_as_signal(tmp_path, config_root, api_key_file, services, real_desktop):
    samples = zeros(1.0)
    samples[-1] = 1
    recording = write_wav(tmp_path / "almost-zero.wav", samples)

    result = run_cli(real_desktop, recording, config_root, api_key_file, services)

    assert result.returncode == 0
    assert result.stdout.strip() == "润色。"
    assert real_desktop.notifications_before_barrier() == []
    assert not (config_root / ERRORS_LOG).exists()
    assert requests_made(services) == 3
