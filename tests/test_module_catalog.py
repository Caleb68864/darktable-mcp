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
    assert len(MODULES) >= 55 and sum(len(m["controls"]) for m in MODULES.values()) >= 380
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
            for other, values in control.get("when", {}).items():
                switch = module["controls"][other]
                assert other != name and values, where
                if switch["kind"] == "toggle":
                    assert values in ([True], [False]), where
                else:
                    assert switch["kind"] == "dropdown" and set(values) < set(switch["options"]), where
            assert "also" not in control or control.get("when"), where
            assert "needs" not in control or (isinstance(control["needs"], str) and not control.get("when")), where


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


def test_describe_module_says_which_mode_a_setting_needs():
    highlights = {c["name"]: c for c in server.describe_module("highlights")["result"]["controls"]}
    assert highlights["combine"]["only_when"] == "method is 'segmentation based'"
    assert highlights["strength"]["only_when"].startswith("method is 'segmentation based'; rebuild is 'generic' or ")
    assert "only_when" not in highlights["method"] and "only_when" not in highlights["clipping_threshold"]
    demosaic = {c["name"]: c for c in server.describe_module("demosaic")["result"]["controls"]}
    assert demosaic["iterations"]["only_when"] == "capture_sharpen is on"
    assert demosaic["sharp_center"]["only_when"] == "capture_sharpen is on; corner boost above 0"
    filmic = {c["name"]: c for c in server.describe_module("filmic rgb")["result"]["controls"]}
    assert filmic["hardness"]["only_when"] == "auto_adjust_hardness is off"


def test_the_setting_that_reveals_others_is_sent_first(bridge):
    reply = server.set_module_params("highlights", {"strength": 0.5, "iterations": 30, "rebuild": "generic",
                                                    "clipping_threshold": 0.9, "method": "segmentation based"})
    assert reply["ok"] and list(reply["result"]["applied"]) == ["clipping_threshold", "method", "iterations", "rebuild", "strength"]
    assert [call[1].rsplit("/", 1)[1] for call in bridge.calls] == [
        "clipping threshold", "method", "iterations", "rebuild", "strength"]


def test_a_hidden_setting_says_what_it_needs_and_the_rest_applies(bridge, monkeypatch):
    monkeypatch.setattr(server.time, "sleep", lambda _seconds: None)
    bridge.replies = {"iop/bilat/highlights": {"error": "darktable did not accept this control on this photo"}}
    reply = server.set_module_params("local contrast", {"highlights": 1.5, "detail": 2})
    assert reply["ok"] and reply["result"]["applied"] == {"detail": 2.0}
    assert "needs mode is 'local laplacian filter'" in reply["result"]["failed"]["highlights"]
    # asked twice: darktable may still be redrawing the module after the switch
    assert [call[1] for call in bridge.calls].count("iop/bilat/highlights") == 2
    alone = server.set_module_params("local contrast", {"highlights": 1.5})
    assert alone["ok"] is False and "local laplacian filter" in alone["message"]


def test_angle_sliders_have_their_real_limits():
    for module, name, low, high in (("ashift", "rotation", -180, 180), ("graduatednd", "rotation", -180, 180),
                                    ("colorbalancergb", "hue_shift", -180, 180), ("colorbalancergb", "gain_hue", 0, 360),
                                    ("blurs", "rotation", -1.5708, 1.5708), ("primaries", "tint_hue", -3.1416, 3.1416)):
        control = MODULES[module]["controls"][name]
        assert (control["min"], control["max"]) == (low, high), (module, name)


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


def test_a_setting_hidden_by_something_outside_the_module_says_so(bridge):
    described = {c["name"]: c for c in server.describe_module("demosaic")["result"]["controls"]}
    assert "dual or passthrough" in described["color_smoothing"]["only_when"]
    assert "PPG" in described["edge_threshold"]["only_when"]
    bridge.replies = {"iop/demosaic/color smoothing": {"error": "darktable did not accept this control on this photo"}}
    reply = server.set_module_params("demosaic", {"color_smoothing": "twice"})
    assert reply["ok"] is False and "dual or passthrough" in reply["message"] and "`demosaic`" in reply["message"]
    assert [call[1] for call in bridge.calls].count("iop/demosaic/color smoothing") == 1


def _vignette_sidecar(autoratio: int = 0, version: int = 4):
    import struct
    from tests.test_masks import _entry, _xmp
    params = struct.pack("<6fi2f2i", 80.0, 50.0, -0.5, -0.5, 0.0, 0.0, autoratio, 1.0, 1.0, 0, 1)
    return masks.Sidecar.parse(_xmp([_entry(0, "vignette", params, version)]))


def test_a_setting_actions_cannot_reach_is_written_to_the_sidecar(bridge, monkeypatch):
    import struct
    sidecar = _vignette_sidecar()
    monkeypatch.setattr(server, "_sidecar_edit",
                        lambda run, write=True: {"ok": True, "result": run(sidecar, None)})
    reply = server.set_module_params("vignette", {"width/height ratio": 0.6, "brightness": -0.3})
    assert reply["ok"] and reply["result"]["applied"] == {"brightness": -0.3, "width_height_ratio": 0.6}
    assert "warnings" not in reply["result"]
    # the action setting goes first, the stored one is never sent as an action
    assert bridge.calls == [("set_param", "iop/vignette/brightness", "slider", -0.3, 0),
                            ("set_module_op", "vignette", True)]
    values = struct.unpack("<6fi2f2i", sidecar.latest("vignette").params)
    assert values[7] == pytest.approx(0.6) and values[:4] == (80.0, 50.0, -0.5, -0.5) and values[8:] == (1.0, 0, 1)
    clamped = server.set_module_params("vignette", {"width_height_ratio": 5})["result"]
    assert clamped["applied"] == {"width_height_ratio": 2.0} and clamped["clamped"] == ["width_height_ratio"]
    described = {c["name"]: c for c in server.describe_module("vignette")["result"]["controls"]}
    assert "narrower" in described["width_height_ratio"]["note"]


def test_the_stored_setting_warns_when_ignored_and_refuses_what_it_cannot_read(bridge, monkeypatch):
    sidecar = _vignette_sidecar(autoratio=1)
    monkeypatch.setattr(server, "_sidecar_edit",
                        lambda run, write=True: {"ok": True, "result": run(sidecar, None)})
    reply = server.set_module_params("vignette", {"width_height_ratio": 0.6})
    assert reply["ok"] and "automatic ratio is on" in reply["result"]["warnings"][0]
    old = _vignette_sidecar(version=3)

    def edit(run, write=True):
        try:
            return {"ok": True, "result": run(old, None)}
        except masks.MaskError as exc:
            return {"ok": False, "error": exc.code, "message": str(exc)}

    monkeypatch.setattr(server, "_sidecar_edit", edit)
    reply = server.set_module_params("vignette", {"width_height_ratio": 0.6})
    assert reply["ok"] is False and "version 3" in reply["message"]


def test_base_curve_fusion_is_stored_through_the_sidecar(bridge, monkeypatch):
    import struct
    from tests.test_masks import _entry, _xmp
    layout = "<120f3i3iiffi"
    params = struct.pack(layout, *([0.0] * 120), 2, 0, 0, 2, 2, 2, 0, 1.0, 1.0, 1)
    sidecar = masks.Sidecar.parse(_xmp([_entry(0, "basecurve", params, 6)]))
    monkeypatch.setattr(server, "_sidecar_edit",
                        lambda run, write=True: {"ok": True, "result": run(sidecar, None)})
    alone = server.set_module_params("base curve", {"exposure_shift": 2})["result"]
    assert alone["applied"] == {"exposure_shift": 2.0} and "fusion is 'none'" in alone["warnings"][0]
    # given together, fusion is written first whatever the order, so nothing is reported as ignored
    reply = server.set_module_params("base curve", {"exposure bias": 0.5, "exposure_shift": 9, "fusion": "Three exposures"})
    result = reply["result"]
    assert result["applied"] == {"fusion": "three exposures", "exposure_bias": 0.5, "exposure_shift": 4.0}
    assert result["clamped"] == ["exposure_shift"] and "warnings" not in result
    values = struct.unpack(layout, sidecar.latest("basecurve").params)
    assert values[120:] == (2, 0, 0, 2, 2, 2, 2, 4.0, 0.5, 1)
    assert all(call[0] == "set_module_op" for call in bridge.calls)          # never sent as actions
    assert server.set_module_params("base curve", {"fusion": "four exposures"})["error"] == "bad_value"


def test_reading_a_control_never_performs_its_default_effect():
    """A read with size 0 opened the slider's or dropdown's popup in darktable (seen in screenshots of
    5.6.0, and one crash while such a popup was drawn); the helper reads with NaN instead."""
    lua = (Path(server.__file__).parent / "lua" / "dtmcp.lua").read_text(encoding="utf-8")
    assert "local READ = 0 / 0" in lua
    reads = re.findall(r'dt\.gui\.action\([^\n]*"(?:value|selection)", "", ([^)]+)\)', lua)
    assert len(reads) >= 6 and set(reads) == {"READ"}
