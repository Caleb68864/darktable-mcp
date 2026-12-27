"""Offline tests for the tone equalizer and colour equalizer tools; the live bridge is always faked.

The action paths, ranges, the zone maths and the steepness estimate were measured against a real
darktable 5.6.0 session (see the docstrings in `server.py`); these tests pin the exact bridge calls
and the arithmetic.
"""

from __future__ import annotations

import math
import re
import struct
from pathlib import Path

import pytest

from darktable_mcp import controls, server

LUA = (Path(controls.__file__).parent / "lua" / "dtmcp.lua").read_text(encoding="utf-8")


# ---- registries ----------------------------------------------------------------------------

def test_tone_bands_map_to_the_minus_eight_to_zero_ev_sliders():
    assert len(controls.TONE_BANDS) == len(controls.TONE_BAND_EV) == 9
    for name, ev in zip(controls.TONE_BANDS, controls.TONE_BAND_EV):
        assert controls.CONTROLS[name] == f"iop/toneequal/simple/{ev:+.0f} EV"
    assert controls.CONTROLS["tone_blacks"].endswith("/-8 EV")
    assert controls.CONTROLS["tone_midtones"].endswith("/-4 EV")
    assert controls.CONTROLS["tone_speculars"].endswith("/+0 EV")


def test_tone_and_colour_modules_are_known_by_friendly_name():
    assert controls.MODULES["tone_equalizer"] == "toneequal"
    assert controls.MODULES["color_equalizer"] == "colorequal"
    block = LUA.split("local MODULES = {", 1)[1].split("}", 1)[0]
    assert re.search(r'tone_equalizer\s*=\s*"toneequal"', block)
    assert re.search(r'color_equalizer\s*=\s*"colorequal"', block)


def test_lua_colour_hues_match_python():
    block = LUA.split("local COLOR_HUES = {", 1)[1].split("}", 1)[0]
    assert set(re.findall(r"(\w+)\s*=\s*true", block)) == set(controls.COLOR_HUES)


def test_the_slash_in_a_label_is_written_the_way_darktable_escapes_it():
    # "edges refinement/feathering": darktable's action paths write a slash inside a label as "@<"
    assert controls.CONTROLS["tone_feathering"] == "iop/toneequal/edges refinement@<feathering"


def test_colour_aliases_point_at_real_hues():
    assert set(controls.COLOR_ALIASES.values()) <= set(controls.COLOR_HUES)
    assert controls.COLOR_ALIASES["skin"] == "orange" and controls.COLOR_ALIASES["sky"] == "blue"
    assert controls.COLOR_ALIASES["foliage"] == controls.COLOR_ALIASES["grass"] == "green"
    assert controls.COLOR_ALIASES["teal"] == "cyan" and controls.COLOR_ALIASES["purple"] == "lavender"


def test_new_controls_go_through_set_control(monkeypatch):
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *args, **kwargs: calls.append(args) or
                        {"ok": True, "path": "p", "readback": 0.5, "applied": 0.5})
    out = server.set_control("tone_shadows", 0.5)
    assert calls == [("set_control", "tone_shadows", 0.5)]
    assert out["ok"] and out["result"]["value"] == 0.5 and out["result"]["clamped"] is False


def test_every_new_control_can_be_nudged_and_set_by_name():
    for name in (*controls.TONE_BANDS, "tone_mask_exposure", "tone_mask_contrast", "tone_smoothing",
                 "tone_feathering", "color_white_level", "color_hue_curve", "color_threshold", "color_contrast"):
        assert name in controls.CONTROLS


# ---- zone maths ----------------------------------------------------------------------------

@pytest.mark.parametrize("ev", controls.TONE_BAND_EV)
def test_zone_weights_add_up_to_one(ev):
    assert sum(controls.tone_zone_weights(ev).values()) == pytest.approx(1.0)


def test_equal_zones_give_a_flat_curve_and_zero_gives_zero():
    assert controls.tone_band_values({}) == [0.0] * 9
    assert controls.tone_band_values({z: 0.7 for z in controls.TONE_ZONES}) == pytest.approx([0.7] * 9)


def test_each_zone_fades_over_three_ev_and_the_outer_two_keep_their_ends():
    shadows = controls.tone_band_values({"shadows": 1.0})
    assert shadows == pytest.approx([1.0, 1.0, 2 / 3, 1 / 3, 0.0, 0.0, 0.0, 0.0, 0.0])
    midtones = controls.tone_band_values({"midtones": 1.0})
    assert midtones == pytest.approx([0.0, 0.0, 1 / 3, 2 / 3, 1.0, 2 / 3, 1 / 3, 0.0, 0.0])
    highlights = controls.tone_band_values({"highlights": -0.7})
    assert highlights == pytest.approx([0.0, 0.0, 0.0, 0.0, 0.0, -0.7 / 3, -1.4 / 3, -0.7, -0.7])


def test_zones_add_and_stay_inside_the_slider_limit():
    values = controls.tone_band_values({"shadows": 1.0, "highlights": -0.7})
    assert values[0] == pytest.approx(1.0) and values[8] == pytest.approx(-0.7)
    assert values[4] == pytest.approx(0.0)           # the middle between them is untouched
    extreme = controls.tone_band_values({"shadows": 2.0, "midtones": -2.0, "highlights": 2.0})
    assert all(abs(v) <= controls.TONE_BAND_LIMIT + 1e-9 for v in extreme)


def test_sane_inputs_keep_the_curve_monotonic():
    """A gain curve g(ev) turns input ev into ev + g(ev): that stays increasing while g falls by < 1 per EV."""
    for strength in (0.5, 1.0, 1.5, 2.0):
        for zone in controls.TONE_ZONES:
            for sign in (1, -1):
                values = controls.tone_band_values({zone: sign * strength})
                assert controls.tone_curve_drop(values) < 1.0, (zone, sign, strength)
    assert controls.tone_curve_drop([0.0, 0.5, 1.0]) == 0.0


def test_steepness_grows_with_mask_contrast_and_is_an_estimate_of_the_photo_curve():
    values = controls.tone_band_values({"shadows": 1.0})
    flat = controls.tone_steepness(values, 0.0)
    assert flat == pytest.approx(controls.tone_curve_drop(values) * controls.TONE_SLOPE_FACTOR)
    assert controls.tone_steepness(values, 1.0) == pytest.approx(2 * flat)
    assert controls.tone_steepness(values, -1.0) == pytest.approx(flat / 2)
    assert controls.tone_steepness([0.0] * 9, 2.0) == 0.0


# ---- tone_equalizer tool -------------------------------------------------------------------

class FakeBridge:
    """Records bridge calls and answers the tone and colour equalizer helpers.

    The wands move a mask slider on the `ignored_presses + 1`-th press, as darktable does once its
    mask has been computed; `fit_to` is where they take it (slider positions, 0.5 = 0 EV).
    """

    def __init__(self, start=(0.5, 0.5), fit_to=(0.8825, 0.55), ignored_presses=1, fail_on=None,
                 swallow=0, readable=True):
        self.calls = []
        self.swallow = swallow          # how many slider sets darktable "swallows": reports them, keeps nothing
        self.readable = readable        # whether the XMP sidecar can be read back
        self.tone = None                # the nine bands as the history holds them
        self.color = {"sat": [1.0] * 8, "hue": [0.0] * 8, "bright": [1.0] * 8}
        self.color_in_history = False
        self.position = {"exposure": start[0], "contrast": start[1]}
        self.fit_to = {"exposure": fit_to[0], "contrast": fit_to[1]}
        self.ignored_presses = ignored_presses
        self.presses = {"exposure": 0, "contrast": 0}
        self.fail_on = fail_on

    def names(self):
        return [call[0] for call in self.calls]

    def call(self, func, *args, **kwargs):
        self.calls.append((func, *args, *(("timeout", kwargs["timeout"]) if "timeout" in kwargs else ())))
        if func == self.fail_on:
            return {"error": "current view is not the darkroom"}
        if func == "tone_mask_prepare":
            return {"prepared": args[0]}
        if func == "tone_mask_state":
            return {"exposure_position": self.position["exposure"], "contrast_position": self.position["contrast"]}
        if func == "tone_mask_press":
            self.presses[args[0]] += 1
            if self.presses[args[0]] > self.ignored_presses:
                self.position[args[0]] = self.fit_to[args[0]]
            return {"pressed": args[0]}
        if func == "tone_equalizer":
            bands = {k: float(v) for k, v in (item.split("=") for item in args[0].split(";"))}
            if self.swallow > 0:
                self.swallow -= 1
            else:
                self.tone = list(bands.values())
            return {"bands": bands}
        if func == "color_equalizer":
            hue, sat, bright, shift = args
            index = list(controls.COLOR_HUES).index(hue)
            if self.swallow > 0:
                self.swallow -= 1
            else:
                self.color_in_history = True
                for key, value in (("sat", sat), ("bright", bright), ("hue", shift)):
                    if value is not None:
                        self.color[key][index] = value
            applied = {}
            if sat is not None:
                applied["saturation"] = sat
            if bright is not None:
                applied["brightness"] = bright
            if shift is not None:
                applied["hue_shift"] = shift
            return {"hue": hue, "applied": applied}
        raise AssertionError(func)

    def history(self, operation):
        """What `server._history_params` reads from the sidecar: the module's parameters as bytes."""
        self.calls.append(("sidecar_read", operation))
        if not self.readable:
            return False, None
        if operation == "toneequal":
            if self.tone is None:
                return True, None
            return True, struct.pack("<15f3i", *self.tone, *([0.0] * 6), 0, 0, 0)
        if self.color_in_history:
            return True, struct.pack("<6fi24ff", 0.1, 1.0, 0.0, 1.0, 1.5, 1.5, 1,
                                     *self.color["sat"], *self.color["hue"], *self.color["bright"], 0.0)
        return True, None


@pytest.fixture(autouse=True)
def read_history_from_the_fake(monkeypatch):
    """Whatever bridge a test installs also stands in for the sidecar the tools read back."""
    monkeypatch.setattr(server, "_history_params", lambda operation: server.bridge.history(operation))


@pytest.fixture()
def sleeps(monkeypatch):
    """Record (and skip) every pause the tools take."""
    pauses = []
    monkeypatch.setattr(server.time, "sleep", pauses.append)
    return pauses


@pytest.fixture()
def fake(monkeypatch, sleeps):
    bridge = FakeBridge()
    monkeypatch.setattr(server, "bridge", bridge)
    return bridge


def test_tone_equalizer_fits_the_mask_then_sets_all_nine_bands_and_reads_them_back(fake, sleeps):
    out = server.tone_equalizer(shadows=1.0, highlights=-0.7)
    assert fake.names() == (
        ["tone_mask_prepare"] * 4 + ["tone_mask_state"]
        + ["tone_mask_press", "tone_mask_state"] * 2        # exposure: the first press is ignored, the second moves it
        + ["tone_mask_press", "tone_mask_state"] * 2        # contrast likewise
        + ["tone_equalizer", "sidecar_read"])               # set, then checked against the history
    assert [call[1] for call in fake.calls[:4]] == ["enable", "collapse", "expand", "page"]
    assert [call[1] for call in fake.calls if call[0] == "tone_mask_press"] == ["exposure"] * 2 + ["contrast"] * 2
    assert fake.calls[-2][0] == "tone_equalizer" and fake.calls[-2][2:] == ("timeout", 60)
    assert fake.calls[-1] == ("sidecar_read", "toneequal")
    spec = fake.calls[-2][1]
    assert spec == ("tone_blacks=1.0;tone_deep_shadows=1.0;tone_shadows=0.6666666666666667;"
                    "tone_light_shadows=0.33333333333333337;tone_midtones=0.0;"
                    "tone_dark_highlights=-0.23333333333333334;tone_highlights=-0.4666666666666667;"
                    "tone_whites=-0.7;tone_speculars=-0.7")
    assert out["ok"]
    result = out["result"]
    assert result["zones_ev"] == {"shadows": 1.0, "midtones": 0.0, "highlights": -0.7}
    assert result["bands_ev"]["tone_blacks"] == 1.0 and result["bands_ev"]["tone_speculars"] == -0.7
    # slider positions 0.8825 / 0.55 on the -4..4 and -2..2 EV ranges are where darktable's wands put them
    assert result["mask"] == {"exposure_ev": 3.06, "contrast_ev": 0.2, "fitted": True,
                              "exposure_moved": True, "contrast_moved": True}
    assert result["steepness"] == pytest.approx(controls.tone_steepness(controls.tone_band_values(
        {"shadows": 1.0, "highlights": -0.7}), 0.2), abs=0.01)
    # darktable's window gets time between the steps, and between the two passes
    assert sleeps.count(0.5) == 4 and 2.0 in sleeps and 2.2 in sleeps and server._SET_SETTLE_SECONDS in sleeps


def test_tone_equalizer_without_auto_mask_only_reads_the_mask(fake):
    out = server.tone_equalizer(midtones=0.5, auto_mask=False)
    assert fake.names() == ["tone_mask_state", "tone_equalizer", "sidecar_read"]
    assert out["ok"] and out["result"]["mask"]["fitted"] is False
    assert out["result"]["mask"]["exposure_ev"] == 0.0 and out["result"]["mask"]["exposure_moved"] is None


def test_tone_equalizer_defaults_flatten_the_curve(fake):
    out = server.tone_equalizer(auto_mask=False)
    spec = fake.calls[-2][1]
    assert all(part.endswith("=0.0") for part in spec.split(";")) and len(spec.split(";")) == 9
    assert out["ok"]


def test_a_wand_that_never_moves_is_pressed_again_after_preparing_again_and_reported(monkeypatch, sleeps):
    bridge = FakeBridge(ignored_presses=99)
    monkeypatch.setattr(server, "bridge", bridge)
    out = server.tone_equalizer(shadows=0.3)
    assert bridge.names().count("tone_mask_press") == 16         # 2 rounds x 4 attempts x the two wands
    assert [c[1] for c in bridge.calls if c[0] == "tone_mask_prepare"] == [
        "enable", "collapse", "expand", "page", "collapse", "expand", "page"]
    assert out["ok"] and out["result"]["mask"]["exposure_moved"] is False
    assert "did not move" in out["result"]["warnings"][0]


def test_a_first_round_that_does_nothing_is_retried_once(monkeypatch, sleeps):
    bridge = FakeBridge(ignored_presses=4)                       # the first 4 presses of each wand are ignored
    monkeypatch.setattr(server, "bridge", bridge)
    out = server.tone_equalizer(shadows=0.3)
    assert bridge.presses["exposure"] == 5 and out["result"]["mask"]["exposure_moved"] is True
    assert [c[1] for c in bridge.calls if c[0] == "tone_mask_prepare"].count("expand") == 2


def test_tone_equalizer_refuses_a_curve_that_squeezes_tones_before_touching_a_band(monkeypatch, sleeps):
    bridge = FakeBridge(fit_to=(0.5, 0.5))                       # a flat mask scale: no extra spreading
    monkeypatch.setattr(server, "bridge", bridge)
    out = server.tone_equalizer(shadows=2.0)                     # 2/3 EV per band * 1.8 = 1.2
    assert out["ok"] is False and out["error"] == "tone_curve_too_steep"
    assert "tone_equalizer" not in bridge.names()                # the fit happened; no band was set
    assert "no band was changed" in out["message"]


def test_the_estimate_counts_the_fitted_mask_contrast(monkeypatch, sleeps):
    # the same request: fine on a flat mask scale, refused once the mask is spread over 2 EV more
    monkeypatch.setattr(server, "bridge", FakeBridge(fit_to=(0.5, 0.5)))
    assert server.tone_equalizer(shadows=1.0)["ok"]
    monkeypatch.setattr(server, "bridge", FakeBridge(fit_to=(0.5, 0.95)))     # +1.8 EV
    refused = server.tone_equalizer(shadows=1.0)
    assert refused["error"] == "tone_curve_too_steep" and "mask contrast of +1.8 EV" in refused["message"]


def test_a_contrast_slider_at_the_end_of_its_range_is_treated_as_its_extreme(monkeypatch, sleeps):
    monkeypatch.setattr(server, "bridge", FakeBridge(fit_to=(0.5, 1.0)))
    out = server.tone_equalizer(shadows=0.5)
    assert out["error"] == "tone_curve_too_steep"


def test_a_steep_but_acceptable_curve_warns(monkeypatch, sleeps):
    monkeypatch.setattr(server, "bridge", FakeBridge(fit_to=(0.5, 0.5)))
    out = server.tone_equalizer(shadows=1.0, midtones=-0.3, auto_mask=True)
    assert out["ok"] and out["result"]["steepness"] >= 0.6 and "steep" in out["result"]["warnings"][0]


def test_unmoved_mask_sliders_are_reported(monkeypatch, sleeps):
    monkeypatch.setattr(server, "bridge", FakeBridge(ignored_presses=99))
    out = server.tone_equalizer(shadows=0.1)
    assert out["ok"] and any("did not move" in w for w in out["result"]["warnings"])


def test_mask_value_past_the_slider_range_is_not_guessed(monkeypatch, sleeps):
    monkeypatch.setattr(server, "bridge", FakeBridge(start=(1.0, 0.0), ignored_presses=99))
    out = server.tone_equalizer(shadows=0.1, auto_mask=False)
    assert out["result"]["mask"]["exposure_ev"] is None and out["result"]["mask"]["contrast_ev"] is None


@pytest.mark.parametrize("kwargs", [
    {"shadows": 2.5}, {"highlights": -2.1}, {"midtones": math.nan}, {"shadows": math.inf},
    {"highlights": True}, {"shadows": "1"}, {"shadows": None},
])
def test_tone_equalizer_validates_zone_values(fake, kwargs):
    out = server.tone_equalizer(**kwargs)
    assert out["ok"] is False and out["error"].startswith("bad_")
    assert fake.calls == []


def test_the_extreme_bands_are_reached_through_the_tone_controls_not_extra_zones():
    import inspect
    assert list(inspect.signature(server.tone_equalizer).parameters) == ["shadows", "midtones", "highlights", "auto_mask"]


def test_tone_equalizer_validates_auto_mask(fake):
    assert server.tone_equalizer(auto_mask="yes")["error"] == "bad_auto_mask"
    assert fake.calls == []


@pytest.mark.parametrize("failing", ["tone_mask_prepare", "tone_mask_state", "tone_mask_press", "tone_equalizer"])
def test_tone_equalizer_reports_a_darktable_failure(monkeypatch, sleeps, failing):
    monkeypatch.setattr(server, "bridge", FakeBridge(fail_on=failing))
    out = server.tone_equalizer(shadows=0.5)
    assert out["ok"] is False and out["error"] == "darktable_error"


# ---- color_equalizer tool ------------------------------------------------------------------

def test_color_equalizer_converts_percent_to_darktable_multipliers(fake, sleeps):
    out = server.color_equalizer("green", saturation=-50, brightness=20, hue_shift=-15)
    call = ("color_equalizer", "green", 0.5, 1.2, -15.0, "timeout", 60)
    assert fake.calls == [call, ("sidecar_read", "colorequal")]     # set, then checked against the history
    assert sleeps == [server._SET_SETTLE_SECONDS]
    assert out == {"ok": True, "result": {"hue": "green", "saturation_percent": -50.0,
                                          "brightness_percent": 20.0, "hue_shift_degrees": -15.0}}


def test_color_equalizer_leaves_unnamed_channels_alone(fake):
    out = server.color_equalizer("Blue", saturation=30)
    assert fake.calls[0] == ("color_equalizer", "blue", 1.3, None, None, "timeout", 60)
    assert fake.calls[1] == ("sidecar_read", "colorequal")
    assert set(out["result"]) == {"hue", "saturation_percent"}


@pytest.mark.parametrize("alias,hue", [("skin", "orange"), ("SKY", "blue"), (" foliage ", "green"),
                                       ("grass", "green"), ("teal", "cyan"), ("purple", "lavender")])
def test_color_equalizer_accepts_plain_names(fake, alias, hue):
    assert server.color_equalizer(alias, saturation=10)["result"]["hue"] == hue
    assert fake.calls[0][1] == hue


@pytest.mark.parametrize("kwargs,error", [
    ({"hue": "mauve", "saturation": 1}, "unknown_hue"),
    ({"hue": 3, "saturation": 1}, "bad_hue"),
    ({"hue": "red"}, "nothing_to_set"),
    ({"hue": "red", "saturation": 101}, "bad_saturation"),
    ({"hue": "red", "brightness": -100.5}, "bad_brightness"),
    ({"hue": "red", "hue_shift": 181}, "bad_hue_shift"),
    ({"hue": "red", "hue_shift": math.nan}, "bad_hue_shift"),
    ({"hue": "red", "saturation": True}, "bad_saturation"),
])
def test_color_equalizer_validation(fake, kwargs, error):
    out = server.color_equalizer(**kwargs)
    assert out["ok"] is False and out["error"] == error
    assert fake.calls == []


def test_color_equalizer_hundred_percent_limits_are_allowed(fake):
    assert server.color_equalizer("red", saturation=-100, brightness=100, hue_shift=180)["ok"]
    assert fake.calls[0][2:5] == (0.0, 2.0, 180.0)


def test_a_swallowed_set_is_noticed_in_the_history_and_repeated(monkeypatch, sleeps):
    bridge = FakeBridge(swallow=2)                      # darktable reports the first two sets but keeps neither
    monkeypatch.setattr(server, "bridge", bridge)
    out = server.color_equalizer("green", saturation=-50)
    assert out["ok"] and bridge.names() == ["color_equalizer", "sidecar_read"] * 3
    assert bridge.color["sat"][3] == 0.5                # green is the fourth hue; the other seven stay at 1
    assert bridge.color["sat"][:3] + bridge.color["sat"][4:] == [1.0] * 7
    assert sleeps.count(server._SET_SETTLE_SECONDS) == 2 + 3


def test_tone_bands_are_checked_against_the_history_too(monkeypatch, sleeps):
    bridge = FakeBridge(swallow=1)
    monkeypatch.setattr(server, "bridge", bridge)
    out = server.tone_equalizer(shadows=0.5, auto_mask=False)
    assert out["ok"] and bridge.names() == ["tone_mask_state"] + ["tone_equalizer", "sidecar_read"] * 2
    assert bridge.tone[0] == 0.5 and bridge.tone[-1] == 0.0


@pytest.mark.parametrize("tool,kwargs", [("color_equalizer", {"hue": "red", "saturation": 20}),
                                         ("tone_equalizer", {"shadows": 0.5, "auto_mask": False})])
def test_a_setting_darktable_never_keeps_is_reported_not_claimed(monkeypatch, sleeps, tool, kwargs):
    bridge = FakeBridge(swallow=99)
    monkeypatch.setattr(server, "bridge", bridge)
    out = getattr(server, tool)(**kwargs)
    assert out["ok"] is False and out["error"] == "not_applied"
    assert bridge.names().count("sidecar_read") == server._SET_ATTEMPTS


@pytest.mark.parametrize("tool,kwargs,func", [("color_equalizer", {"hue": "red", "saturation": 20}, "color_equalizer"),
                                              ("tone_equalizer", {"shadows": 0.5, "auto_mask": False}, "tone_equalizer")])
def test_without_a_readable_sidecar_the_call_is_simply_made_twice(monkeypatch, sleeps, tool, kwargs, func):
    bridge = FakeBridge(readable=False)
    monkeypatch.setattr(server, "bridge", bridge)
    out = getattr(server, tool)(**kwargs)
    assert out["ok"] and bridge.names().count(func) == 2


def test_a_color_value_that_differs_from_the_request_does_not_count_as_kept(monkeypatch, sleeps):
    matches = server._color_params_match("blue", 0.75, 1.4, 30.0)
    good = struct.pack("<6fi24ff", 0.1, 1.0, 0.0, 1.0, 1.5, 1.5, 1,
                       *([1.0] * 5 + [0.75] + [1.0] * 2), *([0.0] * 5 + [30.0] + [0.0] * 2),
                       *([1.0] * 5 + [1.4] + [1.0] * 2), 0.0)
    assert matches(good)
    assert not matches(good[:100])
    off_by_hue = struct.pack("<6fi24ff", 0.1, 1.0, 0.0, 1.0, 1.5, 1.5, 1,
                             *([1.0] * 5 + [0.75] + [1.0] * 2), *([0.0] * 5 + [20.0] + [0.0] * 2),
                             *([1.0] * 5 + [1.4] + [1.0] * 2), 0.0)
    assert not matches(off_by_hue)


def test_color_equalizer_reports_a_darktable_failure(monkeypatch, sleeps):
    monkeypatch.setattr(server, "bridge", FakeBridge(fail_on="color_equalizer"))
    out = server.color_equalizer("red", saturation=10)
    assert out["ok"] is False and out["error"] == "darktable_error"


# ---- the Lua side --------------------------------------------------------------------------

def test_lua_helpers_exist_for_every_bridge_call_the_tools_make():
    for name in ("tone_mask_prepare", "tone_mask_state", "tone_mask_press", "tone_equalizer", "color_equalizer"):
        assert re.search(rf"function\s+dtmcp\.{name}\b", LUA), name


def test_lua_prepare_steps_are_the_ones_python_runs():
    block = LUA.split("local TONE_PREPARE_STEPS = {", 1)[1].split("\n}\n", 1)[0]
    assert re.findall(r"^\s*(\w+) = function", block, re.M) == ["enable", "collapse", "expand", "page"]


def test_lua_never_sleeps_inside_the_new_helpers():
    """A sleeping Lua call stalls darktable's redraws, which the mask wands and slider sets depend on."""
    block = LUA.split("-- ---- tone equalizer and color equalizer", 1)[1].split("function dtmcp.list_styles", 1)[0]
    assert "dt.control.sleep" not in block


# ---- guide ---------------------------------------------------------------------------------

def test_guide_explains_the_new_controls():
    guide = controls.INTENT_GUIDE
    for name in ("tone_equalizer", "color_equalizer", "tone_mask_exposure", "tone_mask_contrast"):
        assert name in guide
    for band in controls.TONE_BANDS:
        assert band in guide
    assert "add_parametric_mask" in guide.split("Tone and colour by range", 1)[1]
