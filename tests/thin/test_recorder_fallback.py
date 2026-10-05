"""The recorder: pw-record when installed, else arecord, as the old version chose at each Recording.

Old voice_input.py:422-446 (`git show 0325bf6^`): pw-record if it is on PATH, else arecord with
`-f S16_LE -r 16000 -c 1 -t wav`, else "no recorder binary found (pw-record or arecord)". Both real
recorders finish the WAV header and exit 1 after SIGTERM (pw-record 1.0.5 and arecord 1.2.9, measured
2026-10-05), so a stop is normal for either.

Stand-ins for both live in tests/thin/fake_bin (the sandbox has neither, and its /tmp is noexec).
"""

import json
import wave
from pathlib import Path

import pytest

from votype.recorder import RecorderError, SubprocessRecorder

REPO_ROOT = Path(__file__).resolve().parents[2]
FAKE_BIN = Path(__file__).resolve().parent / "fake_bin"


@pytest.fixture
def recorder_log(tmp_path, monkeypatch) -> Path:
    log = tmp_path / "recorders.jsonl"
    monkeypatch.setenv("VOTYPE_FAKE_RECORDER_LOG", str(log))
    monkeypatch.chdir(REPO_ROOT)
    return log


def started_recorders(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def test_arecord_records_when_pw_record_is_missing(recorder_log, path_with, tmp_path):
    path_with(FAKE_BIN / "alsa")
    output = tmp_path / "recording.wav"

    active = SubprocessRecorder().start(output)
    active.stop()  # arecord's exit 1 after SIGTERM is a normal stop

    assert started_recorders(recorder_log) == [
        {"name": "arecord", "argv": ["-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "wav", str(output)]},
    ]
    with wave.open(str(output)) as wav:
        assert wav.getnframes() > 0


def test_pw_record_is_preferred_when_both_are_installed(recorder_log, path_with, tmp_path):
    path_with(FAKE_BIN / "pipewire", FAKE_BIN / "alsa")
    output = tmp_path / "recording.wav"

    SubprocessRecorder().start(output).stop()

    assert started_recorders(recorder_log) == [
        {"name": "pw-record", "argv": ["--format=s16", "--rate=16000", "--channels=1", str(output)]},
    ]


def test_the_recorder_is_chosen_at_each_recording(recorder_log, path_with, tmp_path):
    """Old voice_input.py:421: checked at runtime, so installing or removing PipeWire needs no restart."""
    recorder = SubprocessRecorder()
    path_with(FAKE_BIN / "alsa")
    recorder.start(tmp_path / "first.wav").stop()
    path_with(FAKE_BIN / "pipewire", FAKE_BIN / "alsa")
    recorder.start(tmp_path / "second.wav").stop()

    assert [entry["name"] for entry in started_recorders(recorder_log)] == ["arecord", "pw-record"]


def test_no_recorder_installed_is_a_clear_error(recorder_log, path_with, tmp_path):
    path_with(tmp_path / "empty-bin")

    with pytest.raises(RecorderError, match=r"neither pw-record \(PipeWire\) nor arecord \(ALSA\)"):
        SubprocessRecorder().start(tmp_path / "recording.wav")

    assert not recorder_log.exists()
