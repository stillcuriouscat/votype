"""Kitty typing in pieces: votype cuts the text itself so `kitty @ send-text` never re-chunks it. Black-box:
the real daemon types each dictation into a real Kitty running paste_recorder.py; the pieces are the
bracketed pastes the program got, and strace shows every `kitty @ send-text` call.

`kitty @ send-text --stdin` cuts its input every 1024 bytes (2048 in kitty 0.45) wherever that falls,
also inside a UTF-8 character, and wraps each piece in its own bracketed paste: the paste-end code
then sits between a character's bytes and the program (Claude Code) decodes U+FFFD. votype sends
pieces of at most 1024 bytes, cut only between characters, one send-text call each (and each call ends
with an empty paste, which inserts nothing).
"""

import re
import unicodedata

import pytest

from tests.blackbox_daemon import daemons  # noqa: F401 - fixture
from tests.dictation import (
    KittyWindow,
    assert_nothing_reported,
    clipboard,
    only_notification,
    rc_gate_kitty,
    split_pastes,
    start_kitty,
    votypes,  # noqa: F401 - fixture
)
from tests.exec_trace import ExecTrace
from tests.real_session import wait_for

PIECE_BYTES = 1024
CONNECT_DELAY_US = 500_000  # Kitty handles the first piece (and deletes its socket path) before the next connect
LONG_MIXED_TEXT = "\n".join(
    f"第{n}段：我用 Python 写代码 🙂，emoji 家庭 👨‍👩‍👧 和肤色 👍🏽，é 是 é，Windows 换行\r\n结束。"
    for n in range(1, 80)
)
# Sequences a cut should not split: CRLF, a combining mark, a ZWJ emoji, an emoji with a skin tone.
UNSPLIT = ["\r\n", "é", "👨‍👩‍👧", "👍🏽"]
ZERO_WIDTH_JOINER = "‍"


def kitty_chunk_spec(text: str, limit: int = PIECE_BYTES) -> list[bytes]:
    """The pieces the spec asks for, written again on the test side: greedy pieces of at most `limit` UTF-8
    bytes, never cut inside a character, nor inside a user-perceived character (CRLF, a base with its
    combining marks, emoji joined by ZWJ, an emoji with its skin tone) unless that alone is longer than a
    piece, which is then cut between its characters."""
    clusters: list[str] = []
    for i, char in enumerate(text):
        before = text[i - 1] if i else ""
        joins = i and ((before, char) == ("\r", "\n") or ZERO_WIDTH_JOINER in (before, char)
                       or unicodedata.category(char) in ("Mn", "Mc", "Me") or "\U0001f3fb" <= char <= "\U0001f3ff")
        if joins:
            clusters[-1] += char
        else:
            clusters.append(char)
    pieces, piece = [], b""
    for cluster in clusters:
        encoded = cluster.encode()
        if len(piece) + len(encoded) <= limit:
            piece += encoded
            continue
        if piece:
            pieces.append(piece)
            piece = b""
        if len(encoded) <= limit:
            piece = encoded
            continue
        for char in cluster:
            if len(piece) + len(char.encode()) > limit:
                pieces.append(piece)
                piece = b""
            piece += char.encode()
    if piece:
        pieces.append(piece)
    return pieces


def assert_valid_pieces(text: str, pieces: list[bytes]) -> None:
    assert b"".join(pieces) == text.encode()
    for piece in pieces:
        assert 0 < len(piece) <= 1024
        piece.decode("utf-8")  # strict: every piece is whole characters


def send_texts(execs) -> list[tuple[str, ...]]:
    return [call.argv for call in execs if call.argv[:2] == ("kitty", "@") and "send-text" in call.argv]


def new_pastes(window: KittyWindow, start: int, text: str) -> list[bytes]:
    """The non-empty pastes the program got after byte `start`, once they hold the whole text."""
    def pastes() -> list[bytes]:
        return [paste for paste in split_pastes(window.received_bytes()[start:])[0] if paste]

    wait_for(lambda: len(b"".join(pastes())) >= len(text.encode()), timeout_s=15)
    return pastes()


@pytest.fixture
def kitty_votype(real_desktop, tmp_path, votypes):  # noqa: F811
    """A focused real Kitty (bracketed paste program) and the daemon under strace."""
    kitty = start_kitty(real_desktop, tmp_path, "kitty-target", bracketed_paste=True)
    votype = votypes(real_desktop, trace=ExecTrace(tmp_path / "exec.txt"))
    return kitty, votype


def test_long_mixed_text_is_cut_into_valid_pieces_of_at_most_1024_bytes(kitty_votype):
    kitty, votype = kitty_votype
    assert len(LONG_MIXED_TEXT.encode("utf-8")) > 4 * 1024

    dictation = votype.dictate(LONG_MIXED_TEXT)

    pieces = new_pastes(kitty.first, 0, LONG_MIXED_TEXT)
    assert len(pieces) > 4
    assert len(send_texts(dictation.execs)) == len(pieces)  # one call per piece: Kitty did not cut again
    assert_valid_pieces(LONG_MIXED_TEXT, pieces)
    assert_nothing_reported(votype)


@pytest.mark.timeout(180)
@pytest.mark.parametrize("sequence", UNSPLIT, ids=["crlf", "combining", "zwj-emoji", "skin-tone"])
def test_a_cut_never_falls_inside_a_character_sequence(kitty_votype, sequence):
    """Put the sequence across the 1024-byte mark at every offset: no piece boundary falls inside it."""
    kitty, votype = kitty_votype
    width = len(sequence.encode("utf-8"))
    for padding in range(1024 - width, 1024 + 1):
        text = "x" * padding + sequence + "y" * 100
        start = len(kitty.first.received_bytes())

        dictation = votype.dictate(text)

        pieces = new_pastes(kitty.first, start, text)
        assert_valid_pieces(text, pieces)
        assert len(send_texts(dictation.execs)) == len(pieces), padding
        boundaries, offset = set(), 0
        for piece in pieces[:-1]:
            offset += len(piece.decode())
            boundaries.add(offset)
        inside = set(range(padding + 1, padding + len(sequence)))
        assert not boundaries & inside, (padding, pieces)
    assert_nothing_reported(votype)


def test_a_sequence_longer_than_a_piece_is_still_cut_between_characters(kitty_votype):
    kitty, votype = kitty_votype
    text = "e" + "́" * 700  # 1401 bytes, one combining sequence

    dictation = votype.dictate(text)

    pieces = new_pastes(kitty.first, 0, text)
    assert_valid_pieces(text, pieces)
    assert len(send_texts(dictation.execs)) == len(pieces)
    assert_nothing_reported(votype)


def test_short_text_is_one_piece(kitty_votype):
    kitty, votype = kitty_votype

    dictation = votype.dictate("你好\nhello")

    assert [paste.decode() for paste in new_pastes(kitty.first, 0, "你好\nhello")] == ["你好\nhello"]
    assert len(send_texts(dictation.execs)) == 1
    assert_nothing_reported(votype)


def test_each_piece_goes_out_in_order_with_its_own_send_text_call(kitty_votype):
    kitty, votype = kitty_votype
    window = kitty.active_window()

    dictation = votype.dictate(LONG_MIXED_TEXT)

    sends = send_texts(dictation.execs)
    expected = kitty_chunk_spec(LONG_MIXED_TEXT)
    assert len(sends) == len(expected)
    for argv in sends:
        assert list(argv[-5:]) == ["send-text", "--match", f"id:{window}", "--bracketed-paste=auto", "--stdin"]
    pieces = new_pastes(kitty.first, 0, LONG_MIXED_TEXT)
    assert pieces == expected
    assert all(len(piece) <= 1024 for piece in pieces)
    assert b"".join(pieces) == LONG_MIXED_TEXT.encode()
    assert_nothing_reported(votype)


def gated_votype(real_desktop, tmp_path, votypes, cut_on: str, **trace_args):
    """A focused Kitty with a remote control password whose socket path disappears on `cut_on`, and the
    daemon (started after it, with the password and Kitty's public key) under strace."""
    kitty = rc_gate_kitty(real_desktop, tmp_path, "kitty-target", cut_on, bracketed_paste=True,
                          options=("paste_actions=quote-urls-at-prompt",))
    votype = votypes(real_desktop, env=kitty.rc_env(), trace=ExecTrace(tmp_path / "exec.txt", **trace_args))
    return kitty, votype


def test_failure_after_the_first_piece_raises_instead_of_pasting_everything_again(real_desktop, tmp_path,
                                                                                  votypes):  # noqa: F811
    """Falling back to the clipboard paste would type the pieces already sent a second time."""
    kitty, votype = gated_votype(real_desktop, tmp_path, votypes, "send-text",
                                 connect_delay_us=CONNECT_DELAY_US)

    dictation = votype.dictate(LONG_MIXED_TEXT)

    window, remote = kitty.os_window, ("kitty", "@", "--to", f"unix:{kitty.socket}")
    calls = [call.argv for call in dictation.execs]
    assert calls[:4] == [("xdotool", "getactivewindow"), ("xprop", "-id", window, "WM_CLASS"),
                         ("xdotool", "getwindowpid", window), (*remote, "ls")], calls
    assert len(calls) == 7, calls
    send = calls[4]
    assert send[:5] == (*remote, "send-text") and re.fullmatch(r"id:\d+", send[6]), send
    assert send == (*remote, "send-text", "--match", send[6], "--bracketed-paste=auto", "--stdin")
    assert calls[5] == send and calls[6][0] == "notify-send", calls  # no xclip, no key press, nothing else
    wait_for(lambda: kitty.first.pastes(), timeout_s=5)
    assert kitty.first.pastes() == [kitty_chunk_spec(LONG_MIXED_TEXT)[0]]
    reported = only_notification(votype)
    assert reported.body.startswith("Could not type the text (") and "1 of" in reported.body, reported.body
    # RealSession reads the monitor log with universal newlines, so the body's "\r\n" reads as "\n"
    assert calls[6][-1].replace("\r\n", "\n") == reported.body
    assert reported.body in votype.errors_log()


def test_failure_on_the_first_piece_falls_back_to_the_clipboard_paste(real_desktop, tmp_path, votypes):  # noqa: F811
    kitty, votype = gated_votype(real_desktop, tmp_path, votypes, "ls")
    assert clipboard(real_desktop).returncode != 0  # empty

    dictation = votype.dictate(LONG_MIXED_TEXT)

    calls = [call.argv for call in dictation.execs]
    assert len(send_texts(dictation.execs)) == 1, calls
    sets = [i for i, argv in enumerate(calls) if argv == ("xclip", "-selection", "clipboard")]
    assert len(sets) == 1 and sets[0] > calls.index(send_texts(dictation.execs)[0]), calls
    assert clipboard(real_desktop).stdout == LONG_MIXED_TEXT.encode()
    assert [argv for argv in calls if argv[:2] == ("xdotool", "key")] == [
        ("xdotool", "key", "--clearmodifiers", "ctrl+shift+v")]
    pieces = new_pastes(kitty.first, 0, LONG_MIXED_TEXT)
    assert pieces == [LONG_MIXED_TEXT.encode()]
    assert_nothing_reported(votype)
