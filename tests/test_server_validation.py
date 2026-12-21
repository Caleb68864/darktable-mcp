"""Tool input validation and honest recipe results, without a live darktable."""

from __future__ import annotations

import math
import tempfile
from pathlib import Path

import pytest

from darktable_mcp import server

_STYLE_FILE = (Path(tempfile.mkdtemp(prefix="dtmcp_val_")) / "style.dtstyle").as_posix()
Path(_STYLE_FILE).write_text("<dtstyle/>", encoding="utf-8")


@pytest.mark.parametrize("tool,args", [
    (server.open_in_darkroom, ("",)),
    (server.open_in_darkroom, ("  \t",)),
    (server.copy_edit, ("",)),
    (server.copy_edit, ("  \t",)),
])
def test_empty_photo_queries_are_rejected_before_bridge(monkeypatch, tool, args):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: pytest.fail("bridge must not be called"))
    result = tool(*args)
    assert result["ok"] is False and result["error"] == "bad_query"


@pytest.mark.parametrize("amount", [0, 11, 2.5, True])
def test_adjust_rejects_invalid_amount(monkeypatch, amount):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: pytest.fail("bridge must not be called"))
    result = server.adjust("brightness", "up", amount)
    assert result["ok"] is False and result["error"] == "bad_amount"


@pytest.mark.parametrize("amount", [1, 10])
def test_adjust_accepts_boundary_amounts(monkeypatch, amount):
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *a: calls.append(a) or {})
    assert server.adjust("brightness", "up", amount)["ok"] is True
    assert calls[0][-1] == amount


@pytest.mark.parametrize("tool,limit,expected", [
    (server.list_images, 0, 1),
    (server.list_images, 10_000, 500),
    (server.list_collection, 5000, 1000),
])
def test_list_limits_are_clamped(monkeypatch, tool, limit, expected):
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *a: calls.append(a) or {})
    tool(limit=limit)
    assert calls[0][-1] == expected


@pytest.mark.parametrize("latitude,longitude,elevation", [
    (91, 0, None), (0, -181, None), (math.nan, 0, None), (0, 0, math.inf),
])
def test_set_location_rejects_invalid_values_before_bridge(monkeypatch, latitude, longitude, elevation):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: pytest.fail("bridge must not be called"))
    result = server.set_location(latitude, longitude, elevation)
    assert result["ok"] is False and result["error"] == "bad_location"


def test_set_location_accepts_valid_values(monkeypatch):
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *a: calls.append(a) or {})
    assert server.set_location(45.5, -122.6)["ok"] is True
    assert calls[0][1:3] == (45.5, -122.6)


@pytest.mark.parametrize("size", [-1, 20_000])
def test_export_image_rejects_bad_size_before_bridge(monkeypatch, tmp_path, size):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: pytest.fail("bridge must not be called"))
    result = server.export_image(str(tmp_path / "out.jpg"), max_size=size)
    assert result["ok"] is False and result["error"] == "bad_size"


def test_export_image_accepts_size(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: calls.append(a) or {})
    assert server.export_image(str(tmp_path / "out.jpg"), max_size=2560)["ok"] is True
    assert calls[0][3] == 2560


@pytest.mark.parametrize("tag", ["  ", "x" * 300])
def test_add_tag_rejects_invalid_name_before_bridge(monkeypatch, tag):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: pytest.fail("bridge must not be called"))
    result = server.add_tag(tag)
    assert result["ok"] is False and result["error"] == "bad_name"


def test_add_tag_trims_name_before_bridge(monkeypatch):
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *a: calls.append(a) or {})
    assert server.add_tag("  barn ")["ok"] is True
    assert calls[0][1] == "barn"


@pytest.mark.parametrize("tool,args,expected_method", [
    (server.remove_tag, ("  keeper ",), "remove_tag"),
    (server.apply_style, ("  matte ",), "apply_style"),
    (server.delete_style, ("  old ",), "delete_style"),
    (server.create_style_from_current, ("  new ",), "create_style_from_current"),
    (server.export_style, ("  share ", tempfile.gettempdir()), "export_style"),
    (server.import_style, (_STYLE_FILE,), "import_style"),
])
def test_style_and_tag_names_are_trimmed(monkeypatch, tool, args, expected_method):
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *a: calls.append(a) or {})
    assert tool(*args)["ok"] is True
    assert calls[0][0] == expected_method
    assert calls[0][1] == args[0].strip()


def test_apply_recipe_reports_failed_step(monkeypatch):
    raw = {"steps": [{"ok": True}, {"ok": False, "error": "x"}]}
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: raw)
    result = server.apply_recipe([{"control": "brightness", "value": 0.5}])
    assert result == {"ok": False, "error": "recipe_step_failed",
                      "message": "1 of 2 recipe steps failed", "result": raw}


def test_apply_recipe_preserves_success_when_all_steps_succeed(monkeypatch):
    raw = {"steps": [{"ok": True}, {"ok": True}]}
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: raw)
    result = server.apply_recipe([{"control": "brightness", "value": 0.5}])
    assert result == {"ok": True, "result": raw}
