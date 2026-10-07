"""The recorder: pw-record when installed, else arecord, as the old version chose at each Recording. Black-box:
the real daemon records the session's virtual microphone with the real recorders, under strace.

Old voice_input.py:422-446 (`git show 0325bf6^`): pw-record if it is on PATH, else arecord with
`-f S16_LE -r 16000 -c 1 -t wav`, else "no recorder binary found (pw-record or arecord)". Both real
recorders finish the WAV header and exit 1 after SIGTERM (pw-record 1.0.5 and arecord 1.2.9, measured
2026-10-05), so a stop is normal for either: no "Recording interrupted/failed" report.

The daemon's PATH is a directory linking every program on the session's PATH except the recorders a test
leaves out (arecord records through PipeWire's ALSA plugin). strace shows which recorder it started.
"""

import re
import shutil
import wave

from tests import daemon_protocol
from tests.blackbox_daemon import children, daemons  # noqa: F401 - fixture
from tests.dictation import assert_nothing_reported, only_notification, path_without, start_votype
from tests.exec_trace import ExecTrace

RECORDERS = ("pw-record", "arecord")
PW_RECORD_ARGS = ["--format=s16", "--rate=16000", "--channels=1"]
ARECORD_ARGS = ["-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "wav"]
NO_RECORDER = re.compile(r"neither pw-record \(PipeWire\) nor arecord \(ALSA\)")


def started_recorders(trace: ExecTrace) -> list[dict]:
    return [{"name": call.name, "argv": list(call.args)} for call in trace.execs() if call.name in RECORDERS]


def recording_votype(real_desktop, tmp_path, daemons, fake_service, *missing):  # noqa: F811
    env = path_without(real_desktop.env, tmp_path / "bin", *missing)
    votype = start_votype(real_desktop, tmp_path, daemons, fake_service, env=env,
                          trace=ExecTrace(tmp_path / "exec.txt"))
    votype.say("", primary="")  # the fake primary ASR hears nothing: nothing to polish or type
    return votype


def programs(tmp_path) -> set[str]:
    return {path.name for path in (tmp_path / "bin").iterdir()}


def test_arecord_records_when_pw_record_is_missing(real_desktop, tmp_path, daemons, fake_service):  # noqa: F811
    votype = recording_votype(real_desktop, tmp_path, daemons, fake_service, "pw-record")
    assert "arecord" in programs(tmp_path) and "pw-record" not in programs(tmp_path)

    dictation = votype.dictate()  # `votype stop` exits 0: arecord's exit 1 after SIGTERM is a normal stop

    assert started_recorders(votype.trace) == [
        {"name": "arecord", "argv": [*ARECORD_ARGS, str(dictation.recording)]},
    ]
    assert sorted(votype.root.glob("recording_*.wav")) == [dictation.recording]
    with wave.open(str(dictation.recording)) as wav:
        assert wav.getnframes() > 0
    assert_nothing_reported(votype)


def test_pw_record_is_preferred_when_both_are_installed(real_desktop, tmp_path, daemons, fake_service):  # noqa: F811
    assert shutil.which("pw-record", path=real_desktop.env["PATH"]) and shutil.which(
        "arecord", path=real_desktop.env["PATH"])
    votype = recording_votype(real_desktop, tmp_path, daemons, fake_service)

    dictation = votype.dictate()

    assert started_recorders(votype.trace) == [
        {"name": "pw-record", "argv": [*PW_RECORD_ARGS, str(dictation.recording)]},
    ]
    assert_nothing_reported(votype)


def test_the_recorder_is_chosen_at_each_recording(real_desktop, tmp_path, daemons, fake_service):  # noqa: F811
    """Old voice_input.py:421: checked at runtime, so installing or removing PipeWire needs no restart."""
    votype = recording_votype(real_desktop, tmp_path, daemons, fake_service, "pw-record")
    traced = votype.daemon
    assert traced.pid in children(traced.process.pid)  # strace's own child (the launcher execs votype)
    assert daemon_protocol.peer_pid(votype.root) == traced.pid

    votype.dictate()
    (tmp_path / "bin" / "pw-record").symlink_to(shutil.which("pw-record", path=real_desktop.env["PATH"]))
    votype.dictate()

    assert [recorder["name"] for recorder in started_recorders(votype.trace)] == ["arecord", "pw-record"]
    assert traced.process.poll() is None
    assert daemon_protocol.peer_pid(votype.root) == traced.pid  # the same daemon process
    assert_nothing_reported(votype)


def test_no_recorder_installed_is_a_clear_error(real_desktop, tmp_path, daemons, fake_service):  # noqa: F811
    votype = recording_votype(real_desktop, tmp_path, daemons, fake_service, *RECORDERS)
    assert not set(RECORDERS) & programs(tmp_path) and "notify-send" in programs(tmp_path)

    started = votype.run("start")

    assert started.returncode == 1, (started.stdout, started.stderr)
    assert started.stdout.startswith("Recording failed to start: ") and NO_RECORDER.search(started.stdout), started
    reported = only_notification(votype)
    assert reported.body.startswith("Recording failed to start: ") and NO_RECORDER.search(reported.body), reported
    assert started_recorders(votype.trace) == []
    assert votype.status() == "idle"
