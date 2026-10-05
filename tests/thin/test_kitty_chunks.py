"""Kitty typing in pieces: votype cuts the text itself so `kitty @ send-text` never re-chunks it.

`kitty @ send-text --stdin` cuts its input every 1024 bytes (2048 in kitty 0.45) wherever that falls,
also inside a UTF-8 character, and wraps each piece in its own bracketed paste: the paste-end code
then sits between a character's bytes and the program (Claude Code) decodes U+FFFD. votype sends
pieces of at most 1024 bytes, cut only between characters, one send-text call each.
"""

import json
import socket

import pytest

from votype import desktop
from votype.desktop import KITTY_CHUNK_BYTES, TypingError, kitty_chunks

LONG_MIXED_TEXT = "\n".join(
    f"第{n}段：我用 Python 写代码 🙂，emoji 家庭 👨‍👩‍👧 和肤色 👍🏽，é 是 é，Windows 换行\r\n结束。"
    for n in range(1, 80)
)
# Sequences a cut should not split: CRLF, a combining mark, a ZWJ emoji, an emoji with a skin tone.
UNSPLIT = ["\r\n", "é", "👨‍👩‍👧", "👍🏽"]


def assert_valid_pieces(text: str, pieces: list[str]) -> None:
    assert "".join(pieces) == text
    for piece in pieces:
        encoded = piece.encode("utf-8")
        assert 0 < len(encoded) <= KITTY_CHUNK_BYTES
        assert encoded.decode("utf-8") == piece  # strict: every piece is whole characters


def test_long_mixed_text_is_cut_into_valid_pieces_of_at_most_1024_bytes():
    assert len(LONG_MIXED_TEXT.encode("utf-8")) > 4 * KITTY_CHUNK_BYTES

    pieces = kitty_chunks(LONG_MIXED_TEXT)

    assert len(pieces) > 4
    assert_valid_pieces(LONG_MIXED_TEXT, pieces)


@pytest.mark.parametrize("sequence", UNSPLIT, ids=["crlf", "combining", "zwj-emoji", "skin-tone"])
def test_a_cut_never_falls_inside_a_character_sequence(sequence):
    """Put the sequence across the 1024-byte mark at every offset: no piece boundary falls inside it."""
    width = len(sequence.encode("utf-8"))
    for padding in range(KITTY_CHUNK_BYTES - width, KITTY_CHUNK_BYTES + 1):
        text = "x" * padding + sequence + "y" * 100

        pieces = kitty_chunks(text)

        assert_valid_pieces(text, pieces)
        boundaries, offset = set(), 0
        for piece in pieces[:-1]:
            offset += len(piece)
            boundaries.add(offset)
        inside = set(range(padding + 1, padding + len(sequence)))
        assert not boundaries & inside, (padding, pieces)


def test_a_sequence_longer_than_a_piece_is_still_cut_between_characters():
    text = "e" + "́" * 700  # 1401 bytes, one combining sequence

    assert_valid_pieces(text, kitty_chunks(text))


def test_short_text_is_one_piece():
    assert kitty_chunks("你好\nhello") == ["你好\nhello"]


def fake_kitty(tmp_path, monkeypatch, fail_on_piece=None):
    """A Kitty socket for X window 48234510 and a fake _run; returns the list of (argv, input) calls."""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(tmp_path / "kitty-socket-8887"))  # the socket file stays after close
    monkeypatch.setattr(desktop, "KITTY_SOCKET_TEMPLATE", str(tmp_path / "kitty-socket-{pid}"))
    calls = []

    def fake_run(argv, input_bytes=None):
        calls.append((argv, input_bytes))
        if argv[:2] == ["xdotool", "getwindowpid"]:
            return "8887\n"
        if argv[-1] == "ls":
            return json.dumps([{"id": 1, "platform_window_id": 48234510, "tabs": [
                {"id": 1, "is_active": True, "windows": [{"id": 7, "is_active": True}]}]}])
        sent = [call for call in calls if "send-text" in call[0]]
        if fail_on_piece is not None and len(sent) == fail_on_piece:
            raise TypingError("kitty @ send-text failed: broken pipe")
        return ""

    monkeypatch.setattr(desktop, "_run", fake_run)
    return calls


def test_each_piece_goes_out_in_order_with_its_own_send_text_call(tmp_path, monkeypatch):
    calls = fake_kitty(tmp_path, monkeypatch)

    assert desktop.XdotoolTyper._kitty_send_text("48234510", LONG_MIXED_TEXT)

    sends = [(argv, data) for argv, data in calls if "send-text" in argv]
    assert len(sends) == len(kitty_chunks(LONG_MIXED_TEXT))
    for argv, data in sends:
        assert argv[-5:] == ["send-text", "--match", "id:7", "--bracketed-paste=auto", "--stdin"]
        assert len(data) <= KITTY_CHUNK_BYTES
    assert b"".join(data for _argv, data in sends) == LONG_MIXED_TEXT.encode("utf-8")


def test_failure_after_the_first_piece_raises_instead_of_pasting_everything_again(tmp_path, monkeypatch):
    """Falling back to the clipboard paste would type the pieces already sent a second time."""
    calls = fake_kitty(tmp_path, monkeypatch, fail_on_piece=2)

    with pytest.raises(TypingError, match="1 of"):
        desktop.XdotoolTyper._kitty_send_text("48234510", LONG_MIXED_TEXT)

    assert len([argv for argv, _data in calls if "send-text" in argv]) == 2


def test_failure_on_the_first_piece_falls_back_to_the_clipboard_paste(tmp_path, monkeypatch):
    fake_kitty(tmp_path, monkeypatch, fail_on_piece=1)

    assert desktop.XdotoolTyper._kitty_send_text("48234510", LONG_MIXED_TEXT) is False
