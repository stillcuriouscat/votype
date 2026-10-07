"""A GUI paste target for the typing tests: one GTK text box that mirrors its content into a file.

    /usr/bin/python3 tests/thin/paste_target.py TITLE OUTPUT_FILE [INSERTIONS_FILE [STATUS_SOURCE SNAPSHOT_FILE]]

With INSERTIONS_FILE, every text inserted into the box (one paste is one insertion) is also appended to it
as one JSON line {"text": ...}. With STATUS_SOURCE (the daemon's log output) and SNAPSHOT_FILE, each
insertion also appends to SNAPSHOT_FILE one JSON line: the list of daemon statuses logged so far
("votype.daemon: status: <name>" lines), read at the moment the text arrived.

Stands in for a non-terminal application (a browser, Obsidian): text reaches it only by pasting.
Run with the system Python (it has PyGObject); the window title is TITLE.
"""

import json
import re
import sys

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk  # noqa: E402

STATUS_LINE = re.compile(r"votype\.daemon: status: (\w+)$", re.MULTILINE)


def append_line(path: str, value) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(value, ensure_ascii=False) + "\n")


def main() -> None:
    title, output = sys.argv[1], sys.argv[2]
    insertions = sys.argv[3] if len(sys.argv) > 3 else None
    status_source, snapshots = (sys.argv[4], sys.argv[5]) if len(sys.argv) > 5 else (None, None)

    def mirror(buffer: Gtk.TextBuffer) -> None:
        with open(output, "w", encoding="utf-8") as f:
            f.write(buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True))

    def inserted(_buffer: Gtk.TextBuffer, _where: Gtk.TextIter, text: str, _length: int) -> None:
        if status_source is not None:
            with open(status_source, encoding="utf-8", errors="replace") as source:
                append_line(snapshots, STATUS_LINE.findall(source.read()))
        append_line(insertions, {"text": text})

    window = Gtk.Window(title=title)
    view = Gtk.TextView()
    view.get_buffer().connect("changed", mirror)
    if insertions is not None:
        view.get_buffer().connect("insert-text", inserted)
    window.add(view)
    window.set_default_size(400, 200)
    window.connect("destroy", Gtk.main_quit)
    window.show_all()
    view.grab_focus()
    Gtk.main()


if __name__ == "__main__":
    main()
