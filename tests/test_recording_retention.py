"""Recording retention: keep every recording until the total size exceeds the cap,
then delete the oldest ones first until the total is back under the cap."""
import os
import time

import voice_input


def _make(dir_, name, size, age_s):
    p = dir_ / name
    p.write_bytes(b"\0" * size)
    t = time.time() - age_s
    os.utime(p, (t, t))
    return p


def test_keeps_old_recordings_under_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(voice_input, "CONFIG_DIR", tmp_path)
    old = _make(tmp_path, "recording_old.wav", 100, age_s=90 * 24 * 3600)
    voice_input._cleanup_old_recordings(max_total_bytes=1000)
    assert old.exists()


def test_deletes_oldest_first_until_under_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(voice_input, "CONFIG_DIR", tmp_path)
    oldest = _make(tmp_path, "recording_a.wav", 400, age_s=300)
    middle = _make(tmp_path, "recording_b.wav", 400, age_s=200)
    newest = _make(tmp_path, "recording_c.wav", 400, age_s=100)
    voice_input._cleanup_old_recordings(max_total_bytes=1000)
    assert not oldest.exists()
    assert middle.exists() and newest.exists()


def test_ignores_non_recording_files(tmp_path, monkeypatch):
    monkeypatch.setattr(voice_input, "CONFIG_DIR", tmp_path)
    other = _make(tmp_path, "state.db", 5000, age_s=300)
    rec = _make(tmp_path, "recording_a.wav", 10, age_s=300)
    voice_input._cleanup_old_recordings(max_total_bytes=1000)
    assert other.exists() and rec.exists()


def test_default_cap_is_10_gib():
    import inspect
    default = inspect.signature(voice_input._cleanup_old_recordings).parameters["max_total_bytes"].default
    assert default == 10 * 1024 ** 3
