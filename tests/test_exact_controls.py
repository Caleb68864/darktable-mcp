"""Unit tests for exact controls and recipe tools; the live bridge is always mocked."""

import math

from darktable_mcp import controls, server


def test_adjust_surfaces_lua_noop(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *args, **kwargs: {"error": "current view is not the darkroom"})
    out = server.adjust("exposure", "up")
    assert out["ok"] is False
    assert out["error"] == "darktable_error"


def test_set_control_calls_lua_and_converts_exposure(monkeypatch):
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *args, **kwargs: calls.append(args) or
                        {"ok": True, "path": controls.CONTROLS["exposure"], "readback": 0.5})
    out = server.set_control("exposure", 1.25)
    assert calls == [("set_control", "exposure", 1.25)]
    assert out["ok"] is True
    assert out["result"]["value"] == 0.5
    assert out["result"]["units"] == "EV"


def test_set_control_unknown_and_nonfinite_values():
    assert server.set_control("made_up", 1)["error"] == "unknown_control"
    assert server.set_control("exposure", math.inf)["error"] == "bad_value"


def test_unknown_control_returns_normalized_readback(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *args, **kwargs: {"readback": 0.25})
    out = server.set_control("global_vibrance", 10)
    assert out["result"]["normalized"] == 0.25
    assert "readback" not in out["result"]


def test_set_module_and_white_balance_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *args, **kwargs: calls.append(args) or {"ok": True})
    assert server.set_module("color_calibration", False)["ok"]
    assert server.set_white_balance("as_shot")["ok"]
    assert calls == [("set_module", "color_calibration", False), ("set_white_balance", "as_shot")]
    assert server.set_module("bad", True)["error"] == "unknown_module"
    assert server.set_white_balance("kelvin")["error"] == "unknown_white_balance"


def test_apply_named_recipe_serializes_known_steps(monkeypatch):
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *args, **kwargs: calls.append(args) or {"steps": []})
    out = server.apply_recipe("night_lights", reset=False)
    assert out["ok"]
    assert calls[0][0] == "apply_recipe"
    assert calls[0][1] == (
        "module|color_calibration|false;module|denoise|true;"
        "control|global_vibrance|15.0;control|shadows|10.0;"
        "control|highlights|-15.0;control|exposure|1.2"
    )
    assert "\n" not in calls[0][1]  # newlines break the Lua literal once gdbus unescapes them
    assert calls[0][2] is False


def test_apply_recipe_validates_steps_and_named_resolution(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *args, **kwargs: {"steps": []})
    assert server.apply_recipe("unknown")["error"] == "unknown_recipe"
    assert server.apply_recipe([{"control": "unknown", "value": 1}])["error"] == "unknown_control"
    assert server.apply_recipe([{"control": "exposure", "value": math.nan}])["error"] == "bad_value"
    assert server.apply_recipe([{"module": "denoise", "enabled": 1}])["error"] == "bad_recipe_step"
    assert server.apply_recipe([{"white_balance": "daylight"}])["error"] == "bad_recipe_step"
    assert server.apply_recipe([{"control": "exposure", "value": 1}, {"module": "denoise"}])["error"] == "bad_recipe_step"


def test_recipe_steps_reference_known_actions():
    for recipe, steps in controls.RECIPES.items():
        assert steps, recipe
        for step in steps:
            if "control" in step:
                assert step["control"] in controls.CONTROLS
            elif "module" in step:
                assert step["module"] in controls.MODULES
            else:
                assert step["white_balance"] in controls.WHITE_BALANCE_MODES


def test_list_recipes():
    assert server.list_recipes() == {"ok": True, "result": {"recipes": sorted(controls.RECIPES)}}
