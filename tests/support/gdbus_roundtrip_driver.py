"""Drive the real Bridge.raw_lua through real gdbus against the stub service (inside dbus-run-session).

Usage: python gdbus_roundtrip_driver.py <stub-python> <stub-script> <values.json> <log-file>
"""
import json
import os
import subprocess
import sys
import time

from darktable_mcp import bridge as bridge_mod

stub_python, stub_script, values_file, log = sys.argv[1:5]
env = dict(os.environ, DTMCP_STUB_LOG=log)
stub = subprocess.Popen([stub_python, stub_script], stdout=subprocess.PIPE, text=True, env=env)
try:
    assert stub.stdout.readline().strip() == "READY"
    b = bridge_mod.Bridge(gdbus="gdbus", timeout=15)
    for value in json.load(open(values_file, encoding="utf-8")):
        try:
            b.raw_lua(f"return {bridge_mod._lua_literal(value)}")
        except Exception as exc:  # recorded so the test can report every failing value
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(json.dumps("--GDBUS-ERROR: " + str(exc)) + "\n")
finally:
    stub.terminate()
    stub.wait(5)
