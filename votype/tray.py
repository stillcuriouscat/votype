"""GTK3 tray icon (AyatanaAppIndicator3): a thin view of the daemon's status.

Only imported by `votype daemon` without --no-tray, so the daemon core and the
tests never need gi or a display.
"""

import signal
from importlib import resources
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3, GLib, Gtk  # noqa: E402 - must follow require_version

from votype.daemon import Daemon, Status  # noqa: E402
from votype.settings_dialog import SettingsDialog, open_settings_dialog  # noqa: E402

ICONS = {
    Status.IDLE: ("mic-idle", "Idle"),
    Status.RECORDING: ("mic-recording", "Recording"),
    Status.PROCESSING: ("mic-processing", "Processing"),
    Status.POLISHING: ("mic-polishing", "Polishing"),
}


class Tray:
    def __init__(self, core: Daemon, api_key_file: Path) -> None:
        self._root = core.root
        self._api_key_file = api_key_file
        self._dialog: SettingsDialog | None = None
        self._name = core.root.display_name
        self._icons_dir = str(resources.files("votype.resources").joinpath("icons"))
        self._indicator = AyatanaAppIndicator3.Indicator.new(
            f"votype-{core.root.channel}", ICONS[Status.IDLE][0],
            AyatanaAppIndicator3.IndicatorCategory.APPLICATION_STATUS,
        )
        self._indicator.set_icon_theme_path(self._icons_dir)
        self._indicator.set_title(self._name)
        self._indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)
        self._status_item = Gtk.MenuItem(label="")
        self._status_item.set_sensitive(False)
        settings_item = Gtk.MenuItem(label="Settings...")
        settings_item.connect("activate", lambda _item: self._open_settings())
        quit_item = Gtk.MenuItem(label="Quit")
        quit_item.connect("activate", lambda _item: Gtk.main_quit())
        menu = Gtk.Menu()
        for item in (self._status_item, Gtk.SeparatorMenuItem(), settings_item, quit_item):
            menu.append(item)
        menu.show_all()
        self._indicator.set_menu(menu)
        core.add_status_listener(self._on_status)

    def _open_settings(self) -> None:
        """One dialog at a time: a second click raises the open one."""
        if self._dialog is not None and self._dialog.is_open:
            self._dialog.present()
            return
        self._dialog = open_settings_dialog(self._root, self._api_key_file)

    def _on_status(self, status: Status) -> None:
        GLib.idle_add(self._show, status)  # called from daemon threads; GTK wants the main thread

    def _show(self, status: Status) -> bool:
        icon, label = ICONS[status]
        self._indicator.set_icon_full(icon, f"{self._name}: {label}")
        self._status_item.set_label(f"{self._name}: {label}")
        return False

    def run(self) -> None:
        """Main loop until Quit, SIGTERM or SIGINT."""
        for signum in (signal.SIGTERM, signal.SIGINT):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, self._quit)
        Gtk.main()

    @staticmethod
    def _quit() -> bool:
        Gtk.main_quit()
        return GLib.SOURCE_REMOVE
