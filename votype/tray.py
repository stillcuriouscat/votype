"""GTK3 tray icon (AyatanaAppIndicator3): a thin view of the daemon's status.

Only imported by `votype daemon` without --no-tray, so the daemon core and the
tests never need gi or a display.
"""

import logging
import signal
from importlib import resources

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3, Gio, GLib, Gtk  # noqa: E402 - must follow require_version

from votype.config import PRODUCT_NAME  # noqa: E402
from votype.daemon import Daemon, Status, termination_requested  # noqa: E402

# The id the installed package has always registered (it was "votype-<channel>" and the installed package was
# "production"); the shell's appindicator extension may remember the icon by it.
INDICATOR_ID = "votype-production"
ICONS = {
    Status.IDLE: ("mic-idle", "Idle"),
    Status.RECORDING: ("mic-recording", "Recording"),
    Status.PROCESSING: ("mic-processing", "Processing"),
    Status.POLISHING: ("mic-polishing", "Polishing"),
}

log = logging.getLogger(__name__)


class Tray:
    def __init__(self, core: Daemon, settings_page_url: str) -> None:
        self._settings_page_url = settings_page_url
        self._icons_dir = str(resources.files("votype.resources").joinpath("icons"))
        self._indicator = AyatanaAppIndicator3.Indicator.new(
            INDICATOR_ID, ICONS[Status.IDLE][0],
            AyatanaAppIndicator3.IndicatorCategory.APPLICATION_STATUS,
        )
        self._indicator.set_icon_theme_path(self._icons_dir)
        self._indicator.set_title(PRODUCT_NAME)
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
        """Open the daemon's settings page in the default browser."""
        try:
            Gio.AppInfo.launch_default_for_uri(self._settings_page_url, None)
        except GLib.Error as exc:
            log.error("could not open the settings page in a browser: %s", exc.message)

    def _on_status(self, status: Status) -> None:
        GLib.idle_add(self._show, status)  # called from daemon threads; GTK wants the main thread

    def _show(self, status: Status) -> bool:
        icon, label = ICONS[status]
        self._indicator.set_icon_full(icon, f"{PRODUCT_NAME}: {label}")
        self._status_item.set_label(f"{PRODUCT_NAME}: {label}")
        return False

    def run(self) -> None:
        """Main loop until Quit, SIGTERM or SIGINT."""
        for signum in (signal.SIGTERM, signal.SIGINT):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, self._quit)
        if termination_requested():  # a signal caught during the startup, before GLib took them over
            return
        Gtk.main()

    @staticmethod
    def _quit() -> bool:
        Gtk.main_quit()
        return GLib.SOURCE_REMOVE
