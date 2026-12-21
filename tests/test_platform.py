"""Platform paths and recovery behavior; process operations are always mocked."""

import subprocess

import pytest

from darktable_mcp import config, server
import darktable_mcp.bridge as bridge_mod
from darktable_mcp.bridge import Bridge, DarktableHung, DarktableTimeout


def test_config_paths_linux(monkeypatch, tmp_path):
    monkeypatch.setattr(config.sys, "platform", "linux")
    monkeypatch.setattr(config.os, "name", "posix")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("DARKTABLE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("DARKTABLE_BIN_DIR", raising=False)
    monkeypatch.setattr(config.shutil, "which", lambda name: "/usr/bin/" + name)
    assert config.config_dir() == str(tmp_path / "xdg" / "darktable")
    assert config.darktable_exe() == "/usr/bin/darktable"
    assert config.gdbus_path() == "/usr/bin/gdbus"
    assert not config.gdbus_path().endswith(".exe")


def test_config_paths_macos(monkeypatch, tmp_path):
    monkeypatch.setattr(config.sys, "platform", "darwin")
    monkeypatch.setattr(config.os, "name", "posix")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("DARKTABLE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("DARKTABLE_BIN_DIR", str(tmp_path / "bin"))
    assert config.config_dir() == str(tmp_path / ".config" / "darktable")
    assert config.darktable_exe() == str(tmp_path / "bin" / "darktable")


def test_config_paths_windows_and_overrides(monkeypatch, tmp_path):
    monkeypatch.setattr(config.sys, "platform", "win32")
    monkeypatch.setattr(config.os, "name", "nt")
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\Caleb\AppData\Local")
    monkeypatch.setenv("DARKTABLE_BIN_DIR", r"C:\darktable\bin")
    monkeypatch.delenv("DARKTABLE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    assert config.config_dir() == r"C:\Users\Caleb\AppData\Local\darktable"
    assert config.darktable_exe() == r"C:\darktable\bin\darktable.exe"
    assert config.gdbus_path().endswith("gdbus.exe")
    monkeypatch.setenv("DARKTABLE_CONFIG_DIR", str(tmp_path / "custom"))
    assert config.config_dir() == str(tmp_path / "custom")


def test_config_settle_override(monkeypatch):
    monkeypatch.setenv("DARKTABLE_MCP_SETTLE", "4.5")
    assert config.settle_seconds() == 4.5


def test_lock_files_use_config_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("DARKTABLE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "library.db.lock").touch()
    (tmp_path / "data.db.lock").touch()
    assert set(bridge_mod._lock_files()) == {
        str(tmp_path / "library.db.lock"), str(tmp_path / "data.db.lock")
    }


@pytest.mark.parametrize("running, error_type", [(True, DarktableHung), (False, DarktableTimeout)])
def test_timeout_classifies_process_state(monkeypatch, running, error_type):
    monkeypatch.setattr(bridge_mod, "_process_running", lambda: running)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(
        subprocess.TimeoutExpired(cmd="gdbus", timeout=1)))
    with pytest.raises(error_type) as caught:
        Bridge(gdbus="gdbus", timeout=1).raw_lua("return 1")
    if running:
        assert "restart_darktable(confirm=True)" in caught.value.hint


@pytest.mark.parametrize("running, error_type", [(True, DarktableHung), (False, DarktableTimeout)])
def test_gdbus_reported_timeout_classifies_process_state(monkeypatch, running, error_type):
    # Real hangs came back from gdbus itself (exit 1, "Error: Timeout was reached"),
    # not as a subprocess.TimeoutExpired — they must still be classified as hung.
    monkeypatch.setattr(bridge_mod, "_process_running", lambda: running)
    proc = subprocess.CompletedProcess(["gdbus"], 1, stdout="", stderr="Error: Timeout was reached\n")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: proc)
    with pytest.raises(error_type):
        Bridge(gdbus="gdbus", timeout=1).raw_lua("return 1")


def test_hung_error_maps_to_specific_code():
    result = server._guard(lambda: (_ for _ in ()).throw(DarktableHung("hung")))
    assert result["error"] == "hung"


def test_restart_requires_confirmation():
    result = server.restart_darktable()
    assert result["ok"] is False
    assert result["error"] == "confirmation_required"


def test_restart_orders_stop_cleanup_launch_poll_and_settle(monkeypatch):
    calls = []
    monkeypatch.setattr(bridge_mod, "darktable_launchable", lambda: True)
    monkeypatch.setattr(bridge_mod, "_stop_darktable", lambda timeout: calls.append("term"))
    monkeypatch.setattr(bridge_mod, "_remove_stale_locks", lambda: calls.append("locks") or ["a.lock"])
    monkeypatch.setattr(bridge_mod, "_launch_darktable", lambda: calls.append("launch"))
    monkeypatch.setattr(server, "dt_status", lambda: calls.append("poll") or {"ok": True})
    monkeypatch.setattr(config, "settle_seconds", lambda: 0)
    # restart_darktable checks the process after stopping it; do not run a real pgrep, whose
    # subprocess wait loop calls the (patched, global) time.sleep on a slow runner.
    monkeypatch.setattr(bridge_mod, "_process_running", lambda: False)
    monkeypatch.setattr(server.time, "sleep", lambda seconds: calls.append("settle"))
    server.bridge._helper_loaded = True
    result = server.restart_darktable(confirm=True)
    assert result["ok"] is True
    assert calls == ["term", "locks", "launch", "poll", "settle"]
    assert result["result"]["removed_locks"] == ["a.lock"]
    assert server.bridge._helper_loaded is False


def test_dt_status_adds_view_and_tolerates_view_failure(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: {"version": "5.6.2"})
    monkeypatch.setattr(server.bridge, "raw_lua", lambda *a, **k: "darkroom")
    assert server.dt_status()["result"]["view"] == "darkroom"
    monkeypatch.setattr(server.bridge, "raw_lua", lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
    assert server.dt_status()["result"]["view"] is None
