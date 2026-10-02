"""GTK3 settings dialog: a thin view over votype.model_picker.

Opened from the tray menu (Settings...) and from `votype settings dialog`. The model
list is fetched on a worker thread so the tray never freezes; all logic and the
saving go through model_picker, which uses the same store as the CLI.
"""

from collections.abc import Callable
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402 - must follow require_version

from votype import model_picker, settings  # noqa: E402
from votype.config import ConfigRoot  # noqa: E402
from votype.model_picker import PickerState  # noqa: E402

BORDER_PX = 12
SPACING_PX = 8


class SettingsDialog:
    def __init__(self, root: ConfigRoot, api_key_file: Path, on_close: Callable[[], None] | None = None) -> None:
        self._root = root
        self._api_key_file = api_key_file
        self._on_close = on_close
        self._destroyed = False
        self._state = model_picker.loading_state(root)
        self._window = Gtk.Window(title=f"{root.display_name} Settings")
        self._window.set_border_width(BORDER_PX)
        self._window.set_resizable(False)
        self._window.connect("destroy", self._closed)
        self._combo = Gtk.ComboBoxText()
        self._combo.connect("changed", lambda _combo: self._refresh_buttons())
        self._message = Gtk.Label(xalign=0)
        self._message.set_line_wrap(True)
        self._message.set_max_width_chars(60)
        self._message.set_selectable(True)
        self._save = Gtk.Button(label="Save")
        self._save.connect("clicked", self._on_save)
        close = Gtk.Button(label="Close")
        close.connect("clicked", lambda _button: self._window.destroy())
        self._url_labels = {key: Gtk.Label(xalign=0) for key in settings.URL_KEYS}
        self._window.add(self._layout(close))
        self._apply(self._state)
        self._window.show_all()
        model_picker.fetch_in_background(root, api_key_file, lambda state: GLib.idle_add(self._apply, state))

    def _layout(self, close: Gtk.Button) -> Gtk.Box:
        grid = Gtk.Grid(row_spacing=SPACING_PX, column_spacing=SPACING_PX)
        grid.attach(Gtk.Label(label="Polishing model", xalign=0), 0, 0, 1, 1)
        grid.attach(self._combo, 1, 0, 1, 1)
        for row, key in enumerate(settings.URL_KEYS, start=1):
            grid.attach(Gtk.Label(label=key, xalign=0), 0, row, 1, 1)
            grid.attach(self._url_labels[key], 1, row, 1, 1)
        note = Gtk.Label(label="Service URLs are changed with `votype settings set`.", xalign=0)
        note.get_style_context().add_class("dim-label")
        buttons = Gtk.Box(spacing=SPACING_PX)
        buttons.pack_end(self._save, False, False, 0)
        buttons.pack_end(close, False, False, 0)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACING_PX)
        for widget in (grid, note, self._message, buttons):
            box.pack_start(widget, False, False, 0)
        return box

    def _apply(self, state: PickerState) -> bool:
        """Show a state. Runs on the GTK main thread (via GLib.idle_add for fetched states)."""
        if self._destroyed:  # closed before the fetch finished
            return GLib.SOURCE_REMOVE
        self._state = state
        for key, url in state.urls:
            self._url_labels[key].set_text(url)
        self._combo.remove_all()
        for model in state.models:
            self._combo.append_text(model)
        if state.selected_index is not None:
            self._combo.set_active(state.selected_index)
        if state.loading:
            self._message.set_text(model_picker.LOADING_MESSAGE)
        elif state.error:
            self._message.set_markup(f"<b>Error:</b> {GLib.markup_escape_text(state.error)}")
        else:
            self._message.set_text(f"Current: {state.current_model}")
        self._combo.set_sensitive(state.can_save)
        self._refresh_buttons()
        return GLib.SOURCE_REMOVE

    def _refresh_buttons(self) -> None:
        self._save.set_sensitive(self._state.can_save and self._combo.get_active_text() is not None)

    def _on_save(self, _button: Gtk.Button) -> None:
        try:
            updated = model_picker.save(self._root, self._state, self._combo.get_active_text())
        except settings.InvalidSettingError as exc:
            self._message.set_markup(f"<b>Error:</b> {GLib.markup_escape_text(str(exc))}")
            return
        self._apply(PickerState(current_model=updated.polishing_model, urls=self._state.urls,
                                models=self._state.models))
        self._message.set_text(f"Saved. The next Recording uses {updated.polishing_model}.")

    def present(self) -> None:
        self._window.present()

    @property
    def is_open(self) -> bool:
        return not self._destroyed

    def _closed(self, _window: Gtk.Window) -> None:
        self._destroyed = True
        if self._on_close is not None:
            self._on_close()


def open_settings_dialog(root: ConfigRoot, api_key_file: Path,
                         on_close: Callable[[], None] | None = None) -> SettingsDialog:
    """Open the dialog; the tray menu and `votype settings dialog` both call this."""
    return SettingsDialog(root, api_key_file, on_close)


def run_standalone(root: ConfigRoot, api_key_file: Path) -> int:
    """`votype settings dialog`: show the dialog and return when it is closed."""
    open_settings_dialog(root, api_key_file, on_close=Gtk.main_quit)
    Gtk.main()
    return 0
