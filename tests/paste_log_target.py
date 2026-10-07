"""A GUI paste target that logs each insertion: one GTK text box; every text inserted into it (one paste is
one insertion) is appended to LOG_FILE as one JSON line {"text": ...}.

    /usr/bin/python3 tests/paste_log_target.py TITLE LOG_FILE [STATUS_SOURCE SNAPSHOT_FILE]

With STATUS_SOURCE (the daemon's log output) and SNAPSHOT_FILE, each insertion also appends to SNAPSHOT_FILE
one JSON line: the list of daemon statuses logged so far ("votype.daemon: status: <name>" lines), read at
the moment the text arrived.

Stands in for a non-terminal application (a browser, Obsidian): text reaches it only by pasting. Run with
the system Python (it has PyGObject); the window title is TITLE.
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
    title, log = sys.argv[1], sys.argv[2]
    status_source, snapshots = (sys.argv[3], sys.argv[4]) if len(sys.argv) > 4 else (None, None)

    def inserted(_buffer: Gtk.TextBuffer, _where: Gtk.TextIter, text: str, _length: int) -> None:
        if status_source is not None:
            with open(status_source, encoding="utf-8", errors="replace") as source:
                append_line(snapshots, STATUS_LINE.findall(source.read()))
        append_line(log, {"text": text})

    window = Gtk.Window(title=title)
    view = Gtk.TextView()
    view.get_buffer().connect("insert-text", inserted)
    window.add(view)
    window.set_default_size(400, 200)
    window.connect("destroy", Gtk.main_quit)
    window.show_all()
    view.grab_focus()
    Gtk.main()


if __name__ == "__main__":
    main()
