"""A StatusNotifierWatcher on the session bus, as GNOME Shell's appindicator extension serves it, for tests.

    /usr/bin/python3 -m tests.sni_watcher       # with DBUS_SESSION_BUS_ADDRESS of a RealSession

Owns org.kde.StatusNotifierWatcher and keeps the registered items the way the extension does: an item
registered with an object path is "<sender><path>", one registered with a bus name is
"<name>/StatusNotifierItem"; an item goes away when its bus name has no owner any more. Prints "ready"
once it owns the name. Needs python3-gi (the system Python), so it runs as its own process.
"""

import sys

from gi.repository import Gio, GLib

NAME = "org.kde.StatusNotifierWatcher"
PATH = "/StatusNotifierWatcher"
INTERFACE = f"""
<node>
  <interface name="{NAME}">
    <method name="RegisterStatusNotifierItem"><arg type="s" direction="in"/></method>
    <method name="RegisterStatusNotifierHost"><arg type="s" direction="in"/></method>
    <property name="RegisteredStatusNotifierItems" type="as" access="read"/>
    <property name="IsStatusNotifierHostRegistered" type="b" access="read"/>
    <property name="ProtocolVersion" type="i" access="read"/>
    <signal name="StatusNotifierItemRegistered"><arg type="s"/></signal>
    <signal name="StatusNotifierItemUnregistered"><arg type="s"/></signal>
    <signal name="StatusNotifierHostRegistered"/>
  </interface>
</node>"""
DEFAULT_ITEM_PATH = "/StatusNotifierItem"


class Watcher:
    def __init__(self, connection: Gio.DBusConnection) -> None:
        self.connection = connection
        self.items: list[str] = []
        info = Gio.DBusNodeInfo.new_for_xml(INTERFACE).interfaces[0]
        connection.register_object(PATH, info, self.call, self.get_property, None)

    def call(self, connection, sender, _path, _interface, method, parameters, invocation) -> None:
        if method == "RegisterStatusNotifierItem":
            (service,) = parameters.unpack()
            bus_name, path = (sender, service) if service.startswith("/") else (service, DEFAULT_ITEM_PATH)
            item = bus_name + path
            if item not in self.items:
                self.items.append(item)
                Gio.bus_watch_name_on_connection(connection, bus_name, Gio.BusNameWatcherFlags.NONE, None,
                                                 lambda *_args: self.unregister(item))
                self.emit("StatusNotifierItemRegistered", item)
        invocation.return_value(None)

    def unregister(self, item: str) -> None:
        if item in self.items:
            self.items.remove(item)
            self.emit("StatusNotifierItemUnregistered", item)

    def emit(self, signal: str, item: str) -> None:
        self.connection.emit_signal(None, PATH, NAME, signal, GLib.Variant("(s)", (item,)))

    def get_property(self, _connection, _sender, _path, _interface, name):
        return {"RegisteredStatusNotifierItems": GLib.Variant("as", self.items),
                "IsStatusNotifierHostRegistered": GLib.Variant("b", True),
                "ProtocolVersion": GLib.Variant("i", 0)}[name]


def main() -> int:
    connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    watcher = Watcher(connection)  # noqa: F841 - kept alive by the main loop's references
    loop = GLib.MainLoop()

    def acquired(*_args) -> None:
        print("ready", flush=True)

    Gio.bus_own_name_on_connection(connection, NAME, Gio.BusNameOwnerFlags.NONE, acquired, lambda *_a: loop.quit())
    loop.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
