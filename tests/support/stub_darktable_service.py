"""Stub of darktable's DBus Lua service (org.darktable.service.Remote.Lua).

Run with the system python3 (needs PyGObject) inside a private session bus. Every Lua string it
receives is appended, JSON-encoded, to the file named by DTMCP_STUB_LOG, and "ok" is returned.
"""
import json
import os
import sys

from gi.repository import Gio, GLib

XML = """<node><interface name="org.darktable.service.Remote">
<method name="Lua"><arg type="s" name="script" direction="in"/><arg type="s" name="result" direction="out"/></method>
</interface></node>"""
LOG = os.environ["DTMCP_STUB_LOG"]


def on_call(conn, sender, path, iface, method, params, invocation):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(params.unpack()[0]) + "\n")
    invocation.return_value(GLib.Variant("(s)", ("ok",)))


def on_bus(conn, name):
    info = Gio.DBusNodeInfo.new_for_xml(XML)
    conn.register_object("/darktable", info.interfaces[0], on_call, None, None)


def on_name(conn, name):
    print("READY", flush=True)


Gio.bus_own_name(Gio.BusType.SESSION, "org.darktable.service", Gio.BusNameOwnerFlags.NONE, on_bus, on_name, None)
GLib.MainLoop().run()
