"""Recorder: one subprocess (pw-record by default) per Recording.

The recorder must never outlive the daemon. Each child gets PR_SET_PDEATHSIG, so
the kernel sends it SIGTERM when the daemon dies, even by SIGKILL. PDEATHSIG fires
when the *thread* that forked the child exits, so all children are forked from
one long-lived owner thread instead of short-lived socket handler threads.
"""

import ctypes
import os
import queue
import signal
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

PW_RECORD_ARGV = ["pw-record", "--format=s16", "--rate=16000", "--channels=1"]
START_CHECK_S = 0.3  # a recorder that cannot open the microphone exits within this time
STOP_TIMEOUT_S = 3.0
STDERR_LIMIT = 500
PR_SET_PDEATHSIG = 1


class RecorderError(Exception):
    """The recorder could not start."""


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

    @property
    def pid(self) -> int:
        return self.process.pid

    def stop(self) -> None:
        """SIGTERM (pw-record then finalizes the WAV header), SIGKILL if it does not exit."""
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=self.stop_timeout_s)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.process.stderr:
            self.process.stderr.close()


class SubprocessRecorder:
    """Starts `argv + [output path]` as the recorder."""

    def __init__(self, argv: list[str] | None = None, stop_timeout_s: float = STOP_TIMEOUT_S) -> None:
        self._argv = list(argv or PW_RECORD_ARGV)
        self._stop_timeout_s = stop_timeout_s
        self._libc = ctypes.CDLL(None, use_errno=True)
        self._spawner = _SpawnThread()

    def start(self, output: Path) -> ActiveRecording:
        argv = self._argv + [str(output)]

        def spawn() -> subprocess.Popen:
            return subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                preexec_fn=_die_with_parent(os.getpid(), self._libc),
            )

        try:
            process = self._spawner.run(spawn)
        except FileNotFoundError as exc:
            raise RecorderError(f"recorder not found: {argv[0]}") from exc
        except OSError as exc:
            raise RecorderError(f"recorder could not start: {exc}") from exc
        try:
            returncode = process.wait(timeout=START_CHECK_S)
        except subprocess.TimeoutExpired:
            return ActiveRecording(process, self._stop_timeout_s)
        stderr = process.stderr.read()[:STDERR_LIMIT].decode("utf-8", "replace").strip()
        process.stderr.close()
        raise RecorderError(f"{argv[0]} exited with code {returncode}: {stderr or 'no error output'}")
