"""Typing on a private desktop (RealSession), black-box: the real daemon types each dictation into non-Kitty
windows (clipboard paste) and into Kitty (`kitty @ send-text`). Only the HTTP services are fake.

Regression (2026-10-02 21:50-23:04): every dictation into Chrome and Obsidian failed with
"xclip timed out". Setting the clipboard, xclip forks a child that keeps serving the selection;
the child inherited the stdout/stderr pipes, so subprocess.run() waited for their EOF until the
5 s timeout and nothing was pasted. Kitty was unaffected (it uses `kitty @ send-text`).

Regression (2026-02-13): nothing arrived in a terminal that is not Kitty (GNOME Terminal).
Terminals paste with ctrl+shift+v; ctrl+v sends a literal ^V to the program instead.

The targets are real applications that receive the text only through the desktop: a GTK text box
(paste_target.py) like any GUI application, xfce4-terminal (VTE, like GNOME Terminal), and a real Kitty
with remote control running paste_recorder.py, which records the bytes a shell or Claude Code would get.

Multi-line Polish output keeps its line breaks. In a terminal a typed newline is Enter, which would
run half a shell command or submit half a Claude Code prompt; votype sends the text to Kitty as a
bracketed paste whenever the program asked for it, so the newlines arrive as pasted text.

Each dictation is a real Recording: `votype start`, a tone played into the session's virtual microphone
(recorded by the real pw-record), `votype stop`. typing_s is the typing step's time in transcriptions.csv.
"""

from pathlib import Path

import pytest

from tests.blackbox_daemon import daemons  # noqa: F401 - fixture
from tests.session_daemon import (
    SessionDaemon,
    TYPING_SETUP,
    clipboard,
    dictation,  # noqa: F401 - fixture
    open_gtk_target,
    open_terminal_target,
    path_without,
    received_in_full,
    set_clipboard,
    split_pastes,
    start_kitty,
)
from tests.exec_trace import ExecTrace
from tests.real_session import real_session, session_processes, wait_for
from tests.votype_cmd import Fault

DICTATION = "我用 Python 写代码，100% 确定。"
MULTI_LINE_DICTATION = "第一段：先停掉服务。\n第二段：rm -rf build 然后重新构建。"
MAX_TYPING_S = 2.0  # the paste itself takes ~0.3 s; the bug took the full 5 s timeout
ARRIVAL_S = 2.0  # the text is in the window this long after the CSV row (typing done) at the latest
KITTY_ARRIVAL_S = 5.0
# Shell metacharacters, quotes, escapes, format directives and markup: typed as is, never interpreted.
SPECIAL = "echo \"$HOME\" && ls -- '*.txt' | grep `whoami`; 100% \\n {x} <b>&amp;</b> ~!@#^()[]=+?"
# 80 lines of 18 Chinese characters: 4,399 bytes. `kitty @ send-text --stdin` cuts its input every
# 2048 bytes (the Python client of older kitty: 1024); bytes 1024, 2048, 3072 and 4096 all fall
# inside a character here.
LONG_MULTI_LINE_DICTATION = "\n".join(["长段落语音输入测试文本检查分块粘贴是"] * 80)


@pytest.fixture
def votype(real_desktop, dictation) -> SessionDaemon:  # noqa: F811 - dictation is a fixture
    return dictation(**TYPING_SETUP)


@pytest.fixture
def traced_votype(real_desktop, tmp_path, dictation) -> SessionDaemon:  # noqa: F811
    """The daemon under strace: every program it runs is in votype.trace."""
    return dictation(**TYPING_SETUP, trace=ExecTrace(tmp_path / "exec.txt"))


def assert_arrived_in_time(result, window_s: float = ARRIVAL_S) -> None:
    assert result.t_arrived is not None, "the text never arrived"
    assert result.t_arrived <= result.t_row + window_s, (result.t_arrived - result.t_row)


def test_dictation_is_pasted_into_a_gui_window_promptly(real_desktop, tmp_path, votype):
    target = open_gtk_target(real_desktop, tmp_path)

    result = votype.dictate(DICTATION, arrived=lambda: target.typed() == DICTATION)

    assert result.typing_s < MAX_TYPING_S, f"typing took {result.typing_s:.2f}s"
    assert_arrived_in_time(result)
    votype.nothing_reported()


def test_previous_clipboard_is_restored_after_pasting(real_desktop, tmp_path, votype):
    target = open_gtk_target(real_desktop, tmp_path)
    set_clipboard(real_desktop, "the user's own clipboard")

    result = votype.dictate(DICTATION, arrived=lambda: target.typed() == DICTATION)

    assert_arrived_in_time(result)
    assert clipboard(real_desktop).stdout.decode() == "the user's own clipboard"
    votype.nothing_reported()


def test_back_to_back_dictations_all_arrive(real_desktop, tmp_path, votype):
    """Each paste happens while the previous xclip selection owner is still alive (the first one is not
    restored because the clipboard was empty; each later one restores "第一句。" through a new owner)."""
    target = open_gtk_target(real_desktop, tmp_path)
    assert clipboard(real_desktop).returncode != 0  # empty

    for number, part in enumerate(("第一句。", "第二句。", "third.")):
        if number:
            assert clipboard(real_desktop).stdout.decode() == "第一句。"
        result = votype.dictate(part, arrived=lambda: target.typed() == "第一句。第二句。third.")

    assert_arrived_in_time(result)
    votype.nothing_reported()


def test_dictation_is_pasted_into_a_terminal(real_desktop, tmp_path, votype):
    terminal = open_terminal_target(real_desktop, tmp_path)

    result = votype.dictate(DICTATION, arrived=lambda: terminal.typed() == DICTATION)

    assert_arrived_in_time(result)
    votype.nothing_reported()


def test_multi_line_dictation_is_pasted_into_a_gui_window_with_its_line_breaks(real_desktop, tmp_path, votype):
    target = open_gtk_target(real_desktop, tmp_path)

    result = votype.dictate(MULTI_LINE_DICTATION, arrived=lambda: target.typed() == MULTI_LINE_DICTATION)

    assert_arrived_in_time(result)
    votype.nothing_reported()


def assert_sent_with_kitty_send_text(execs, kitty) -> None:
    """Every program the daemon ran to type is one of the Kitty route's calls (no xclip, no key press, no
    other program), with at least one getactivewindow and one send-text."""
    window, remote = kitty.os_window, ("kitty", "@", "--to", f"unix:{kitty.socket}")
    target = kitty.active_window()
    allowed = {("xdotool", "getactivewindow"), ("xprop", "-id", window, "WM_CLASS"),
               ("xdotool", "getwindowpid", window), (*remote, "ls"),
               (*remote, "send-text", "--match", f"id:{target}", "--bracketed-paste=auto", "--stdin")}
    calls = [call.argv for call in execs]
    assert set(calls) <= allowed, calls
    assert ("xdotool", "getactivewindow") in calls and calls.count(
        (*remote, "send-text", "--match", f"id:{target}", "--bracketed-paste=auto", "--stdin")) >= 1, calls


def test_multi_line_dictation_reaches_kitty_as_one_bracketed_paste(real_desktop, tmp_path, traced_votype):
    """The program enabled bracketed paste (as shells and Claude Code do): the whole text, line breaks
    included, arrives inside one paste, and no byte arrives outside it, so no line is submitted early.
    (`kitty @ send-text --stdin` ends with an empty paste; an empty paste inserts nothing.)"""
    kitty = start_kitty(real_desktop, tmp_path, "kitty-target", bracketed_paste=True)

    result = traced_votype.dictate(MULTI_LINE_DICTATION)

    assert_sent_with_kitty_send_text(result.execs, kitty)  # not Kitty's own clipboard paste
    pastes, outside = split_pastes(received_in_full(kitty.first, MULTI_LINE_DICTATION.encode()))
    assert outside == b""
    assert [paste for paste in pastes if paste] == [MULTI_LINE_DICTATION.encode()]
    traced_votype.nothing_reported()


def test_kitty_program_without_bracketed_paste_gets_the_plain_text(real_desktop, tmp_path, traced_votype):
    """A program that did not ask for bracketed paste must not get the bracket escape codes as input."""
    kitty = start_kitty(real_desktop, tmp_path, "kitty-target", bracketed_paste=False)

    result = traced_votype.dictate(DICTATION, arrived=lambda: kitty.first.received_bytes() == DICTATION.encode(),
                                      window_s=KITTY_ARRIVAL_S)

    assert_sent_with_kitty_send_text(result.execs, kitty)
    assert_arrived_in_time(result, KITTY_ARRIVAL_S)
    assert kitty.first.received_bytes() == DICTATION.encode()
    traced_votype.nothing_reported()


def test_special_characters_are_pasted_as_is_into_a_gui_window(real_desktop, tmp_path, votype):
    """Old test_handles_special_characters_in_terminal (2026-01-24): the text reaches the window
    byte for byte; nothing passes through a shell or an escape-interpreting layer."""
    target = open_gtk_target(real_desktop, tmp_path)

    result = votype.dictate(SPECIAL, arrived=lambda: target.typed() == SPECIAL)

    assert_arrived_in_time(result)
    votype.nothing_reported()


def test_special_characters_are_pasted_as_is_into_a_terminal(real_desktop, tmp_path, votype):
    terminal = open_terminal_target(real_desktop, tmp_path)

    result = votype.dictate(SPECIAL, arrived=lambda: terminal.typed() == SPECIAL)

    assert_arrived_in_time(result)
    votype.nothing_reported()


XCLIP_OWNER_DELAY_US = 1_000_000  # well past the paste key press, which came 0.1 s after xclip returned


def late_clipboard_owner(trace_file: Path) -> Fault:
    """strace (it starts the daemon) delaying every chdir("/") by XCLIP_OWNER_DELAY_US.

    `xclip -selection clipboard` (0.13) forks and its parent exits; only then does the child, which serves
    the text, chdir("/"), create its window and take the clipboard. So the clipboard holds the text only
    when the child has run, which on a starved CPU can be long after xclip returned. Delaying the child's
    chdir("/") makes it that late every time."""
    return Fault("chdir", None, trace_file, when="1+", path="/", delay_enter_us=XCLIP_OWNER_DELAY_US,
                 seccomp_bpf=True)


@pytest.mark.parametrize("target", ["terminal", "gui"])
def test_text_arrives_when_xclip_takes_the_clipboard_late(real_desktop, tmp_path, dictation, target):  # noqa: F811
    """Regression (bd voice_input-dhw.8, 2026-10-08): under CPU load, a dictation into a terminal arrived
    nowhere: the daemon pressed ctrl+shift+v while xclip's child had not yet taken the clipboard, the
    terminal found no clipboard to paste, and right after that the clipboard held the text."""
    fault = late_clipboard_owner(tmp_path / "chdir.strace")
    votype = dictation(**TYPING_SETUP, fault=fault)
    window = (open_terminal_target if target == "terminal" else open_gtk_target)(real_desktop, tmp_path)

    result = votype.dictate(SPECIAL, arrived=lambda: window.typed() == SPECIAL)

    assert fault.injected() >= 1  # guard: the delay was in effect
    assert_arrived_in_time(result)
    assert window.typed() == SPECIAL
    votype.nothing_reported()


def test_long_multi_line_dictation_is_pasted_into_a_gui_window_byte_identical(real_desktop, tmp_path, votype):
    """The clipboard is read back until it serves the exact bytes (bd voice_input-dhw.8): a long text with
    line breaks and Chinese characters still arrives whole, and the paste waits for nothing else."""
    text = "\n".join([LONG_MULTI_LINE_DICTATION] * 10)
    assert len(text.encode()) > 40_000
    target = open_gtk_target(real_desktop, tmp_path)

    result = votype.dictate(text, arrived=lambda: target.typed() == text)

    assert_arrived_in_time(result)
    assert target.file.read_bytes() == text.encode()
    assert result.typing_s < MAX_TYPING_S
    votype.nothing_reported()


def test_special_characters_reach_kitty_as_is(real_desktop, tmp_path, votype):
    """`kitty @ send-text --stdin`: no escape interpretation, so backslashes and $ arrive unchanged."""
    kitty = start_kitty(real_desktop, tmp_path, "kitty-target", bracketed_paste=False)

    result = votype.dictate(SPECIAL, arrived=lambda: kitty.first.received_bytes() == SPECIAL.encode(),
                               window_s=KITTY_ARRIVAL_S)

    assert_arrived_in_time(result, KITTY_ARRIVAL_S)
    assert kitty.first.received_bytes() == SPECIAL.encode()
    votype.nothing_reported()


@pytest.mark.alone  # it looks at every process in the sandbox
def test_private_desktop_leaves_no_process_behind(tmp_path, dictation):  # noqa: F811
    """Regression (2026-10-05): each private desktop left its session bus services (dbus-daemon,
    dconf-service, xfconfd) running and its children as zombies (pytest is PID 1 in the sandbox and
    never reaps orphans). They piled up until the sandbox's process limit made unrelated tests fail
    at random (`pthread_create failed: Resource temporarily unavailable`). The session now also runs
    the bus, the notification server and PipeWire; a daemon dictates once in it."""
    before = set(session_processes())

    with real_session(tmp_path / "session") as session:
        open_terminal_target(session, tmp_path)
        target = open_gtk_target(session, tmp_path)
        votype = dictation(**TYPING_SETUP, session=session)
        try:
            votype.dictate(DICTATION, arrived=lambda: target.typed() == DICTATION)
            assert target.typed() == DICTATION
        finally:
            votype.daemon.stop()

    def left_behind() -> dict[int, str]:
        return {pid: state for pid, state in session_processes().items() if pid not in before}

    try:
        wait_for(lambda: not left_behind(), timeout_s=5.0)
    except AssertionError:
        names = {pid: Path(f"/proc/{pid}/comm").read_text().strip() for pid in left_behind()}
        pytest.fail(f"left behind (pid: name state): {[(pid, names[pid], state) for pid, state in left_behind().items()]}")


@pytest.mark.parametrize("missing", ["xclip", "xdotool"])
def test_missing_typing_tool_fails_fast_with_a_typing_error(real_desktop, tmp_path, dictation, missing):  # noqa: F811
    """Old TestEnvironmentChecks (2026-01-24) and bd e4k ("xclip timed out", 2026-10-02): without a
    typing tool, typing fails at once and is reported with the tool's name and the full text; it never
    hangs and never types half."""
    target = open_gtk_target(real_desktop, tmp_path)
    env = path_without(real_desktop.env, tmp_path / "bin", missing)
    programs = {path.name for path in (tmp_path / "bin").iterdir()}
    assert missing not in programs and {"pw-record", "notify-send", "xprop"} <= programs
    votype = dictation(**TYPING_SETUP, env=env)

    result = votype.dictate(DICTATION)

    reported = votype.only_notification()
    logged = votype.errors_log().splitlines()
    assert len(logged) == 1, logged
    for text in (reported.body, logged[0].split(" ", 2)[2]):
        assert text.startswith("Could not type the text ("), text
        assert f"{missing} is not installed" in text and DICTATION in text, text
    assert result.typing_s < MAX_TYPING_S
    assert target.typed() == ""


def test_long_multi_line_dictation_reaches_kitty_whole_inside_paste_brackets(real_desktop, tmp_path, votype):
    """A text over 4096 bytes: no U+FFFD for a program that decodes the stream (Claude Code) or each
    paste, byte-identical once the paste brackets are removed, and no byte outside the brackets."""
    text = LONG_MULTI_LINE_DICTATION.encode()
    assert len(text) > 4096
    kitty = start_kitty(real_desktop, tmp_path, "kitty-target", bracketed_paste=True)

    votype.dictate(LONG_MULTI_LINE_DICTATION)

    got = received_in_full(kitty.first, text)
    pastes, outside = split_pastes(got)
    assert outside == b""
    assert b"".join(pastes) == text
    assert "�" not in got.decode("utf-8", errors="replace")
    assert not [paste for paste in pastes if "�" in paste.decode("utf-8", errors="replace")]
    votype.nothing_reported()


def test_long_dictation_reaches_kitty_byte_identical_without_bracketed_paste(real_desktop, tmp_path, votype):
    text = LONG_MULTI_LINE_DICTATION.encode()
    kitty = start_kitty(real_desktop, tmp_path, "kitty-target", bracketed_paste=False)

    votype.dictate(LONG_MULTI_LINE_DICTATION)

    assert received_in_full(kitty.first, text) == text
    votype.nothing_reported()
