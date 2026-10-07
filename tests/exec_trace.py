"""Every program a traced process (and everything it starts) runs, read from strace (no votype import).

    trace = ExecTrace(tmp_path / "exec.txt")
    daemon = start_daemon(root, out_dir, env=..., fault=trace)   # or votype_cmd.run(..., fault=trace),
    mark = trace.position()                                       # or subprocess.run(trace.wrap(argv))
    ... votype stop, wait until idle ...
    for call in trace.execs(since=mark): call.name, call.args    # one per new process
    trace.started()                                               # every successful execve, in order
    trace.calls()                                                 # every execve, failed ones too

strace follows every child (-f) and records each execve with its result. Strings are written as hex (-xx)
and in full (-s), so any byte of an argument comes back exactly. Under load strace splits a call in two
("<unfinished ...>", then "<... execve resumed>") when another process writes a line in between, and pads
the result to a column: both are read as one call.

With `detach`, strace lets a child go the moment it runs a new program (-b execve; its line ends in
"<detached ...>", result "detached"): it never follows a started daemon for long, and a command that
starts a detached daemon ends when the command does.

With `connect_delay_us`, every connect() of the traced processes waits that long before it runs
(strace's inject=connect:delay_enter; connect must be traced too, or the injection does nothing).
"""

import os
import re
from dataclasses import dataclass
from pathlib import Path

from tests.votype_cmd import strace_path

STRING_LIMIT = 1 << 20  # strace -s: no argument is cut short
LINE = re.compile(r"^(\d+)\s+(.*)$")
CALL = re.compile(r'^execve\("((?:\\x[0-9a-f]{2})*)", \[(.*?)\], ')
RESULT = re.compile(r"\)\s*= (-?\d+|\?)")
HEX_STRING = re.compile(r'"((?:\\x[0-9a-f]{2})*)"')
RESUMED = "<... execve resumed>"
UNFINISHED = "<unfinished ...>"
DETACHED = "<detached ...>"


def _unhex(text: str) -> str:
    return bytes.fromhex(text.replace("\\x", "")).decode("utf-8", "surrogateescape")


@dataclass(frozen=True)
class ExecCall:
    """One execve: the pid, the executable's path, argv, and its result: "ok" (= 0), "detached" (it
    succeeded and strace let the new program go, -b execve) or "failed" (= -1 ENOENT, ...)."""

    pid: int
    path: str
    argv: tuple[str, ...]
    result: str
    offset: int  # where its first line starts in the trace file

    @property
    def succeeded(self) -> bool:
        return self.result in ("ok", "detached")

    @property
    def program(self) -> str:
        """The basename of the executable's path."""
        return os.path.basename(self.path)

    @property
    def name(self) -> str:
        """The basename of argv[0] (of the path when argv is empty)."""
        return os.path.basename(self.argv[0]) if self.argv else self.program

    @property
    def args(self) -> tuple[str, ...]:
        return self.argv[1:]


def _result(rest: str) -> str:
    if rest.rstrip().endswith(DETACHED):
        return "detached"
    found = RESULT.search(rest)
    return "ok" if found and found[1] == "0" else "failed"


@dataclass(frozen=True)
class ExecTrace:
    trace_file: Path
    detach: bool = False
    connect_delay_us: int | None = None

    def wrap(self, argv: list[str]) -> list[str]:
        """argv run under strace (strace starts the process and follows its children); the same interface as
        votype_cmd.Fault, so start_daemon(fault=trace) and votype_cmd.run(fault=trace) work."""
        traced = ["-e", "trace=execve"]
        if self.connect_delay_us is not None:
            traced = ["-e", "trace=execve,connect", "-e", f"inject=connect:delay_enter={self.connect_delay_us}"]
        return [strace_path(), "-f", *(["-b", "execve"] if self.detach else []), "-xx", "-s", str(STRING_LIMIT),
                "-e", "signal=none", "-o", str(self.trace_file), *traced, "--", *argv]

    def position(self) -> int:
        """The end of the trace so far: execs(since=position()) are the programs run from now on."""
        return self.trace_file.stat().st_size if self.trace_file.exists() else 0

    def calls(self) -> list[ExecCall]:
        """Every execve in the trace (failed ones too), in the order they started."""
        text = self.trace_file.read_bytes().decode("ascii", "replace") if self.trace_file.exists() else ""
        pending: dict[int, tuple[str, tuple[str, ...], int]] = {}  # pid -> the call waiting for its result
        found: list[ExecCall] = []
        offset = 0
        for line in text.splitlines(keepends=True):
            at, offset = offset, offset + len(line)
            matched = LINE.match(line.rstrip("\n"))
            if not matched:
                continue
            pid, rest = int(matched[1]), matched[2]
            call = CALL.match(rest)
            if call:
                started = (_unhex(call[1]), tuple(_unhex(arg) for arg in HEX_STRING.findall(call[2])), at)
                rest = rest[call.end():]
            elif rest.startswith(RESUMED) and pid in pending:
                started = pending.pop(pid)
                rest = rest.removeprefix(RESUMED)
            else:
                continue
            if rest.rstrip().endswith(UNFINISHED):
                pending[pid] = started
                continue
            path, argv, start = started
            found.append(ExecCall(pid, path, argv, _result(rest), start))
        return sorted(found, key=lambda execve: execve.offset)

    def started(self) -> list[ExecCall]:
        """The execve calls that succeeded, in the order they started."""
        return [call for call in self.calls() if call.succeeded]

    def execs(self, since: int = 0) -> list[ExecCall]:
        """The programs started from `since` on (a position()), one per process (its first successful
        execve: kitty that execs kitten is one `kitty` call), in order. The traced process itself (strace's
        child) is left out."""
        every = self.started()
        traced = every[0].pid if every else None
        seen: set[int] = set()
        calls = []
        for call in every:
            if call.pid in seen:
                continue
            seen.add(call.pid)
            if call.pid != traced and call.offset >= since:
                calls.append(call)
        return calls

    def assert_traced_process_execs_once(self) -> int:
        """The process strace started ran exactly one program (VOTYPE_CMD execs votype itself); its PID."""
        calls = self.calls()
        assert calls, f"no execve in {self.trace_file}"
        first = calls[0].pid
        own = [call for call in calls if call.pid == first]
        assert [call.result for call in own] == ["ok"], (
            f"the traced votype process {first} ran {len(own)} programs ({[c.path for c in own]}): "
            f"VOTYPE_CMD must exec votype itself, not through another program")
        return first
