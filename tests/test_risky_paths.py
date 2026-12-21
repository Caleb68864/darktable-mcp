"""Coverage for risky code with no earlier tests: process stop, preview temp files, starter styles."""

from __future__ import annotations

import os
import signal
from pathlib import Path

import pytest

from darktable_mcp import bridge as bridge_mod
from darktable_mcp import headless, server


# --- _stop_darktable ----------------------------------------------------------------------

def _posix(monkeypatch):
    monkeypatch.setattr(bridge_mod.os, "name", "posix")


def test_stop_sends_sigterm_and_returns_when_process_exits(monkeypatch):
    _posix(monkeypatch)
    sent = []
    alive = [True]
    monkeypatch.setattr(bridge_mod, "_process_ids", lambda: [42] if alive[0] else [])
    monkeypatch.setattr(bridge_mod.os, "kill", lambda pid, sig: (sent.append((pid, sig)), alive.__setitem__(0, False)))
    bridge_mod._stop_darktable(timeout=1)
    assert sent == [(42, signal.SIGTERM)]


def test_stop_escalates_to_sigkill_after_grace_period(monkeypatch):
    _posix(monkeypatch)
    sent = []
    monkeypatch.setattr(bridge_mod, "_process_ids", lambda: [7])
    monkeypatch.setattr(bridge_mod.os, "kill", lambda pid, sig: sent.append(sig))
    monkeypatch.setattr(bridge_mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(bridge_mod, "KILL_WAIT_SECONDS", 0)
    bridge_mod._stop_darktable(timeout=0)
    assert sent == [signal.SIGTERM, signal.SIGKILL]


def test_stop_ignores_a_process_that_already_vanished(monkeypatch):
    _posix(monkeypatch)

    def gone(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(bridge_mod, "_process_ids", lambda: [9])
    monkeypatch.setattr(bridge_mod.os, "kill", gone)
    monkeypatch.setattr(bridge_mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(bridge_mod, "KILL_WAIT_SECONDS", 0)
    bridge_mod._stop_darktable(timeout=0)  # must not raise


def test_remove_stale_locks_only_removes_lock_files(monkeypatch, tmp_path):
    monkeypatch.setenv("DARKTABLE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "library.db.lock").write_text("1")
    (tmp_path / "library.db").write_text("data")
    removed = bridge_mod._remove_stale_locks()
    assert [Path(p).name for p in removed] == ["library.db.lock"]
    assert (tmp_path / "library.db").exists()


# --- get_preview ---------------------------------------------------------------------------

def _preview_tmp(monkeypatch):
    seen = []
    real = server.tempfile.mkstemp

    def tracking(*a, **k):
        fd, path = real(*a, **k)
        seen.append(path)
        return fd, path

    monkeypatch.setattr(server.tempfile, "mkstemp", tracking)
    return seen


def test_get_preview_returns_jpeg_and_removes_temp_file(monkeypatch):
    seen = _preview_tmp(monkeypatch)

    def render(func, path, size, timeout=None):
        Path(path).write_bytes(b"\xff\xd8jpeg")
        return {"ok": True}

    monkeypatch.setattr(server.bridge, "call", render)
    assert server.get_preview(500).data == b"\xff\xd8jpeg"
    assert seen and not os.path.exists(seen[0])


@pytest.mark.parametrize("reply,message", [
    ({"error": "no image"}, "could not render preview"),
    ({"ok": True}, "no image data"),  # darktable wrote nothing
])
def test_get_preview_failures_raise_clearly_and_clean_up(monkeypatch, reply, message):
    seen = _preview_tmp(monkeypatch)
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: reply)
    with pytest.raises(RuntimeError, match=message):
        server.get_preview()
    assert not os.path.exists(seen[0])


def test_get_preview_maps_bridge_errors_with_hint(monkeypatch):
    seen = _preview_tmp(monkeypatch)

    def down(*a, **k):
        raise bridge_mod.DarktableNotRunning("darktable is not running.", hint="Open the GUI.")

    monkeypatch.setattr(server.bridge, "call", down)
    with pytest.raises(RuntimeError, match="not running.*Open the GUI"):
        server.get_preview()
    assert not os.path.exists(seen[0])


# --- build_starter_styles ------------------------------------------------------------------

def test_build_starter_styles_resets_photo_even_when_a_step_fails(monkeypatch):
    calls = []

    def fake(func, *a, **k):
        calls.append(func)
        if func == "open_in_darkroom":
            return {"ok": True}
        if func == "list_styles":
            return {"styles": []}
        if func == "adjust":
            raise bridge_mod.DarktableHung("frozen")
        return {}

    monkeypatch.setattr(server.bridge, "call", fake)
    result = server.build_starter_styles("IMG_1")
    assert result["ok"] is False
    assert calls[-1] == "reset_current"


def test_build_starter_styles_skips_existing_and_reports_open_error(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda f, *a, **k: {"error": "no such image"})
    result = server.build_starter_styles("IMG_9")
    assert result["ok"] is False and "no such image" in result["message"]


# --- darktable-cli discovery ----------------------------------------------------------------

def test_find_cli_uses_bin_dir_then_path_then_explains(monkeypatch, tmp_path):
    name = "darktable-cli.exe" if os.name == "nt" else "darktable-cli"
    (tmp_path / name).write_text("")
    monkeypatch.setenv("DARKTABLE_BIN_DIR", str(tmp_path))
    assert headless.find_cli() == str(tmp_path / name)
    monkeypatch.setenv("DARKTABLE_BIN_DIR", str(tmp_path / "empty"))
    monkeypatch.setattr(headless.shutil, "which", lambda n: None)
    with pytest.raises(FileNotFoundError, match="DARKTABLE_BIN_DIR"):
        headless.find_cli()
