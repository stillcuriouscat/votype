"""Recorder: one subprocess per Recording: pw-record, or arecord when PipeWire is not installed.

The recorder is chosen at each Recording, as the old version did: pw-record if it is on PATH (no
startup clipping, unlike arecord), else arecord. Both finish the WAV header and exit 1 on SIGTERM.

The recorder must never outlive the daemon. Each child gets PR_SET_PDEATHSIG, so
the kernel sends it SIGTERM when the daemon dies, even by SIGKILL. PDEATHSIG fires
when the *thread* that forked the child exits, so all children are forked from
one long-lived owner thread instead of short-lived socket handler threads.

The recorder's stderr goes to an anonymous temporary file, not a pipe: nobody reads it while
recording, and a full pipe would stall the recorder. It is read when the recorder fails to start
or stops on its own while recording, so the failure can be reported with the recorder's own words.

A stop is normal only when the recorder answers SIGTERM with pw-record's exit code for it. Any other
exit, also one that happens in the moment the recorder is stopped, is the recorder's failure.

start() returns, and the daemon says "recording", once the recorder has lived START_CHECK_S and captures
the microphone: the file holds more than the recorder's first buffer. The user starts to speak when
"recording" shows, so it must not come earlier (bd voice_input-e4n: on a starved CPU pw-record needed
longer than START_CHECK_S to connect to PipeWire and be linked to the microphone). The first buffer does
not count: PipeWire fills a stream's first buffer with zeros before the microphone's audio flows (measured
2026-10-07: 654 of 654 samples zero, then the microphone), and a Recording of only that buffer would be
reported as a dead microphone. A recorder that delivers no audio within FIRST_AUDIO_TIMEOUT_S (PipeWire
frozen) is still taken as recording, as before; its empty Recording is reported when it is stopped.
"""

import ctypes
import os
import queue
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Callable

PW_RECORD_ARGV = ["pw-record", "--format=s16", "--rate=16000", "--channels=1"]
ARECORD_ARGV = ["arecord", "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "wav"]
RECORDERS = (PW_RECORD_ARGV, ARECORD_ARGV)  # the first one on PATH records
START_CHECK_S = 0.3  # a recorder that cannot open the microphone exits within this time
FIRST_AUDIO_TIMEOUT_S = 2.0  # the longest wait for the microphone's audio; below the clients' 5 s reply timeout
START_POLL_S = 0.01
WAV_HEADER_BYTES = 44  # a WAV header with no audio: what pw-record and arecord write first
STOP_TIMEOUT_S = 3.0
STOPPED_RETURNCODE = 1  # after SIGTERM: pw-record 1.0.5 silently, arecord 1.2.9 too (measured 2026-10-05)
STDERR_LIMIT = 500
PR_SET_PDEATHSIG = 1


class RecorderError(Exception):
    """The recorder could not start, or it stopped on its own while recording."""


def installed_recorder() -> list[str]:
    """The argv of the first recorder in RECORDERS that is on PATH."""
    for argv in RECORDERS:
        if shutil.which(argv[0]):
            return argv
    raise RecorderError("no recorder installed: neither pw-record (PipeWire) nor arecord (ALSA) is on PATH")


def _stderr_tail(stderr: IO[bytes]) -> str:
    """The last STDERR_LIMIT bytes the recorder wrote (its final error), or a placeholder."""
    size = stderr.seek(0, os.SEEK_END)
    stderr.seek(max(0, size - STDERR_LIMIT))
    text = stderr.read().decode("utf-8", "replace").strip()
    return text or "no error output"


def _size(output: Path) -> int:
    """The Recording file's size; 0 before the recorder made it."""
    try:
        return output.stat().st_size
    except FileNotFoundError:
        return 0


def _die_with_parent(parent_pid: int, libc: ctypes.CDLL) -> Callable[[], None]:
    def preexec() -> None:
        libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM)
        if os.getppid() != parent_pid:  # parent already died before prctl took effect
            os._exit(1)
    return preexec


class _SpawnThread:
    """A daemon thread that lives as long as the process and runs every fork."""

    def __init__(self) -> None:
        self._jobs: queue.Queue = queue.Queue()
        threading.Thread(target=self._loop, name="recorder-spawner", daemon=True).start()

    def _loop(self) -> None:
        while True:
            job, done = self._jobs.get()
            try:
                done.put((job(), None))
            except BaseException as exc:  # handed back to the caller's thread
                done.put((None, exc))

    def run(self, job: Callable[[], subprocess.Popen]) -> subprocess.Popen:
        done: queue.Queue = queue.Queue(maxsize=1)
        self._jobs.put((job, done))
        result, error = done.get()
        if error is not None:
            raise error
        return result


@dataclass
class ActiveRecording:
    process: subprocess.Popen
    stop_timeout_s: float
    name: str
    stderr: IO[bytes]

    @property
    def pid(self) -> int:
        return self.process.pid

    def stop(self) -> None:
        """SIGTERM (pw-record then finalizes the WAV header), SIGKILL if it does not exit.

        Raises RecorderError unless the recorder exits with STOPPED_RETURNCODE after SIGTERM: it had
        already exited, exited with an error as it was stopped, or had to be killed.
        """
        with self.stderr:
            returncode = self.process.poll()
            if returncode is None:
                self.process.terminate()
                try:
                    returncode = self.process.wait(timeout=self.stop_timeout_s)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
                    raise RecorderError(f"{self.name} did not stop within {self.stop_timeout_s:g} s of SIGTERM "
                                        f"and was killed: {_stderr_tail(self.stderr)}") from None
                if returncode == STOPPED_RETURNCODE:
                    return
            raise RecorderError(f"{self.name} stopped while recording (exit code {returncode}): "
                                f"{_stderr_tail(self.stderr)}")


class SubprocessRecorder:
    """Starts `argv + [output path]` as the recorder; without argv, the installed recorder of the moment."""

    def __init__(self, argv: list[str] | None = None, stop_timeout_s: float = STOP_TIMEOUT_S) -> None:
        self._argv = list(argv) if argv else None
        self._stop_timeout_s = stop_timeout_s
        self._libc = ctypes.CDLL(None, use_errno=True)
        self._spawner = _SpawnThread()

    def start(self, output: Path) -> ActiveRecording:
        argv = (self._argv or installed_recorder()) + [str(output)]
        stderr = tempfile.TemporaryFile()

        def spawn() -> subprocess.Popen:
            return subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr,
                preexec_fn=_die_with_parent(os.getpid(), self._libc),
            )

        try:
            process = self._spawner.run(spawn)
        except FileNotFoundError as exc:
            stderr.close()
            raise RecorderError(f"recorder not found: {argv[0]}") from exc
        except OSError as exc:
            stderr.close()
            raise RecorderError(f"recorder could not start: {exc}") from exc
        started = time.monotonic()
        first_buffer_end = None  # the file's size once the recorder's first buffer is in it
        while True:
            try:
                returncode = process.wait(timeout=START_POLL_S)
                break
            except subprocess.TimeoutExpired:
                size = _size(output)
                if first_buffer_end is None and size > WAV_HEADER_BYTES:
                    first_buffer_end = size
                waited = time.monotonic() - started
                captures = first_buffer_end is not None and size > first_buffer_end
                if (captures and waited >= START_CHECK_S) or waited >= FIRST_AUDIO_TIMEOUT_S:
                    return ActiveRecording(process, self._stop_timeout_s, argv[0], stderr)
        with stderr:
            raise RecorderError(f"{argv[0]} exited with code {returncode}: {_stderr_tail(stderr)}")
