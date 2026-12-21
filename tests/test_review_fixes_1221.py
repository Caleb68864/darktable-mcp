"""Fixes from the independent review of the 2026-12-21 merges."""

from __future__ import annotations

import pytest

from darktable_mcp import bridge as bridge_mod
from darktable_mcp import server


# --- 1: gdbus argument quoting ------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("return 1", "'return 1'"),
    ("a\\b", "'a\\\\b'"),
    ("it's", "'it\\'s'"),
    ('say "hi"', "'say \"hi\"'"),
    ("a\nb\rc\x01\x7f", "'a\\u000ab\\u000dc\\u0001\\u007f'"),
    ("Café 日本", "'Café 日本'"),
])
def test_gvariant_string_quoting(text, expected):
    assert bridge_mod._gvariant_string(text) == expected


def test_raw_lua_sends_a_quoted_gvariant_string(monkeypatch):
    seen = []

    class Done:
        returncode, stdout, stderr = 0, "('ok',)", ""

    monkeypatch.setattr(bridge_mod.subprocess, "run", lambda cmd, **k: seen.append(cmd) or Done())
    bridge_mod.Bridge(gdbus="gdbus").raw_lua('return "a\\\\b"')
    assert seen[0][-1] == "'return \"a\\\\\\\\b\"'"


# --- 2 and 9: path handling ---------------------------------------------------------------

class _WindowsStylePath:
    """Behaves like a Windows Path whose str() uses backslashes, so the test runs anywhere."""

    def __init__(self, value):
        self.value = value

    def expanduser(self):
        return self

    def is_absolute(self):
        return True

    def is_file(self):
        return True

    is_dir = exists = is_file

    def as_posix(self):
        return self.value.replace("\\", "/")

    def __str__(self):
        return self.value.replace("/", "\\")


def test_local_path_returns_forward_slashes_even_for_windows_style_paths(monkeypatch):
    monkeypatch.setattr(server, "Path", _WindowsStylePath)
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: calls.append(a) or {})
    assert server.import_style("C:/Users/me/looks/a.dtstyle")["ok"] is True
    assert calls == [("import_style", "C:/Users/me/looks/a.dtstyle")]


def test_relative_paths_are_rejected(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: pytest.fail("must not reach darktable"))
    result = server.import_images("photos/2026")
    assert result["ok"] is False and result["error"] == "bad_path" and "absolute" in result["message"]


def test_path_with_edge_spaces_is_not_stripped(monkeypatch, tmp_path):
    odd = tmp_path / " spaced "
    odd.mkdir()
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: calls.append(a) or {})
    assert server.import_images(str(odd))["ok"] is True
    assert calls[0][1] == odd.as_posix()


def test_export_image_path_is_sent_with_forward_slashes(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: calls.append(a) or {})
    assert server.export_image(str(tmp_path / "out.jpg"))["ok"] is True
    assert "\\" not in calls[0][1]


# --- 3: stop waits for the process to be reaped after SIGKILL -----------------------------

def test_stop_waits_after_sigkill_so_restart_does_not_report_stop_failed(monkeypatch):
    import signal

    monkeypatch.setattr(bridge_mod.os, "name", "posix")
    state = {"killed": False, "polls_after_kill": 0}

    def ids():
        if not state["killed"]:
            return [7]
        state["polls_after_kill"] += 1
        return [7] if state["polls_after_kill"] < 4 else []  # takes a few polls to disappear

    def kill(pid, sig):
        if sig == signal.SIGKILL:
            state["killed"] = True

    monkeypatch.setattr(bridge_mod, "_process_ids", ids)
    monkeypatch.setattr(bridge_mod.os, "kill", kill)
    monkeypatch.setattr(bridge_mod.time, "sleep", lambda s: None)
    bridge_mod._stop_darktable(timeout=0)
    assert bridge_mod._process_running() is False


# --- 4: unwritable launch log must not block the relaunch ---------------------------------

def test_launch_survives_unwritable_log_file(monkeypatch):
    launched = {}
    real_open = open

    def deny(path, *a, **k):
        if str(path).endswith("darktable-mcp.log"):
            raise PermissionError("owned by another user")
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", deny)
    monkeypatch.setattr(bridge_mod.subprocess, "Popen", lambda cmd, **kw: launched.update(kw) or object())
    bridge_mod._launch_darktable()
    assert launched["stdout"] is bridge_mod.subprocess.DEVNULL


# --- 5: build_starter_styles must not claim success when Lua reports errors ---------------

def _starter_bridge(monkeypatch, adjust=None, create=None, listing=None):
    calls = []

    def fake(func, *a, **k):
        calls.append((func, a))
        if func == "open_in_darkroom":
            return {"ok": True}
        if func == "list_styles":
            return listing if listing is not None else {"styles": []}
        if func == "adjust":
            return adjust or {"ok": True}
        if func == "create_style_from_current":
            return create or {"ok": True}
        return {}

    monkeypatch.setattr(server.bridge, "call", fake)
    return calls


def test_starter_styles_report_failed_adjust(monkeypatch):
    calls = _starter_bridge(monkeypatch, adjust={"error": "slider nan"})
    result = server.build_starter_styles("IMG_1")
    assert result["ok"] is False and result["failed"]
    assert result["created"] == []
    assert not [c for c in calls if c[0] == "create_style_from_current"]
    assert calls[-1][0] == "reset_current"


def test_starter_styles_report_failed_style_creation(monkeypatch):
    _starter_bridge(monkeypatch, create={"error": "style exists"})
    result = server.build_starter_styles("IMG_1")
    assert result["ok"] is False and result["created"] == []


def test_starter_styles_do_not_recreate_everything_when_listing_fails(monkeypatch):
    calls = _starter_bridge(monkeypatch, listing={"error": "db locked"})
    result = server.build_starter_styles("IMG_1")
    assert result["ok"] is False and "db locked" in result["message"]
    assert not [c for c in calls if c[0] == "create_style_from_current"]


def test_starter_styles_success_still_ok(monkeypatch):
    _starter_bridge(monkeypatch)
    result = server.build_starter_styles("IMG_1")
    assert result["ok"] is True and result["result"]["created"]


# --- 6: apply_recipe step failures, step cap, scaled timeout ------------------------------

def test_recipe_step_count_is_capped(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: pytest.fail("must not reach darktable"))
    steps = [{"control": "brightness", "value": 0.1}] * (server.MAX_RECIPE_STEPS + 1)
    assert server.apply_recipe(steps)["error"] == "too_many_steps"


def test_recipe_timeout_scales_with_step_count(monkeypatch):
    seen = {}
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: seen.update(k) or {"steps": []})
    steps = [{"control": "brightness", "value": 0.1}] * 40
    server.apply_recipe(steps)
    assert seen["timeout"] >= 40 * 0.4 + 10


def test_recipe_rejects_boolean_values():
    assert server.apply_recipe([{"control": "brightness", "value": True}])["error"] == "bad_value"


def _run_lua_recipe(tmp_path, steps, failing_path):
    import shutil
    import subprocess
    from pathlib import Path

    lua = shutil.which("lua5.4") or shutil.which("lua")
    if not lua:
        pytest.skip("Lua interpreter is not installed")
    helper = Path(bridge_mod.HELPER_PATH).as_posix()
    script = tmp_path / "recipe.lua"
    script.write_text(f'''
local darkroom = {{}}
local dtstub = {{
  gui = {{
    views = {{ darkroom = darkroom }},
    current_view = function() return darkroom end,
    action = function(path, ...)
      if path == "{failing_path}" then error("action failed") end
      return 0.5
    end,
  }},
  control = {{ sleep = function() end }},
}}
package.preload["darktable"] = function() return dtstub end
dofile("{helper}")
io.write(dtmcp._call("apply_recipe", "{steps}", false))
''', encoding="utf-8")
    import json
    return json.loads(subprocess.run([lua, str(script)], capture_output=True, text=True, check=True).stdout)


def test_lua_recipe_reports_failed_module_and_white_balance_steps(tmp_path):
    out = _run_lua_recipe(tmp_path, "module|denoise|true;white_balance|as_shot|", "iop/denoiseprofile")
    assert [s["ok"] for s in out["steps"]] == [False, True]
    out = _run_lua_recipe(tmp_path, "white_balance|as_shot|", "iop/temperature/settings/as shot")
    assert out["steps"][0]["ok"] is False and "action failed" in out["steps"][0]["error"]


def test_lua_recipe_unknown_step_kind_is_a_failed_step_not_a_hole(tmp_path):
    out = _run_lua_recipe(tmp_path, "bogus|x|y;module|denoise|false", "none")
    assert out["steps"][0]["ok"] is False and out["steps"][1]["ok"] is True


# --- 7 and 8: bools as numbers, non-text arguments ----------------------------------------

@pytest.mark.parametrize("tool,kwargs", [
    (server.open_in_darkroom, {"query": 5}),
    (server.adjust, {"control": 1, "direction": "up"}),
    (server.adjust, {"control": "brightness", "direction": None}),
    (server.apply_look, {"look": 3}),
    (server.copy_edit, {"from_query": ["x"]}),
    (server.set_color_label, {"color": 4}),
    (server.set_metadata, {"field": 1, "value": "v"}),
    (server.export_image, {"path": 5}),
    (server.export_image, {"path": "/tmp/x.jpg", "format": 3}),
    (server.set_control, {"control": 9, "value": 1.0}),
    (server.set_module, {"module": 9, "enabled": True}),
    (server.set_white_balance, {"mode": 9}),
    (server.apply_style, {"name": 5}),
    (server.delete_style, {"name": 5}),
    (server.export_style, {"name": 5, "directory": "/tmp"}),
    (server.export_style, {"name": "n", "directory": 5}),
    (server.add_tag, {"tag": 5}),
    (server.remove_tag, {"tag": None}),
    (server.create_style_from_current, {"name": 5}),
    (server.import_images, {"path": 5}),
    (server.import_style, {"path": 5}),
    (server.open_in_darkroom, {"query": "x" * 5000}),
    (server.set_location, {"latitude": True, "longitude": 0}),
    (server.set_location, {"latitude": 0, "longitude": 0, "elevation": True}),
    (server.set_control, {"control": "brightness", "value": True}),
])
def test_wrong_typed_arguments_give_bad_errors_not_exceptions(monkeypatch, tool, kwargs):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: pytest.fail("must not reach darktable"))
    result = tool(**kwargs)
    assert result["ok"] is False and result["error"].startswith(("bad_", "unknown_"))


def test_contact_sheet_columns_reject_bool(tmp_path):
    from PIL import Image

    from darktable_mcp import headless

    p = tmp_path / "a.jpg"
    Image.new("RGB", (4, 4)).save(p)
    with pytest.raises(ValueError, match="columns"):
        headless.contact_sheet([p], columns=True)


def test_decorated_tools_keep_their_mcp_schema():
    import asyncio

    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert set(tools["adjust"].inputSchema["properties"]) == {"control", "direction", "amount"}
    assert tools["export_image"].inputSchema["properties"]["overwrite"]["default"] is False


# --- 10 and 12: Lua encoder objects, no-target mutations -----------------------------------

def _lua_json(tmp_path, body, selection="{}"):
    import json
    import shutil
    import subprocess
    from pathlib import Path

    lua = shutil.which("lua5.4") or shutil.which("lua")
    if not lua:
        pytest.skip("Lua interpreter is not installed")
    helper = Path(bridge_mod.HELPER_PATH).as_posix()
    script = tmp_path / "t.lua"
    script.write_text(f'''
local darkroom = {{}}
local dtstub = {{
  gui = {{ views = {{ darkroom = darkroom }}, current_view = function() return {{}} end,
           selection = function() return {selection} end, action = function() return 0.5 end }},
  control = {{ sleep = function() end }},
  tags = {{ create = function() error("tag must not be created without a target") end,
           find = function() return {{}} end }},
  styles = {{}},
  database = {{}},
}}
package.preload["darktable"] = function() return dtstub end
dofile("{helper}")
{body}
''', encoding="utf-8")
    out = subprocess.run([lua, str(script)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_lua_empty_gps_and_exif_encode_as_objects(tmp_path):
    out = _lua_json(tmp_path, 'io.write(dtmcp._encode({gps = dtmcp._object({}), exif = dtmcp._object({a = nil}), l = {}}))')
    assert out == {"gps": {}, "exif": {}, "l": []}


@pytest.mark.parametrize("call", [
    'dtmcp.set_rating(3, false)',
    'dtmcp.set_color_label("red", true, false)',
    'dtmcp.add_tag("x", false)',
    'dtmcp.remove_tag("x", false)',
])
def test_lua_mutations_without_a_target_report_an_error(tmp_path, call):
    out = _lua_json(tmp_path, f"io.write({call})")
    assert "no image" in out["error"]


# --- 11: lock covers raw_lua, waiting honours the caller's timeout ------------------------

def test_waiting_for_the_bridge_lock_honours_the_callers_timeout():
    import threading

    b = bridge_mod.Bridge(gdbus="gdbus", timeout=30)
    held, release = threading.Event(), threading.Event()

    def hold():
        with b._lock:
            held.set()
            release.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    held.wait(5)
    try:
        for call in (lambda: b.raw_lua("return 1", timeout=0.1), lambda: b.call("x", timeout=0.1)):
            with pytest.raises(bridge_mod.DarktableTimeout, match="still running"):
                call()
    finally:
        release.set()
        t.join()


def test_reset_helper_clears_flag_under_lock():
    b = bridge_mod.Bridge(gdbus="gdbus")
    b._helper_loaded = True
    b.reset_helper()
    assert b._helper_loaded is False


def test_dt_status_goes_through_the_lock(monkeypatch):
    owned = []
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: {"version": "5"})
    monkeypatch.setattr(server.bridge, "_raw_lua_locked",
                        lambda lua, timeout=None: owned.append(server.bridge._lock._is_owned()) or "lighttable")
    assert server.dt_status()["result"]["view"] == "lighttable"
    assert owned == [True]
