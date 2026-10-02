"""A GUI paste target for the typing tests: one GTK text box that mirrors its content into a file.

    /usr/bin/python3 tests/thin/paste_target.py TITLE OUTPUT_FILE

Stands in for a non-terminal application (a browser, Obsidian): text reaches it only by pasting.
Run with the system Python (it has PyGObject); the window title is TITLE.
"""

import sys

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk  # noqa: E402


def main() -> None:
    title, output = sys.argv[1], sys.argv[2]

    def mirror(buffer: Gtk.TextBuffer) -> None:
        with open(output, "w", encoding="utf-8") as f:
            f.write(buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True))

    window = Gtk.Window(title=title)
    view = Gtk.TextView()
    view.get_buffer().connect("changed", mirror)
    window.add(view)
    window.set_default_size(400, 200)
    window.connect("destroy", Gtk.main_quit)
    window.show_all()
    view.grab_focus()
    Gtk.main()


if __name__ == "__main__":
    main()
