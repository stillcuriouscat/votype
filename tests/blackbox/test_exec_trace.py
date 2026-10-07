"""tests/exec_trace.py: which programs a traced process tree ran, as strace writes them."""

import subprocess
import sys

from tests.exec_trace import ExecTrace


def hexed(text: str) -> str:
    return "".join(f"\\x{byte:02x}" for byte in text.encode())


def call(pid: int, path: str, *argv: str) -> str:
    return f'{pid}  execve("{hexed(path)}", [{", ".join(chr(34) + hexed(arg) + chr(34) for arg in argv)}], 0x7ffd /* 16 vars */'


def test_interleaved_failed_and_repeated_execs_are_read_as_one_call_per_process(tmp_path):
    """The lines strace -f writes under load: a call split by another process's line, its result padded to a
    column, failed PATH attempts first, and kitty that execs kitten in the same process."""
    trace = ExecTrace(tmp_path / "trace.txt")
    trace.trace_file.write_text("\n".join([
        call(10, "/usr/bin/python3", "python3", "-m", "votype") + ") = 0",
        call(11, "/usr/local/bin/kitty", "kitty", "@", "ls") + ") = -1 ENOENT (No such file or directory)",
        call(11, "/usr/bin/kitty", "kitty", "@", "ls") + " <unfinished ...>",
        call(12, "/usr/bin/xdotool", "xdotool", "key", "ctrl+v") + ") = 0",
        "11  <... execve resumed>)            = 0",
        call(11, "/usr/bin/kitten", "kitten", "@", "ls") + ") = 0",
        "12  +++ exited with 0 +++",
    ]) + "\n")

    calls = [(c.pid, c.name, c.args) for c in trace.execs()]

    assert calls == [(11, "kitty", ("@", "ls")), (12, "xdotool", ("key", "ctrl+v"))]
    assert trace.execs(since=trace.position()) == []


def test_a_real_trace_has_every_child_program(tmp_path):
    trace = ExecTrace(tmp_path / "trace.txt")
    script = "import subprocess\nfor word in ('one', 'two'):\n    subprocess.run(['echo', word], check=True)\n"

    subprocess.run(trace.wrap([sys.executable, "-c", script]), check=True, capture_output=True, timeout=30)

    assert [(c.name, c.args) for c in trace.execs()] == [("echo", ("one",)), ("echo", ("two",))]


def test_detached_and_failed_execs_keep_their_result(tmp_path):
    """With detach (-b execve) strace lets each new program go ("<detached ...>"); a failed execve stays
    "failed"; the traced process itself is the one "ok" call."""
    trace = ExecTrace(tmp_path / "trace.txt", detach=True)
    script = ("import subprocess\nsubprocess.run(['echo', 'one'], check=True)\n"
              "try:\n    subprocess.run(['/nonexistent/program'])\nexcept FileNotFoundError:\n    pass\n")

    subprocess.run(trace.wrap([sys.executable, "-c", script]), check=True, capture_output=True, timeout=30)

    calls = trace.calls()
    assert trace.assert_traced_process_execs_once() == calls[0].pid
    echoes = [call for call in calls if call.program == "echo"]
    assert [call.result for call in echoes if call.succeeded] == ["detached"]
    assert all(call.result == "failed" for call in echoes if not call.succeeded)  # the PATH lookups before it
    assert [call.result for call in calls if call.path == "/nonexistent/program"] == ["failed"]
    assert [(call.name, call.args) for call in trace.execs()] == [("echo", ("one",))]
