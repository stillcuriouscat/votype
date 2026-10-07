"""Every program a votype process (and everything it starts) runs, read from strace (no votype import).

    trace = ExecTrace(tmp_path / "exec.txt")
    daemon = start_daemon(root, out_dir, env=..., fault=trace)   # strace starts the daemon
    mark = trace.position()
    ... votype stop, wait until idle ...
    for call in trace.execs(since=mark): call.name, call.argv

strace follows every child (-f) and records each execve; only successful ones count. A process that
execs again keeps its first program: `kitty @ ...` execs kitten, which is still one `kitty @` call.
Strings are written as hex (-xx), so any byte in an argument comes back exactly.

With `connect_delay_us`, every connect() of the traced processes waits that long before it runs
(strace's inject=connect:delay_enter; connect must be traced too, or the injection does nothing).
"""

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

STRING_LIMIT = 1 << 20  # strace -s: no argument is cut short
# "PID   execve("path", ["argv0", ...], 0x... /* N vars */) = 0", maybe split into "<unfinished ...>" and
# "<... execve resumed>) = 0" when another process writes a line in between.
EXECVE_CALL = re.compile(r'^(\d+)\s+execve\("((?:\\x[0-9a-f]{2})*)", \[(.*?)\], ')
EXECVE_RESULT = re.compile(r'^(\d+)\s+(?:<\.\.\. execve resumed>.*|execve\(.*)\)\s+= (-?\d+)')  # padded to a column
HEX_STRING = re.compile(r'"((?:\\x[0-9a-f]{2})*)"')


def _unhex(text: str) -> str:
    return bytes.fromhex(text.replace("\\x", "")).decode("utf-8", "surrogateescape")


@dataclass(frozen=True)
class Exec:
    """One program a traced process ran: its pid, the executable's path and its argv."""

    pid: int
    path: str
    argv: tuple[str, ...]
    offset: int  # where its line starts in the trace file

    @property
    def name(self) -> str:
        return os.path.basename(self.argv[0]) if self.argv else os.path.basename(self.path)

    @property
    def args(self) -> tuple[str, ...]:
        return self.argv[1:]


@dataclass(frozen=True)
class ExecTrace:
    trace_file: Path
    connect_delay_us: int | None = None

    def wrap(self, argv: list[str]) -> list[str]:
        """argv run under strace (strace starts the process and follows its children); the same
        interface as votype_cmd.Fault, so start_daemon(fault=trace) and votype_cmd.run(fault=trace) work."""
        strace = shutil.which("strace")
        if strace is None:
            raise RuntimeError("strace is not installed")
        traced = ["-e", "trace=execve"]
        if self.connect_delay_us is not None:
            traced = ["-e", "trace=execve,connect", "-e",
                      f"inject=connect:delay_enter={self.connect_delay_us}"]
        return [strace, "-f", "-xx", "-s", str(STRING_LIMIT), "-e", "signal=none", "-o", str(self.trace_file),
                *traced, "--", *argv]

    def position(self) -> int:
        """The end of the trace so far: execs(since=position()) are the programs run from now on."""
        return self.trace_file.stat().st_size if self.trace_file.exists() else 0

    def _text(self) -> str:
        return self.trace_file.read_bytes().decode("ascii") if self.trace_file.exists() else ""

    def all_execs(self) -> list[Exec]:
        """Every successful execve in order, the traced process's own first one included."""
        started: dict[int, tuple[str, tuple[str, ...], int]] = {}  # pid -> the execve waiting for its result
        found: list[Exec] = []
        offset = 0
        for line in self._text().splitlines(keepends=True):
            call = EXECVE_CALL.match(line)
            if call:
                argv = tuple(_unhex(arg) for arg in HEX_STRING.findall(call[3]))
                started[int(call[1])] = (_unhex(call[2]), argv, offset)
            result = EXECVE_RESULT.match(line)
            if result and int(result[1]) in started:
                path, argv, at = started.pop(int(result[1]))
                if result[2] == "0":
                    found.append(Exec(int(result[1]), path, argv, at))
            offset += len(line.encode("ascii"))
        return sorted(found, key=lambda found_call: found_call.offset)  # in the order they started

    def execs(self, since: int = 0) -> list[Exec]:
        """The programs started from `since` on (a position()), one per process (its first successful
        execve), in order. The traced process itself (strace's child) is left out."""
        every = self.all_execs()
        traced = every[0].pid if every else None
        seen: set[int] = set()
        calls = []
        for call in every:
            if call.pid in seen:  # the same process ran another program (kitty -> kitten): one call
                continue
            seen.add(call.pid)
            if call.pid != traced and call.offset >= since:
                calls.append(call)
        return calls
