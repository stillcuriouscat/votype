"""The pre-release check's own logic (tests/gate/desktop_gate.py, tests/quota.py), on the real inputs that broke it.

Regressions from the pre-release check of 8090b59 (2026-10-05 22:52):
  - the gate stopped with "Polishing endpoint quota" because the expected primary-ASR failure named an
    unused port, 42923, that contains "429";
  - the settings page flow could not start `votype setup`: the gate copied tests/gui alone, so the
    checkout that tests/gui/votype.mjs derives from its own path (two levels up) had no tests/drivers.
"""

import subprocess
import sys
from pathlib import Path

from tests.gate import desktop_gate
from tests.quota import is_quota_error

REPO_ROOT = Path(__file__).resolve().parents[2]
# errors.log of that run, verbatim: the primary ASR service stored on an unused port.
PORT_42923 = ("2026-10-05 15:08:57 primary ASR service failed: request to "
              "http://127.0.0.1:42923/v1/audio/transcriptions failed: <urlopen error [Errno 111] "
              "Connection refused>. Nothing was typed.")
# How votype reports a quota error (votype/http_client.py: "HTTP <code> from <url>: <body>").
HTTP_429 = ('2026-10-05 15:08:57 Polishing endpoint failed: HTTP 429 from http://127.0.0.1:8317/v1/chat/completions: '
            '{"error":{"type":"usage_limit_reached","message":"The usage limit has been reached"}}. '
            'The primary ASR text was typed.')


def test_port_number_containing_429_is_not_a_quota_error():
    assert not is_quota_error(PORT_42923)


def test_recording_name_containing_429_is_not_a_quota_error():
    assert not is_quota_error("Recording failed: /home/u/.config/voice-input/recording_20261005_142901.wav is empty")


def test_http_429_is_a_quota_error():
    assert is_quota_error(HTTP_429)


def test_usage_limit_reached_without_status_is_a_quota_error():
    assert is_quota_error('Polishing endpoint failed: unexpected response: {"code": "usage_limit_reached"}')


def test_gui_scripts_copy_finds_the_setup_driver(tmp_path):
    gui = desktop_gate.copy_gui_scripts(REPO_ROOT, tmp_path)
    repo = gui.resolve().parents[1]  # tests/gui/votype.mjs: REPO = resolve(dirname(file), '../..')

    result = subprocess.run([sys.executable, "-m", "tests.drivers.setup_driver", "--help"], cwd=repo,
                            capture_output=True, text=True, timeout=60)

    assert (gui / "votype.mjs").is_file()
    assert result.returncode == 0, result.stdout + result.stderr


def test_gate_starts_the_way_the_pre_release_check_runs_it():
    """scripts/pre-release-check runs `python3 -m tests.gate.desktop_gate` from the checkout (/gate)."""
    result = subprocess.run([sys.executable, "-m", "tests.gate.desktop_gate"], cwd=REPO_ROOT,
                            capture_output=True, text=True, timeout=60)

    assert result.returncode == 1
    assert "usage: desktop_gate.py CANDIDATE_VERSION PRODUCTION_VERSION" in result.stderr


SECOND = 16000 * 2  # bytes of one second of the 16 kHz 16-bit mono capture


def test_a_capture_that_delivered_nothing_is_not_silence():
    """Regression (2026-10-05 23:52): parecord of the speaker's monitor returned 0 bytes within its
    1 s window, the gate took that for a silent speaker, and a video in the user's browser played
    over the fixture."""
    assert not desktop_gate.is_silent(b"")


def test_a_short_capture_is_not_silence():
    assert not desktop_gate.is_silent(b"\0" * (SECOND // 10))


def test_a_second_of_digital_zero_is_silence():
    assert desktop_gate.is_silent(b"\0" * SECOND)


def test_a_second_of_sound_is_not_silence():
    assert not desktop_gate.is_silent((1000).to_bytes(2, "little", signed=True) * (SECOND // 2))
