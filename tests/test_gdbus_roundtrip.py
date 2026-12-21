"""Prove strings survive the real gdbus layer: Python -> gdbus -> D-Bus service -> Lua.

The stub service stands in for darktable's Remote.Lua method on a private session bus; the exact
source string it receives is then executed by lua5.4. This is NOT a check against a live darktable.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SUPPORT = Path(__file__).parent / "support"
VALUES = [
    "plain",
    "back\\slash",
    "trailing\\",
    "C:\\Users\\me\\Pictures\\a b.jpg",
    "new\nline",
    "car\rriage",
    "tab\there",
    "ctl\x01\x1f",
    "del\x7f",
    'dou"ble',
    "sin'gle",
    "\\n literal backslash-n",
    "Café 日本 😀",
    "",
    "-leading dash",
]


def _tools():
    missing = [t for t in ("gdbus", "dbus-run-session") if not shutil.which(t)]
    lua = shutil.which("lua5.4") or shutil.which("lua")
    if not lua:
        missing.append("lua5.4")
    system_python = shutil.which("python3", path="/usr/bin:/bin") or "/usr/bin/python3"
    if subprocess.run([system_python, "-c", "import gi"], capture_output=True).returncode != 0:
        missing.append("python3-gi (PyGObject for the stub D-Bus service)")
    return missing, lua, system_python


@pytest.mark.gdbus
def test_strings_round_trip_through_real_gdbus_into_lua(tmp_path):
    missing, lua, system_python = _tools()
    if missing:
        pytest.skip("gdbus round-trip needs: " + ", ".join(missing))
    values_file, log = tmp_path / "values.json", tmp_path / "received.jsonl"
    values_file.write_text(json.dumps(VALUES), encoding="utf-8")
    log.write_text("", encoding="utf-8")
    proc = subprocess.run(
        ["dbus-run-session", "--", sys.executable, str(SUPPORT / "gdbus_roundtrip_driver.py"),
         system_python, str(SUPPORT / "stub_darktable_service.py"), str(values_file), str(log)],
        capture_output=True, text=True, timeout=90,
    )
    assert proc.returncode == 0, proc.stderr
    received = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert len(received) == len(VALUES)
    failures = []
    for index, (value, source) in enumerate(zip(VALUES, received)):
        if source.startswith("--GDBUS-ERROR"):
            failures.append((value, source[:160]))
            continue
        script = tmp_path / f"r{index}.lua"
        script.write_text(source, encoding="utf-8")
        out = subprocess.run(
            [lua, "-e", f'io.stdout:write(assert(loadfile("{script.as_posix()}"))())'],
            capture_output=True,
        )
        if out.returncode != 0 or out.stdout != value.encode("utf-8"):
            failures.append((value, source, out.stdout, out.stderr.decode(errors="replace")[:120]))
    assert not failures, failures
