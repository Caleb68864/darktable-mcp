"""Offline tests for blend controls (set_blend) and parametric masks (add_parametric_mask).

The binary layout, the unit conversions and the availability of blend modes asserted here were
measured against real darktable 5.6.0 renders (darktable-cli and a live session); see the
README section on masks.
"""

from __future__ import annotations

import math
import struct

import pytest

from darktable_mcp import masks, server
from tests.test_masks import PLAIN, FakeDarktable, _entry, _reparse, _sidecar


def _blend(sidecar: masks.Sidecar, operation: str = "exposure") -> bytes:
    return sidecar.latest(operation).blendop


def _u32(blob: bytes, offset: int) -> int:
    return struct.unpack_from("<I", blob, offset)[0]


def _f32(blob: bytes, offset: int) -> float:
    return struct.unpack_from("<f", blob, offset)[0]


def _with_cst(cst: int, operation: str = "exposure") -> masks.Sidecar:
    blob = bytearray(masks._default_blend())
    struct.pack_into("<i", blob, 4, cst)
    return _sidecar(_entry(2, operation, bytes(8), 5, blend=bytes(blob)))


CIRCLE = [{"type": "circle", "x": 0.5, "y": 0.5, "radius": 0.1}]


# ---- layout ---------------------------------------------------------------------------------

def test_default_blob_matches_the_documented_layout():
    blob = masks._default_blend()
    assert len(blob) == 420
    assert _u32(blob, 0) == 0 and struct.unpack_from("<i", blob, 4)[0] == 4 and _u32(blob, 8) == 0x18
    assert _f32(blob, 16) == 100.0 and _u32(blob, 36) == 5          # opacity, feathering guide
    assert struct.unpack_from("<4f", blob, 68) == (0.0, 0.0, 1.0, 1.0)  # blendif_parameters[0]
    assert struct.unpack_from("<i", blob, 412)[0] == -1             # raster_mask_id


# ---- set_blend ------------------------------------------------------------------------------

def test_opacity_switches_on_uniform_blending_and_touches_nothing_else():
    sidecar = _sidecar()
    before = _blend(sidecar)
    result = masks.set_blend(sidecar, "exposure", opacity=50)
    after = _blend(_reparse(sidecar))
    changed = {i for i in range(420) if before[i] != after[i]}
    assert changed <= {0, 16, 17, 18, 19} and 0 in changed          # only mask_mode and the opacity float
    assert _u32(after, 0) == 1 and _f32(after, 16) == 50.0
    assert result["opacity"] == 50.0 and result["mask_mode"] == "uniform" and result["history_item"] == 2
    assert sidecar.history_end == 3                                   # exactly one entry appended


def test_full_opacity_with_normal_mode_switches_blending_off_again():
    sidecar = _sidecar()
    masks.set_blend(sidecar, "exposure", opacity=50)
    masks.set_blend(sidecar, "exposure", opacity=100)
    assert _blend(sidecar) == masks._default_blend()
    assert masks.list_masks(_reparse(sidecar), PLAIN)["modules"] == []


def test_opacity_survives_clearing_a_mask_and_keeps_blending_on():
    sidecar = _sidecar()
    masks.add_mask(sidecar, "exposure", CIRCLE, PLAIN)
    masks.set_blend(sidecar, "exposure", opacity=40)
    masks.clear_mask(sidecar, "exposure")
    blob = _blend(_reparse(sidecar))
    assert _u32(blob, 0) == 1 and _f32(blob, 16) == 40.0               # still blending uniformly at 40 %


def test_blend_mode_values_follow_darktable_enum_and_friendly_spelling():
    sidecar = _with_cst(3)                       # display-referred RGB offers the whole vocabulary
    expected = {"normal": 0x18, "multiply": 0x04, "screen": 0x09, "overlay": 0x0A, "softlight": 0x0B,
                "hardlight": 0x0C, "lighten": 0x02, "darken": 0x03, "difference": 0x17, "average": 0x05,
                "addition": 0x06, "subtract": 0x07}
    assert masks.BLEND_MODES == expected
    for name, value in expected.items():
        masks.set_blend(sidecar, "exposure", blend_mode=name)
        assert _u32(_blend(sidecar), 8) == value
    masks.set_blend(sidecar, "exposure", blend_mode=" Soft-Light ")
    assert _u32(_blend(sidecar), 8) == 0x0B
    assert masks.list_masks(sidecar, PLAIN)["modules"][0]["blend"]["blend_mode"] == "softlight"


def test_scene_referred_modules_refuse_modes_darktable_would_silently_turn_into_normal():
    sidecar = _sidecar()                         # cst 4: RGB (scene)
    for name in ("screen", "overlay", "softlight", "hardlight", "lighten", "darken"):
        with pytest.raises(masks.MaskError) as info:
            masks.set_blend(sidecar, "exposure", blend_mode=name)
        assert info.value.code == "blend_mode_unavailable" and "RGB (scene)" in str(info.value)
        assert "multiply" in str(info.value)
    for name in ("normal", "multiply", "difference", "average", "addition", "subtract"):
        masks.set_blend(sidecar, "exposure", blend_mode=name)
    assert sidecar.history_end == 2 + 6                    # the refusals wrote nothing


def test_unknown_blend_mode_lists_the_valid_ones():
    with pytest.raises(masks.MaskError) as info:
        masks.set_blend(_sidecar(), "exposure", blend_mode="vivid")
    assert info.value.code == "unknown_blend_mode" and "'multiply'" in str(info.value)
    with pytest.raises(masks.MaskError) as info:
        masks.set_blend(_sidecar(), "exposure", blend_mode=3)
    assert info.value.code == "unknown_blend_mode"


def test_reverse_flag_is_preserved_when_the_mode_changes():
    sidecar = _sidecar()
    blob = bytearray(_blend(sidecar))
    struct.pack_into("<I", blob, 8, 0x18 | 0x80000000)
    sidecar.latest("exposure").element.set(masks._DT + "blendop_params", masks.encode_blob(bytes(blob)))
    masks.set_blend(sidecar, "exposure", blend_mode="multiply")
    assert _u32(_blend(sidecar), 8) == 0x04 | 0x80000000
    assert masks.list_masks(sidecar, PLAIN)["modules"][0]["blend"]["blend_reversed"] is True


def test_mask_refinement_scales_and_needs_a_mask():
    sidecar = _sidecar()
    with pytest.raises(masks.MaskError) as info:
        masks.set_blend(sidecar, "exposure", mask_blur=10)
    assert info.value.code == "no_mask" and "add_parametric_mask" in info.value.hint
    masks.add_mask(sidecar, "exposure", CIRCLE, PLAIN)
    result = masks.set_blend(sidecar, "exposure", mask_feather=12, mask_blur=30, mask_contrast=-80,
                             mask_brightness=50)
    blob = _blend(_reparse(sidecar))
    assert (_f32(blob, 32), _f32(blob, 40)) == (12.0, 30.0)
    assert _f32(blob, 44) == pytest.approx(-0.8) and _f32(blob, 48) == pytest.approx(0.5)
    assert _u32(blob, 0) == 3 and struct.unpack_from("<i", blob, 24)[0] != 0     # the drawn mask is untouched
    assert (result["mask_feather"], result["mask_blur"], result["mask_contrast"], result["mask_brightness"]) \
        == (12.0, 30.0, -80.0, 50.0)
    # the same works on a parametric mask, and the forms are carried along
    parametric = _sidecar()
    masks.add_parametric_mask(parametric, "exposure", "luminance", 0, 30)
    masks.set_blend(parametric, "exposure", mask_blur=5)
    assert _f32(_blend(parametric), 40) == 5.0


def test_value_ranges_follow_the_blending_panel():
    sidecar = _sidecar()
    masks.add_mask(sidecar, "exposure", CIRCLE, PLAIN)
    for kwargs in ({"opacity": 101}, {"opacity": -1}, {"mask_feather": 251}, {"mask_blur": 100.5},
                   {"mask_contrast": 101}, {"mask_brightness": -101}, {"opacity": "half"},
                   {"opacity": float("nan")}, {"opacity": True}):
        with pytest.raises(masks.MaskError) as info:
            masks.set_blend(sidecar, "exposure", **kwargs)
        assert info.value.code == "bad_value"
    masks.set_blend(sidecar, "exposure", opacity=0, mask_feather=250, mask_blur=100, mask_contrast=100,
                    mask_brightness=-100)


def test_set_blend_errors():
    sidecar = _sidecar()
    for operation, kwargs, code in [("exposure", {}, "nothing_to_change"),
                                    ("sigmoid", {"opacity": 50}, "module_not_in_history")]:
        with pytest.raises(masks.MaskError) as info:
            masks.set_blend(sidecar, operation, **kwargs)
        assert info.value.code == code
    assert sidecar.history_end == 2


def test_modules_without_a_blend_colourspace_and_raw_modules():
    flat = bytearray(masks._default_blend())
    struct.pack_into("<i", flat, 4, 0)
    sidecar = _sidecar(_entry(2, "colorin", bytes(8), 7, blend=bytes(flat)))
    for call in (lambda: masks.set_blend(sidecar, "colorin", opacity=50),
                 lambda: masks.add_parametric_mask(sidecar, "colorin", "luminance", 0, 30)):
        with pytest.raises(masks.MaskError) as info:
            call()
        assert info.value.code == "no_blending"
    raw = _with_cst(1, "highlights")
    masks.set_blend(raw, "highlights", opacity=50)                 # opacity works on raw data...
    for kwargs in ({"blend_mode": "multiply"}, {"mask_blur": 3}):
        with pytest.raises(masks.MaskError) as info:                # ...nothing else is verified there
            masks.set_blend(raw, "highlights", **kwargs)
        assert info.value.code == "unsupported_colorspace"
    with pytest.raises(masks.MaskError) as info:
        masks.add_parametric_mask(raw, "highlights", "luminance", 0, 30)
    assert info.value.code == "unsupported_colorspace"


def test_old_blend_versions_are_refused():
    sidecar = _sidecar(_entry(2, "colorbalancergb", bytes(8), 5, blendop_version=13))
    with pytest.raises(masks.MaskError) as info:
        masks.set_blend(sidecar, "colorbalancergb", opacity=50)
    assert info.value.code == "unsupported_version"


# ---- parametric masks: luminance ------------------------------------------------------------

def _srgb_to_linear(percent: float) -> float:
    value = percent / 100.0
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def test_luminance_mask_writes_a_trapezoid_in_linear_light():
    sidecar = _sidecar()
    result = masks.add_parametric_mask(sidecar, "exposure", "luminance", 40, 60, 5)
    blob = _blend(_reparse(sidecar))
    assert _u32(blob, 0) == 5 and _u32(blob, 28) == 0x1               # uniform + parametric, channel 0 active
    params = struct.unpack_from("<4f", blob, 68)
    assert params == pytest.approx(tuple(_srgb_to_linear(v) for v in (35, 40, 60, 65)), rel=1e-5)
    assert _f32(blob, 324) == 0.0                                      # plain linear luminance, no boost
    assert result["mask"] == "parametric" and result["blend_colorspace"] == "RGB (scene)"
    assert result["parametric"] == [{"channel": "luminance", "low": 40.0, "high": 60.0, "soft": 5.0, "invert": False}]
    assert sidecar.history_end == 3


def test_open_ends_stay_open_so_highlights_above_white_are_selected():
    sidecar = _sidecar()
    masks.add_parametric_mask(sidecar, "exposure", "luminance", 70, 100, 10)
    params = struct.unpack_from("<4f", _blend(sidecar), 68)
    assert params[2] == 1.0 and params[3] == 1.0                        # darktable reads this as "no upper limit"
    masks.add_parametric_mask(sidecar, "exposure", "luminance", 0, 30, 10)
    params = struct.unpack_from("<4f", _blend(sidecar), 68)
    assert params[0] == 0.0 and params[1] == 0.0                        # and this as "no lower limit"


def test_shadow_ramp_is_clamped_at_black():
    sidecar = _sidecar()
    masks.add_parametric_mask(sidecar, "exposure", "luminance", 5, 30, 20)
    params = struct.unpack_from("<4f", _blend(sidecar), 68)
    assert params[0] == 0.0 and params[1] == pytest.approx(_srgb_to_linear(5), rel=1e-5)


def test_lab_luminance_uses_lightness_and_display_rgb_uses_linear_luminance():
    lab = _with_cst(2)
    masks.add_parametric_mask(lab, "exposure", "luminance", 40, 60, 0)
    p1, p2 = struct.unpack_from("<4f", _blend(lab), 68)[1:3]
    y = _srgb_to_linear(40)
    assert p1 == pytest.approx((116 * y ** (1 / 3) - 16) / 100, rel=1e-4)
    assert p2 > p1
    display = _with_cst(3)
    masks.add_parametric_mask(display, "exposure", "luminance", 40, 60, 0)
    assert struct.unpack_from("<4f", _blend(display), 68)[1] == pytest.approx(y, rel=1e-5)
    assert _blend(lab)[4:8] == struct.pack("<i", 2) and _blend(display)[4:8] == struct.pack("<i", 3)


def test_invert_sets_the_channel_polarity_bit():
    sidecar = _sidecar()
    masks.add_parametric_mask(sidecar, "exposure", "luminance", 40, 60, invert=True)
    assert _u32(_blend(sidecar), 28) == 0x1 | (1 << 16)
    masks.add_parametric_mask(sidecar, "exposure", "luminance", 40, 60)         # same channel again: replaced
    assert _u32(_blend(sidecar), 28) == 0x1
    assert masks.list_masks(sidecar, PLAIN)["modules"][0]["parametric"][0]["invert"] is False


def test_parametric_mask_keeps_a_drawn_mask_and_combines_with_it():
    sidecar = _sidecar()
    masks.add_mask(sidecar, "exposure", CIRCLE, PLAIN, invert=True)
    group = struct.unpack_from("<i", _blend(sidecar), 24)[0]
    result = masks.add_parametric_mask(sidecar, "exposure", "luminance", 0, 30)
    sidecar = _reparse(sidecar)
    blob = _blend(sidecar)
    assert _u32(blob, 0) == 7 and result["mask"] == "drawn+parametric"
    assert struct.unpack_from("<i", blob, 24)[0] == group and _u32(blob, 20) == 0x04      # drawn mask + its polarity kept
    assert len(sidecar.forms()) == 2                                                          # the shape list travels along
    listing = masks.list_masks(sidecar, PLAIN)["modules"][0]
    assert listing["shapes"] and listing["parametric"][0]["channel"] == "luminance" and listing["inverted"]


def test_channels_combine_and_replace_starts_over():
    sidecar = _sidecar()
    masks.add_mask(sidecar, "exposure", CIRCLE, PLAIN)
    masks.add_parametric_mask(sidecar, "exposure", "hue", 90, 150)
    masks.add_parametric_mask(sidecar, "exposure", "chroma", 10, 100)
    assert _u32(_blend(sidecar), 28) == (1 << 10) | (1 << 9)
    listing = masks.list_masks(_reparse(sidecar), PLAIN)["modules"][0]
    assert [p["channel"] for p in listing["parametric"]] == ["chroma", "hue"]
    masks.add_parametric_mask(sidecar, "exposure", "luminance", 0, 30, replace_existing=True)
    sidecar = _reparse(sidecar)
    blob = _blend(sidecar)
    assert _u32(blob, 28) == 0x1 and _u32(blob, 0) == 5 and struct.unpack_from("<i", blob, 24)[0] == 0
    assert struct.unpack_from("<4f", blob, 68 + 16 * 10) == (0.0, 0.0, 1.0, 1.0)      # the old hue range is gone
    assert not masks.list_masks(sidecar, PLAIN)["modules"][0]["shapes"]


def test_parametric_errors():
    sidecar = _sidecar()
    for args, code in [(("sigmoid", "luminance", 0, 30), "module_not_in_history"),
                       (("exposure", "brightness", 0, 30), "unknown_channel"),
                       (("exposure", "luminance", 30, 30), "bad_range"),
                       (("exposure", "luminance", 40, 30), "bad_range"),
                       (("exposure", "luminance", 0, 100), "bad_range"),
                       (("exposure", "luminance", 0, 101), "bad_value"),
                       (("exposure", "luminance", -1, 30), "bad_value"),
                       (("exposure", "luminance", "dark", 30), "bad_value"),
                       (("exposure", "hue", 100, 100), "bad_range"),
                       (("exposure", "hue", 0, 360), "bad_range"),
                       (("exposure", "hue", 361, 10), "bad_value"),
                       (("exposure", "hue", 100, 200, 140), "bad_range"),
                       (("exposure", "chroma", 50, 40), "bad_range")]:
        with pytest.raises(masks.MaskError) as info:
            masks.add_parametric_mask(sidecar, *args)
        assert info.value.code == code, args
    with pytest.raises(masks.MaskError) as info:
        masks.add_parametric_mask(sidecar, "exposure", "luminance", 0, 30, soft=-1)
    assert info.value.code == "bad_value"
    assert sidecar.history_end == 2


def test_hue_and_chroma_are_refused_where_they_are_not_verified():
    for cst in (2, 3):
        sidecar = _with_cst(cst)
        for channel in ("hue", "chroma"):
            with pytest.raises(masks.MaskError) as info:
                masks.add_parametric_mask(sidecar, "exposure", channel, 10, 50)
            assert info.value.code == "unsupported_channel" and "luminance" in str(info.value)


def test_unsupported_existing_mask_combination_is_refused_not_overwritten():
    sidecar = _sidecar()
    blob = bytearray(_blend(sidecar))
    struct.pack_into("<I", blob, 20, 0x02)                              # "inclusive" channel combination
    sidecar.latest("exposure").element.set(masks._DT + "blendop_params", masks.encode_blob(bytes(blob)))
    with pytest.raises(masks.MaskError) as info:
        masks.add_parametric_mask(sidecar, "exposure", "luminance", 0, 30)
    assert info.value.code == "unsupported_combine" and "replace" in info.value.hint
    masks.add_parametric_mask(sidecar, "exposure", "luminance", 0, 30, replace_existing=True)
    assert _u32(_blend(sidecar), 20) == 0


# ---- parametric masks: hue and chroma -------------------------------------------------------

def test_hue_scale_is_monotonic_and_round_trips():
    previous = None
    for degrees in range(0, 360, 5):
        param = masks._scene_hue_param(degrees)
        assert 0.0 <= param < 1.0
        assert masks._scene_hue_degrees(param) == pytest.approx(degrees, abs=0.01)
        if previous is not None and param > previous:
            assert param - previous < 0.2                               # no jumps except the one wrap
        previous = param
    # saturated sRGB green sits near 0.374 of a turn in darktable's JzCzhz, blue near 0.74
    assert masks._scene_hue_param(120) == pytest.approx(0.375, abs=0.02)
    assert masks._scene_hue_param(240) == pytest.approx(0.75, abs=0.02)


def _weight(blob: bytes, channel: int, value: float) -> float:
    """What darktable's _blendif_compute_factor gives `value` for one channel of a blend blob."""
    inverted = bool(_u32(blob, 28) & (1 << (16 + channel)))
    weight = masks._trapezoid_weight(list(struct.unpack_from("<4f", blob, 68 + 16 * channel)), value)
    return 1.0 - weight if inverted else weight


@pytest.mark.parametrize("low, high, soft", [(90, 150, 15), (200, 260, 0), (340, 20, 15), (350, 355, 3),
                                              (300, 100, 10), (0, 40, 20), (330, 335, 0), (150, 330, 10)])
def test_hue_range_selects_the_requested_colours_including_wrapped_ones(low, high, soft):
    sidecar = _sidecar()
    masks.add_parametric_mask(sidecar, "exposure", "hue", low, high, soft)
    blob = _blend(sidecar)
    width = (high - low) % 360
    for step in range(0, 360, 3):
        degrees = float(step)
        inside = (degrees - low) % 360 <= width
        distance = min((low - degrees) % 360, (degrees - high) % 360)
        weight = _weight(blob, 10, masks._scene_hue_param(degrees))
        if inside:
            assert weight > 0.99 or _near_seam(low, high, degrees), (low, high, soft, degrees, weight)
        elif distance > soft + 1:
            assert weight < 0.01 or _near_seam(low, high, degrees), (low, high, soft, degrees, weight)


def _near_seam(low: float, high: float, degrees: float) -> bool:
    """Soft edges that straddle the end of the hue scale are cut short; the plateau itself never is."""
    seam = masks._scene_hue_degrees(0.0)
    return abs((degrees - seam + 180) % 360 - 180) < 25


def test_seam_cases_are_stored_exactly_and_report_the_cut():
    # the seam of the hue scale is in the plateau: stored as the inverted complement, nothing is lost
    params, inverted, cut = masks._circular_points(280, 340, 15, masks._scene_hue_param)
    assert inverted and not cut
    # the seam is in a ramp: the ramp is cut at the seam and flagged
    seam = masks._scene_hue_degrees(0.0)
    params, inverted, cut = masks._circular_points((seam + 10) % 360, (seam + 60) % 360, 20, masks._scene_hue_param)
    assert cut and not inverted and params[0] == 0.0
    params, inverted, cut = masks._circular_points(seam - 60, seam - 10, 20, masks._scene_hue_param)
    assert cut and params[3] == 1.0
    sidecar = _sidecar()
    result = masks.add_parametric_mask(sidecar, "exposure", "hue", (seam + 10) % 360, (seam + 60) % 360, 20)
    assert any("soft edge was shortened" in warning for warning in result["warnings"])
    assert masks.add_parametric_mask(_sidecar(), "exposure", "hue", 90, 150)["warnings"] == []


def test_hue_ranges_that_contain_neutral_grey_warn():
    result = masks.add_parametric_mask(_sidecar(), "exposure", "hue", 160, 210)
    assert any("neutral greys" in warning and "chroma" in warning for warning in result["warnings"])
    assert masks.add_parametric_mask(_sidecar(), "exposure", "hue", 20, 50)["warnings"] == []
    inverted = masks.add_parametric_mask(_sidecar(), "exposure", "hue", 90, 150, invert=True)
    assert any("neutral greys" in warning for warning in inverted["warnings"])


def test_listing_reports_a_hue_range_as_the_colours_it_selects():
    for low, high, invert in [(90, 150, False), (350, 40, False), (280, 340, False), (90, 150, True)]:
        sidecar = _sidecar()
        masks.add_parametric_mask(sidecar, "exposure", "hue", low, high, 15, invert=invert)
        entry = masks.list_masks(_reparse(sidecar), PLAIN)["modules"][0]["parametric"][0]
        assert entry["channel"] == "hue" and entry["soft"] == pytest.approx(15, abs=1.5)
        if not invert:
            assert (entry["low"], entry["high"]) == (pytest.approx(low, abs=0.2), pytest.approx(high, abs=0.2))
        else:
            assert (entry["low"], entry["high"]) == (pytest.approx(high + 15, abs=1.5), pytest.approx(low - 15, abs=1.5))


def test_chroma_uses_a_scaled_boost_factor_and_keeps_the_open_top():
    sidecar = _sidecar()
    masks.add_parametric_mask(sidecar, "exposure", "chroma", 40, 100, 10)
    blob = _blend(sidecar)
    assert _u32(blob, 28) == 1 << 9
    assert struct.unpack_from("<4f", blob, 68 + 16 * 9) == pytest.approx((0.3, 0.4, 1.0, 1.0))
    assert _f32(blob, 324 + 4 * 9) == pytest.approx(math.log2(0.03))
    assert _f32(blob, 324 + 4 * 8) == _f32(masks._default_blend(), 324 + 4 * 8)       # Jz untouched
    entry = masks.list_masks(sidecar, PLAIN)["modules"][0]["parametric"][0]
    assert entry == {"channel": "chroma", "low": 40.0, "high": 100.0, "soft": 10.0, "invert": False}


# ---- clearing and listing -------------------------------------------------------------------

def test_clear_mask_kinds():
    sidecar = _sidecar()
    masks.add_mask(sidecar, "exposure", CIRCLE, PLAIN)
    masks.add_parametric_mask(sidecar, "exposure", "luminance", 0, 30)
    assert masks.clear_mask(sidecar, "exposure", kind="parametric") == {
        "module": "exposure", "history_item": 4, "shapes_removed": 0, "parametric_removed": True}
    blob = _blend(sidecar)
    assert _u32(blob, 0) == 3 and _u32(blob, 28) == 0 and struct.unpack_from("<i", blob, 24)[0] != 0
    assert struct.unpack_from("<64f", blob, 68) == (0.0, 0.0, 1.0, 1.0) * 16
    with pytest.raises(masks.MaskError) as info:
        masks.clear_mask(sidecar, "exposure", kind="parametric")
    assert info.value.code == "no_mask"
    masks.add_parametric_mask(sidecar, "exposure", "luminance", 0, 30)
    assert masks.clear_mask(sidecar, "exposure", kind="drawn")["shapes_removed"] == 1
    assert _u32(_blend(sidecar), 0) == 5
    assert masks.clear_mask(sidecar, "exposure")["parametric_removed"] is True
    cleared = _blend(sidecar)
    assert cleared[:324] == masks._default_blend()[:324] and cleared[388:] == masks._default_blend()[388:]
    with pytest.raises(masks.MaskError) as info:
        masks.clear_mask(sidecar, "exposure")
    assert info.value.code == "no_mask"
    with pytest.raises(masks.MaskError) as info:
        masks.clear_mask(sidecar, "exposure", kind="some")
    assert info.value.code == "bad_kind"


def test_clearing_the_scene_referred_boost_factors_restores_darktables_defaults():
    sidecar = _sidecar()
    default = _blend(sidecar)
    masks.add_parametric_mask(sidecar, "exposure", "chroma", 40, 100)
    masks.clear_mask(sidecar, "exposure", kind="parametric")
    boost = struct.unpack_from("<16f", _blend(sidecar), 324)
    assert [i for i, value in enumerate(boost) if value] == [8, 9, 12, 13]       # what darktable itself writes
    assert boost[8] == pytest.approx(-6.64385619)


def test_listing_shows_blend_settings_and_skips_untouched_modules():
    sidecar = _sidecar()
    assert masks.list_masks(sidecar, PLAIN)["modules"] == []
    masks.set_blend(sidecar, "exposure", opacity=60, blend_mode="multiply")
    entry = masks.list_masks(_reparse(sidecar), PLAIN)["modules"][0]
    assert entry["module"] == "exposure" and entry["shapes"] == [] and entry["parametric"] == []
    assert entry["blend"] == {"opacity": 60.0, "blend_mode": "multiply", "mask_mode": "uniform",
                              "blend_colorspace": "RGB (scene)"}
    assert entry["inverted"] is False


def test_listing_marks_channels_it_cannot_describe_instead_of_guessing():
    sidecar = _sidecar()
    blob = bytearray(_blend(sidecar))
    struct.pack_into("<I", blob, 0, 5)
    struct.pack_into("<I", blob, 28, 1 << 1)                            # the red channel, set up in darktable's panel
    struct.pack_into("<4f", blob, 68 + 16, 0.1, 0.2, 0.8, 0.9)
    sidecar.latest("exposure").element.set(masks._DT + "blendop_params", masks.encode_blob(bytes(blob)))
    entry = masks.list_masks(sidecar, PLAIN)["modules"][0]["parametric"][0]
    assert entry["channel"].startswith("channel 1") and entry["raw_range"] == pytest.approx([0.1, 0.2, 0.8, 0.9])


# ---- tool wiring ----------------------------------------------------------------------------

def test_set_blend_tool_round_trips_through_darktable(monkeypatch, tmp_path):
    fake = FakeDarktable(tmp_path, _sidecar().to_text())
    monkeypatch.setattr(server, "bridge", fake)
    result = server.set_blend("Exposure", opacity=50, blend_mode="Multiply")
    assert result["ok"] and result["result"]["opacity"] == 50.0 and result["result"]["blend_mode"] == "multiply"
    assert result["result"]["image"] == "IMG_1.jpg" and fake.calls == ["sidecar_info", "apply_sidecar"]
    blob = _blend(masks.Sidecar.parse(fake.applied))
    assert _f32(blob, 16) == 50.0 and _u32(blob, 8) == 0x04 and _u32(blob, 0) == 1
    assert "opacity" not in fake.sidecar.read_text()                    # the photo's own sidecar is left to darktable


def test_set_blend_tool_errors_are_structured_and_nothing_reaches_darktable(monkeypatch, tmp_path):
    fake = FakeDarktable(tmp_path, _sidecar().to_text())
    monkeypatch.setattr(server, "bridge", fake)
    assert server.set_blend("exposure")["error"] == "nothing_to_change"
    assert server.set_blend("exposure", opacity=150)["error"] == "bad_value"
    refused = server.set_blend("exposure", blend_mode="screen")
    assert refused["error"] == "blend_mode_unavailable" and "RGB (scene)" in refused["message"]
    assert server.set_blend("exposure", mask_blur=3)["error"] == "no_mask"
    assert server.set_blend("sigmoid", opacity=50)["error"] == "module_not_in_history"
    assert server.set_blend("../etc", opacity=50)["error"] == "unknown_module"
    assert server.set_blend("", opacity=50)["error"] == "bad_module"
    assert fake.applied is None


def test_add_parametric_mask_tool_and_clear_kind(monkeypatch, tmp_path):
    fake = FakeDarktable(tmp_path, _sidecar().to_text())
    monkeypatch.setattr(server, "bridge", fake)
    result = server.add_parametric_mask("exposure", "luminance", 0, 30, soft=10)
    assert result["ok"] and result["result"]["parametric"][0]["high"] == 30.0
    applied = masks.Sidecar.parse(fake.applied)
    assert _u32(applied.latest("exposure").blendop, 28) == 1
    fake.sidecar.write_text(fake.applied, encoding="utf-8")
    listing = server.list_masks()
    assert listing["result"]["modules"][0]["parametric"][0]["channel"] == "luminance"
    assert server.clear_mask("exposure", kind="drawn")["error"] == "no_mask"
    assert server.clear_mask("exposure", kind="bogus")["error"] == "bad_kind"
    assert server.clear_mask("exposure", kind="parametric")["result"]["parametric_removed"] is True


def test_add_parametric_mask_tool_errors(monkeypatch, tmp_path):
    fake = FakeDarktable(tmp_path, _sidecar().to_text())
    monkeypatch.setattr(server, "bridge", fake)
    assert server.add_parametric_mask("exposure", "luminance", 0, 30, invert="yes")["error"] == "bad_flag"
    assert server.add_parametric_mask("exposure", "luminance", 0, 30, replace=1)["error"] == "bad_flag"
    assert server.add_parametric_mask("exposure", "sharpness", 0, 30)["error"] == "unknown_channel"
    assert server.add_parametric_mask("exposure", "luminance", 30, 10)["error"] == "bad_range"
    assert server.add_parametric_mask("nope", "luminance", 0, 30)["error"] == "module_not_in_history"
    assert server.add_parametric_mask("../x", "luminance", 0, 30)["error"] == "unknown_module"
    assert fake.applied is None
