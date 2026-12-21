"""Blitz 2026-12-21 hardening: size/count limits, unpaired surrogates, gdbus hint."""

from __future__ import annotations

import pytest
from PIL import Image

from darktable_mcp import bridge, config, headless


def test_render_proofs_rejects_bad_size(tmp_path):
    for size in (0, -5, headless.MAX_EDGE + 1):
        with pytest.raises(ValueError, match="size"):
            headless.render_proofs(tmp_path, tmp_path / "out", size=size)


def test_render_rejects_oversized_max_size(tmp_path):
    raw = tmp_path / "a.raw"
    raw.write_bytes(b"x")
    with pytest.raises(ValueError, match="max_size"):
        headless.render(raw, tmp_path / "o.jpg", max_size=headless.MAX_EDGE + 1)


def test_contact_sheet_caps_image_count(tmp_path):
    paths = [tmp_path / f"{i}.jpg" for i in range(headless.MAX_SHEET_IMAGES + 1)]
    with pytest.raises(ValueError, match="too many images"):
        headless.contact_sheet(paths)


def test_contact_sheet_clamps_columns(tmp_path):
    import io

    p = tmp_path / "a.jpg"
    Image.new("RGB", (10, 10), "red").save(p)
    data = headless.contact_sheet([p] * 40, columns=10**6)
    # 30 columns max -> 2 rows of 80px tiles + 24px labels (40 columns would be a single row).
    assert Image.open(io.BytesIO(data)).size == (2400, 2 * (80 + 24))


def test_lua_literal_rejects_lone_surrogate():
    with pytest.raises(ValueError, match="surrogate"):
        bridge._lua_literal("a\ud800b")


def test_missing_gdbus_hint_is_platform_specific(monkeypatch):
    monkeypatch.setattr(config, "_is_windows", lambda: False)
    b = bridge.Bridge(gdbus="/nonexistent/gdbus")
    with pytest.raises(bridge.DarktableError) as info:
        b.raw_lua("return 1")
    assert "libglib2.0-bin" in info.value.hint


def test_render_proofs_and_contact_sheet_expand_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (tmp_path / "raws").mkdir()
    result = headless.render_proofs("~/raws", "~/proofs")
    assert result["total"] == 0 and (tmp_path / "proofs").is_dir()
    Image.new("RGB", (8, 8), "blue").save(tmp_path / "a.jpg")
    assert headless.contact_sheet(["~/a.jpg"])[:2] == b"\xff\xd8"


# --- argument validation that must not rely on the MCP schema alone -----------------------

from darktable_mcp import server  # noqa: E402


def _no_bridge(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: pytest.fail("bridge must not be called"))


@pytest.mark.parametrize("tool,kwargs", [
    (server.list_images, {"limit": "5"}),
    (server.list_images, {"limit": 2.5}),
    (server.list_images, {"limit": True}),
    (server.list_images, {"filter": 7}),
    (server.list_images, {"filter": "x" * 256}),
    (server.list_collection, {"limit": None}),
    (server.list_collection, {"limit": "many"}),
    (server.set_rating, {"rating": True}),
    (server.set_rating, {"rating": 2.0}),
    (server.build_starter_styles, {"image_query": "  "}),
    (server.build_starter_styles, {"image_query": 5}),
    (server.set_metadata, {"field": "title", "value": "x" * 10001}),
    (server.set_metadata, {"field": "title", "value": None}),
    (server.create_style_from_current, {"name": "n", "description": "x" * 10001}),
    (server.export_headless, {"query_or_path": "", "out_path": "/tmp/o.jpg"}),
    (server.export_headless, {"query_or_path": "a", "out_path": ""}),
    (server.export_headless, {"query_or_path": "a", "out_path": "/tmp/o.jpg", "max_size": -1}),
    (server.export_headless, {"query_or_path": "a", "out_path": "/tmp/o.jpg", "max_size": "big"}),
    (server.render_proofs, {"folder": "/tmp", "out_dir": "/tmp/p", "size": 0}),
    (server.render_proofs, {"folder": "/tmp", "out_dir": "/tmp/p", "size": "x"}),
])
def test_bad_arguments_return_structured_errors(monkeypatch, tool, kwargs):
    _no_bridge(monkeypatch)
    result = tool(**kwargs)
    assert result["ok"] is False and result["error"].startswith("bad_")


def test_list_limits_still_clamp(monkeypatch):
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: calls.append(a) or {})
    server.list_images(limit=10**6)
    server.list_images(limit=-4)
    server.list_collection(limit=10**6)
    assert [c[-1] for c in calls] == [500, 1, 1000]


def test_get_preview_rejects_non_integer_size(monkeypatch):
    _no_bridge(monkeypatch)
    with pytest.raises(ValueError, match="integer"):
        server.get_preview("big")


# --- bug hunt: bridge replies, concurrency, missing darktable, long names -----------------

import threading  # noqa: E402
import time  # noqa: E402

from darktable_mcp import bridge as bridge_mod  # noqa: E402


def test_truncated_json_reply_is_an_error_not_a_string(monkeypatch):
    b = bridge_mod.Bridge(gdbus="gdbus")
    b._helper_loaded = True
    monkeypatch.setattr(b, "raw_lua", lambda *a, **k: '{"images": [{"name": "a"')
    with pytest.raises(bridge_mod.DarktableError, match="malformed reply"):
        b.call("list_images")


def test_plain_text_reply_is_still_returned(monkeypatch):
    b = bridge_mod.Bridge(gdbus="gdbus")
    b._helper_loaded = True
    monkeypatch.setattr(b, "raw_lua", lambda *a, **k: "just text")
    assert b.call("x") == "just text"


def test_concurrent_calls_are_serialised(monkeypatch):
    b = bridge_mod.Bridge(gdbus="gdbus")
    b._helper_loaded = True
    active, peak = [0], [0]
    guard = threading.Lock()

    def slow(*a, **k):
        with guard:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.02)
        with guard:
            active[0] -= 1
        return "{}"

    monkeypatch.setattr(b, "raw_lua", slow)
    threads = [threading.Thread(target=b.call, args=("x",)) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert peak[0] == 1


def test_restart_refuses_before_stopping_when_darktable_missing(monkeypatch):
    monkeypatch.setattr(bridge_mod, "darktable_launchable", lambda: False)
    monkeypatch.setattr(bridge_mod, "_stop_darktable", lambda timeout: pytest.fail("must not stop darktable"))
    result = server.restart_darktable(confirm=True)
    assert result["ok"] is False and result["error"] == "darktable_not_found"


def test_launch_failure_is_a_clear_error(monkeypatch, tmp_path):
    monkeypatch.setattr(bridge_mod.config, "darktable_exe", lambda: str(tmp_path / "nope"))
    monkeypatch.setattr(bridge_mod.tempfile, "gettempdir", lambda: str(tmp_path))
    with pytest.raises(bridge_mod.DarktableError, match="could not launch"):
        bridge_mod._launch_darktable()


def test_overlong_output_names_are_rejected(monkeypatch, tmp_path):
    _no_bridge(monkeypatch)
    name = str(tmp_path / ("a" * 300 + ".jpg"))
    assert server.export_image(name)["ok"] is False
    assert server.export_headless("x", name)["error"] == "bad_out_path"


def test_lua_json_encoder_keeps_integers_exact_and_floats_precise(tmp_path):
    import json
    import shutil
    import subprocess
    from pathlib import Path

    lua = shutil.which("lua5.4") or shutil.which("lua")
    if not lua:
        pytest.skip("Lua interpreter is not installed")
    helper = Path(bridge_mod.HELPER_PATH).as_posix()
    script = tmp_path / "enc.lua"
    script.write_text(
        'package.preload["darktable"] = function() return setmetatable({}, {__index = function() '
        "return setmetatable({}, {__index = function() return function() end end, "
        "__call = function() end}) end}) end\n"
        f'dofile("{helper}")\n'
        "print(dtmcp._encode({id = 1234567, lat = 48.858370, inf = math.huge, nan = 0/0}))\n",
        encoding="utf-8",
    )
    out = subprocess.run([lua, str(script)], capture_output=True, text=True, check=True).stdout
    data = json.loads(out)
    assert data == {"id": 1234567, "lat": 48.85837, "inf": None, "nan": None}
