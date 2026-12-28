"""Offline tests for the module catalog and the tools built on it (list_modules, describe_module,
set_module_params, set_module for any module). The catalog itself was checked against a live
darktable 5.6.0: every setting was applied through `set_module_params` on a raw photo."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from darktable_mcp import controls, masks, server
from darktable_mcp.module_catalog import MODULES


def test_catalog_shape():
    assert len(MODULES) >= 55 and sum(len(m["controls"]) for m in MODULES.values()) >= 290
    for operation, module in MODULES.items():
        assert re.fullmatch(r"[a-z0-9_]+", operation) and module["title"] and module["purpose"]
        assert isinstance(module["masks"], bool)
        paths = [control["path"] for control in module["controls"].values()]
        assert len(set(paths)) == len(paths), operation
        for name, control in module["controls"].items():
            where = f"{operation}.{name}"
            assert re.fullmatch(r"[a-z0-9_]+", name), where
            assert control["path"].startswith(f"iop/{operation}/"), where
            if control["kind"] == "slider":
                assert control["min"] < control["max"], where
                if "default" in control:
                    assert control["min"] - 1e-6 <= control["default"] <= control["max"] + 1e-6, where
                if "usual" in control:
                    low, high = control["usual"]
                    assert control["min"] <= low < high <= control["max"], where
            elif control["kind"] == "dropdown":
                options = control["options"]
                assert len(options) >= 2 and len(set(options)) == len(options), where
            else:
                assert control["kind"] == "toggle", where


def test_catalog_agrees_with_the_older_tables():
    order = set(masks.BUILTIN_ORDERS[4])
    assert set(MODULES) <= order                          # every module is one darktable 5.6 has
    assert set(controls.MODULES.values()) <= set(MODULES)
    known = {control["path"] for module in MODULES.values() for control in module["controls"].values()}
    missing = {path for path in controls.CONTROLS.values() if path not in known and "@" not in path}
    assert missing <= {"iop/toneequal/smoothing diameter"}   # the hand-made controls are all in the catalog
    assert {op for op, module in MODULES.items() if module.get("raw_only")} == {
        "cacorrect", "demosaic", "highlights", "hotpixels", "rawdenoise"}


def test_lua_helper_knows_the_raw_only_modules_and_the_new_calls():
    lua = (Path(server.__file__).parent / "lua" / "dtmcp.lua").read_text(encoding="utf-8")
    assert "function dtmcp.set_param(path, kind, value, position)" in lua
    assert "function dtmcp.set_module_op(op, enabled, position)" in lua
    line = next(text for text in lua.splitlines() if text.startswith("local RAW_ONLY"))
    for operation, module in MODULES.items():
        assert (f"{operation} = true" in line) == bool(module.get("raw_only")), operation


def test_list_modules_and_search():
    reply = server.list_modules()
    assert reply["ok"] and reply["result"]["count"] == len(MODULES)
    bloom = next(m for m in reply["result"]["modules"] if m["module"] == "bloom")
    assert bloom == {"module": "bloom", "title": "bloom", "purpose": MODULES["bloom"]["purpose"],
                     "controls": 3, "masks": True}
    assert [m["module"] for m in server.list_modules("Orton")["result"]["modules"]] == ["bloom", "soften"]
    assert next(m for m in server.list_modules("demosaic")["result"]["modules"])["raw_only"] is True
    assert server.list_modules("no such thing")["result"] == {"modules": [], "count": 0}
    assert server.list_modules(5)["ok"] is False


@pytest.mark.parametrize("name, operation", [
    ("bloom", "bloom"), ("Split-Toning", "splittoning"), ("color calibration", "channelmixerrgb"),
    ("color_calibration", "channelmixerrgb"), ("denoise", "denoiseprofile"), ("  LENS correction ", "lens"),
    ("diffuse or sharpen", "diffuse"), ("local_contrast", "bilat"),
])
def test_modules_are_found_by_internal_name_title_or_friendly_name(name, operation):
    reply = server.describe_module(name)
    assert reply["ok"] and reply["result"]["module"] == operation


def test_describe_module():
    result = server.describe_module("vignette")["result"]
    by_name = {control["name"]: control for control in result["controls"]}
    assert by_name["brightness"] == {"name": "brightness", "label": "brightness", "kind": "slider",
                                     "min": -1, "max": 1, "default": -0.5}
    assert by_name["dithering"]["options"] == ["off", "8-bit output", "16-bit output"]
    assert by_name["automatic_ratio"]["kind"] == "toggle"
    lens = {control["name"]: control for control in server.describe_module("lens")["result"]["controls"]}
    assert lens["corrections"]["options"][1] == "all" and lens["vignette_strength"]["max"] == 1
    reply = server.describe_module("sharp")
    assert reply["error"] == "unknown_module" and "sharpen" in reply["message"]


class FakeBridge:
    def __init__(self, replies=None):
        self.calls, self.replies = [], replies or {}

    def call(self, name, *args, **kwargs):
        self.calls.append((name, *args))
        if name == "set_param":
            path, kind, value = args[0], args[1], args[2]
            if path in self.replies:
                return self.replies[path]
            if kind == "slider":
                return {"applied": value}
            if kind == "dropdown":
                control = next(c for m in MODULES.values() for c in m["controls"].values() if c["path"] == path)
                return {"index": control["options"].index(value)}
            return {"state": value}
        if name == "set_module_op":
            return {"enabled": args[1]}
        if name == "set_module":
            return {"module": args[0], "enabled": args[1]}
        raise AssertionError(name)


@pytest.fixture
def bridge(monkeypatch):
    fake = FakeBridge()
    monkeypatch.setattr(server, "bridge", fake)
    monkeypatch.setattr(server, "_extra_instances", set())
    return fake


def test_set_module_params_sends_each_setting_in_order(bridge):
    reply = server.set_module_params("vignette", {"brightness": -0.3, "Dithering": "8-BIT output", "automatic ratio": True})
    assert reply == {"ok": True, "result": {"module": "vignette", "applied": {
        "brightness": -0.3, "dithering": "8-bit output", "automatic_ratio": True}}}
    assert bridge.calls == [
        ("set_param", "iop/vignette/brightness", "slider", -0.3, 0),
        ("set_param", "iop/vignette/dithering", "dropdown", "8-bit output", 0),
        ("set_param", "iop/vignette/automatic ratio", "toggle", True, 0)]


def test_clamped_values_and_hidden_settings_are_reported(bridge):
    bridge.replies = {"iop/bloom/strength": {"applied": 99.99999},
                      "iop/bloom/size": {"error": "darktable did not accept this control on this photo"}}
    result = server.set_module_params("bloom", {"strength": 500, "size": 20, "threshold": 80})["result"]
    assert result["applied"] == {"strength": 99.99999, "threshold": 80.0} and result["clamped"] == ["strength"]
    assert list(result["failed"]) == ["size"]


def test_an_option_darktable_does_not_take_is_a_failure(bridge):
    bridge.replies = {"iop/vignette/dithering": {"index": 0}}
    reply = server.set_module_params("vignette", {"dithering": "16-bit output"})
    assert reply["ok"] is False and "does not offer" in reply["message"]


@pytest.mark.parametrize("module, params, code", [
    ("bloom", {"nope": 1}, "unknown_control"), ("bloom", {"strength": "40"}, "bad_value"),
    ("bloom", {"strength": True}, "bad_value"), ("bloom", {"strength": float("nan")}, "bad_value"),
    ("vignette", {"dithering": "purple"}, "bad_value"), ("vignette", {"dithering": 1}, "bad_value"),
    ("vignette", {"automatic_ratio": 1}, "bad_value"), ("bloom", {}, "bad_params"), ("bloom", [1], "bad_params"),
    ("bloom", {f"k{i}": 1 for i in range(41)}, "bad_params"), ("flux capacitor", {"a": 1}, "unknown_module"),
    ("bloom", {"strength": 10, "nope": 1}, "unknown_control"),
])
def test_nothing_is_sent_when_a_request_is_bad(bridge, module, params, code):
    reply = server.set_module_params(module, params)
    assert reply["ok"] is False and reply["error"] == code, reply
    assert bridge.calls == []


def test_bad_instance_is_refused(bridge):
    assert server.set_module_params("bloom", {"strength": 10}, instance=-1)["ok"] is False
    assert bridge.calls == []


def test_an_extra_instance_is_addressed_by_its_position(bridge, monkeypatch):
    monkeypatch.setattr(server, "_sidecar_edit", lambda edit, write=True: {"ok": True, "result": {"position": 2}})
    result = server.set_module_params("exposure", {"exposure": -0.5}, instance=1)["result"]
    assert result["instance"] == 1 and bridge.calls == [("set_param", "iop/exposure/exposure", "slider", -0.5, 2)]


def test_set_module_reaches_every_catalog_module(bridge):
    assert server.set_module("lens", True) == {"ok": True, "result": {"module": "lens", "enabled": True}}
    assert server.set_module("Split-Toning", False)["result"] == {"module": "splittoning", "enabled": False}
    assert server.set_module("denoise", True)["ok"] is True
    assert bridge.calls == [("set_module_op", "lens", True), ("set_module_op", "splittoning", False),
                            ("set_module", "denoise", True)]
    assert server.set_module("flux capacitor", True)["error"] == "unknown_module"
    assert server.set_module("lens", "yes")["error"] == "bad_enabled"
