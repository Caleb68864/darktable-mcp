"""Regression tests for server-side hardening paths."""

from __future__ import annotations

import pytest

from darktable_mcp import server
import darktable_mcp.bridge as bridge_mod


def test_01_restart_does_not_cleanup_or_launch_if_process_survives(monkeypatch):
    calls = []
    monkeypatch.setattr(bridge_mod, "darktable_launchable", lambda: True)
    monkeypatch.setattr(bridge_mod, "_stop_darktable", lambda timeout: calls.append("stop"))
    monkeypatch.setattr(bridge_mod, "_process_running", lambda: True)
    monkeypatch.setattr(bridge_mod, "_remove_stale_locks", lambda: calls.append("locks"))
    monkeypatch.setattr(bridge_mod, "_launch_darktable", lambda: calls.append("launch"))

    result = server.restart_darktable(confirm=True)

    assert result["error"] == "stop_failed"
    assert calls == ["stop"]


def test_02_dt_status_none_result_is_returned_without_view(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *args, **kwargs: None)
    result = server.dt_status()
    assert result == {"ok": True, "result": None}


def test_03_dt_status_adds_view_to_success_result(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *args, **kwargs: {"version": "5.6"})
    monkeypatch.setattr(server.bridge, "raw_lua", lambda *args, **kwargs: "darkroom")
    assert server.dt_status()["result"]["view"] == "darkroom"


def test_04_export_image_requires_explicit_overwrite(monkeypatch, tmp_path):
    target = tmp_path / "photo.jpg"
    target.touch()
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *args, **kwargs: calls.append(args))

    result = server.export_image(str(target))
    assert result["error"] == "exists"
    assert calls == []

    result = server.export_image(str(target), overwrite=True)
    assert result["ok"] is True
    assert len(calls) == 1


def test_05_export_headless_requires_explicit_overwrite(monkeypatch, tmp_path):
    target = tmp_path / "photo.jpg"
    target.touch()
    calls = []
    monkeypatch.setattr(server, "_headless_resolve", lambda query: {"filename": "/photo.raw", "path": "/"})
    monkeypatch.setattr(server, "_headless_image_path", lambda image: tmp_path / "photo.raw")
    monkeypatch.setattr(server.bridge, "call", lambda *args, **kwargs: None)

    from darktable_mcp import headless
    monkeypatch.setattr(headless, "render", lambda *args, **kwargs: calls.append((args, kwargs)))

    result = server.export_headless("photo", str(target))
    assert result["error"] == "exists"
    assert calls == []


def test_06_build_starter_styles_resets_when_style_creation_raises(monkeypatch):
    calls = []

    def call(method, *args):
        calls.append(method)
        if method == "list_styles":
            return {"styles": []}
        if method == "create_style_from_current":
            raise RuntimeError("style failed")
        return {}

    monkeypatch.setattr(server.bridge, "call", call)
    result = server.build_starter_styles("photo")
    assert result["ok"] is False
    assert calls[-1] == "reset_current"


def test_07_apply_look_stops_after_failing_step(monkeypatch):
    look_name = next(name for name, steps in server.controls.LOOKS.items() if len(steps) >= 3)
    calls = []

    def call(method, control, direction, amount):
        calls.append(control)
        if len(calls) == 2:
            return {"error": "adjust failed"}
        return {"adjusted": control}

    monkeypatch.setattr(server.bridge, "call", call)
    result = server.apply_look(look_name)
    assert result["ok"] is False
    assert result["message"] == "adjust failed"
    assert result["failed_at"] == 1
    assert len(result["steps"]) == 1
    assert len(calls) == 2
