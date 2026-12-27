"""Offline tests for mask positions on a straightened (rotated) photo.

The maths follows darktable 5.6.0's `ashift.c` (`_homography`, `modify_roi_out`, `distort_transform`) for
a pure rotation, and was checked against real darktable-cli renders: with a +1 EV exposure masked to a
circle at display (0.3, 0.25) radius 0.08, the rendered circle's centre was within 1.8 px of the request
at every tested rotation (-7, -3, 2, 5, 10 degrees), crop-to-fit on and off, with and without an extra
crop, for orientations 0, 3, 5, 6, radius within 1%. The frame sizes below are what those renders had.
"""

from __future__ import annotations

import math
import struct

import pytest

from darktable_mcp import framing, masks
from tests.test_crop_and_controls import FLIP_AUTO, _entry, _xmp

PLAIN = masks.Geometry(1200, 800)


def _v5(entries: list[str], order_list: str = "") -> masks.Sidecar:
    text = _xmp(entries).replace("darktable:history_end=", 'darktable:iop_order_version="5" '
                                 + (f'darktable:iop_order_list="{order_list}" ' if order_list else "")
                                 + "darktable:history_end=", 1)
    return masks.Sidecar.parse(text)


def straightened(degrees: float, fit: bool = True, orientation: int | None = None, crop=None,
                 size: tuple[int, int] = (1200, 800)) -> tuple[masks.Sidecar, masks.Geometry]:
    flip = struct.pack("<i", -1 if orientation is None else orientation)
    sidecar = _v5([_entry(0, "flip", flip, 2)])
    geometry = sidecar.geometry(*size, None)
    framing.set_straighten(sidecar, geometry, degrees, fit)
    geometry = sidecar.geometry(*size, None)
    if crop:
        framing.set_crop(sidecar, geometry, *crop)
        geometry = sidecar.geometry(*size, None)
    return sidecar, geometry


def _ashift_entry(num: int, degrees: float = 5.0, shift_v: float = 0.0, shift_h: float = 0.0, shear: float = 0.0,
                  mode: int = 0, aspect: float = 1.0, box=(0.0, 1.0, 0.0, 1.0), version: int = 5) -> str:
    values = list(framing._ASHIFT_DEFAULTS)
    values[0:4] = degrees, shift_v, shift_h, shear
    values[7], values[8] = aspect, mode
    values[10:14] = box
    params = struct.pack(framing._ASHIFT_HEAD, *values) + bytes(framing._ASHIFT_SIZE - 56)
    return _entry(num, "ashift", params, version)


# ---- the frame darktable produces -----------------------------------------------------------

@pytest.mark.parametrize("degrees, fit, crop, rendered", [
    (-7, True, None, (1020, 680)), (-7, False, None, (1288, 940)), (-3, True, None, (1114, 742)),
    (-3, False, None, (1240, 861)), (2, True, None, (1140, 760)), (2, False, None, (1227, 841)),
    (5, True, None, (1064, 709)), (5, False, None, (1265, 901)), (10, True, None, (963, 642)),
    (10, False, None, (1320, 996)), (5, True, (0.1, 0.15, 0.8, 0.9), (744, 531)),
    (-7, False, (0.1, 0.15, 0.8, 0.9), (901, 705)),
])
def test_displayed_size_matches_what_darktable_rendered(degrees, fit, crop, rendered):
    _sidecar, geometry = straightened(degrees, fit, crop=crop)
    assert geometry.rotation is not None and not [w for w in geometry.warnings if "approximate" in w]
    assert geometry.display_size == pytest.approx(rendered, abs=1.5)


def test_swapped_orientation_reports_the_rotated_frame_swapped():
    _sidecar, geometry = straightened(5, True, orientation=5)
    assert geometry.display_size == pytest.approx((709, 1064), abs=1.5)
    assert straightened(-7, False, orientation=6)[1].display_size == pytest.approx((940, 1288), abs=1.5)


# ---- the mapping, derived independently of the implementation --------------------------------

@pytest.mark.parametrize("degrees", [-10, -4.5, 3, 7.25, 10])
@pytest.mark.parametrize("fit", [True, False])
def test_the_frame_centre_is_the_photo_centre_and_offsets_turn_with_the_rotation(degrees, fit):
    """A symmetric frame is centred on the photo; a point (a, b) pixels from the centre of the straightened
    picture comes from the photo point turned back by `degrees` (positive = counter-clockwise on screen)."""
    _sidecar, geometry = straightened(degrees, fit)
    width, height = geometry.display_size
    assert geometry.to_mask(0.5, 0.5) == pytest.approx((0.5, 0.5), abs=2e-3)
    turn = math.radians(degrees)
    for a, b in ((120.0, -45.0), (-300.0, 80.0), (0.0, 200.0)):
        x, y = geometry.to_mask(0.5 + a / width, 0.5 + b / height)
        assert x * 1200 == pytest.approx(600 + a * math.cos(turn) - b * math.sin(turn), abs=1.0)
        assert y * 800 == pytest.approx(400 + a * math.sin(turn) + b * math.cos(turn), abs=1.0)


def test_positive_straighten_lifts_the_right_hand_side():
    _sidecar, geometry = straightened(10, False)
    # the right-hand edge centre of the picture comes from a lower part of the photo: the content there rose
    _x, y = geometry.to_mask(0.9, 0.5)
    assert y > 0.5
    assert geometry.to_mask(0.1, 0.5)[1] < 0.5


@pytest.mark.parametrize("orientation", [None, 0, 3, 5, 6])
@pytest.mark.parametrize("degrees, fit, crop", [(5, True, None), (-7, False, (0.1, 0.15, 0.8, 0.9)),
                                                 (10, True, (0.0, 0.2, 0.7, 1.0))])
def test_positions_and_angles_round_trip(orientation, degrees, fit, crop):
    _sidecar, geometry = straightened(degrees, fit, orientation, crop)
    for x, y in ((0.3, 0.25), (0.5, 0.5), (0.9, 0.8), (0.05, 0.95)):
        assert geometry.to_display(*geometry.to_mask(x, y)) == pytest.approx((x, y), abs=1e-5)
    for angle in (-170, -30, 0, 45, 90, 135):
        stored = geometry.angle_to_mask(angle)
        assert masks._angle_to_display(stored, geometry) == pytest.approx(math.degrees(
            math.atan2(math.sin(math.radians(angle)), math.cos(math.radians(angle)))), abs=1e-6)
    assert geometry.length_to_display(geometry.length_to_mask(0.08)) == pytest.approx(0.08, rel=1e-9)


def test_lengths_are_fractions_of_the_straightened_picture_width():
    _sidecar, geometry = straightened(5, True)
    assert geometry.length_to_mask(0.08) * 800 == pytest.approx(0.08 * 1064, abs=0.2)     # mask units: short side 800


def test_angles_turn_with_the_picture():
    _sidecar, geometry = straightened(5, True)
    assert geometry.angle_to_mask(0) == pytest.approx(5.0)       # a horizontal edge of the display was tilted by 5
    assert geometry.angle_to_mask(30) == pytest.approx(35.0)
    assert straightened(-4, True)[1].angle_to_mask(90) == pytest.approx(86.0)
    quarter = straightened(5, True, orientation=5)[1]
    assert quarter.angle_to_mask(0) == pytest.approx(PLAIN_QUARTER_TURN.angle_to_mask(0) + 5.0)


PLAIN_QUARTER_TURN = masks.Geometry(1200, 800, 5)


def test_a_gradient_edge_stays_horizontal_on_the_straightened_picture():
    """rotation 90 fades the mask out towards the bottom: its anchor line must run along the picture's x axis."""
    _sidecar, geometry = straightened(7, True)
    kind, points, _count = masks.build_shape({"type": "gradient", "x": 0.5, "y": 0.5, "rotation": 90}, geometry)
    info = masks.describe_form(masks.Form(1, kind, "g", points, 1), geometry)
    assert info["rotation"] == pytest.approx(90.0, abs=0.01) and (info["x"], info["y"]) == pytest.approx((0.5, 0.5), abs=1e-4)
    _cx, _cy, rotation, *_ = struct.unpack("<6f", points[:24])
    assert rotation == pytest.approx(-7.0, abs=1e-4)             # unrotated it is 0: the stored angle carries the 7 degrees


# ---- what is modelled and what is not --------------------------------------------------------

def test_the_rotation_straighten_writes_is_modelled_without_a_warning():
    sidecar, geometry = straightened(4)
    assert geometry.rotation[0] == pytest.approx(4.0) and geometry.rotation[1:] == pytest.approx(
        framing.inscribed_box(1200, 800, 4))
    assert not [w for w in geometry.warnings if "rotate and perspective" in w or "approximate" in w]
    result = framing.set_straighten(sidecar, geometry, 6)
    assert not any("approximate" in w for w in result["warnings"])
    assert sidecar.geometry(1200, 800, None).rotation[0] == pytest.approx(6.0)
    framing.set_straighten(sidecar, geometry, 0)
    assert sidecar.geometry(1200, 800, None).rotation is None          # removed: back to the plain mapping


def test_an_ashift_that_does_nothing_is_no_rotation_and_no_warning():
    geometry = _v5([_ashift_entry(0, degrees=0.0)]).geometry(1200, 800, None)
    assert geometry.rotation is None and not [w for w in geometry.warnings if "approximate" in w]


@pytest.mark.parametrize("entry, why", [
    (_ashift_entry(0, shift_v=0.2), "lens shift or shear"),
    (_ashift_entry(0, shift_h=-0.1), "lens shift or shear"),
    (_ashift_entry(0, shear=0.05), "lens shift or shear"),
    (_ashift_entry(0, mode=1, aspect=1.2), "aspect adjustment"),
    (_ashift_entry(0, degrees=60.0), "rotation beyond"),
    (_ashift_entry(0, box=(0.6, 0.4, 0.0, 1.0)), "crop box"),
    (_ashift_entry(0, box=(0.0, 1.0, -0.1, 1.0)), "crop box"),
    (_ashift_entry(0, version=4), "unsupported version"),
])
def test_anything_but_a_plain_rotation_keeps_the_approximate_warning(entry, why):
    geometry = _v5([entry]).geometry(1200, 800, None)
    assert geometry.rotation is None
    assert any(why in w and "approximate" in w for w in geometry.warnings)
    assert geometry.display_size == pytest.approx((1200, 800))          # unchanged behaviour: no model at all


def test_a_specific_lens_model_with_a_neutral_aspect_is_still_a_plain_rotation():
    geometry = _v5([_ashift_entry(0, mode=1, aspect=1.0)]).geometry(1200, 800, None)
    assert geometry.rotation is not None and geometry.rotation[0] == pytest.approx(5.0)


def test_an_unusual_module_order_is_not_modelled():
    names = [name for name in masks.BUILTIN_ORDERS[5]]
    names.remove("flip")
    names.insert(names.index("ashift"), "flip")                          # flip before ashift: not what was proven
    custom = ",".join(f"{name},0" for name in names)
    geometry = _v5([_ashift_entry(0)], custom).geometry(1200, 800, None)
    assert geometry.rotation is None and any("custom module order" in w for w in geometry.warnings)
    no_order = masks.Sidecar.parse(_xmp([_ashift_entry(0)])).geometry(1200, 800, None)      # no order version at all
    assert no_order.rotation is None and any("built-in" in w for w in no_order.warnings)
    several = _v5([_ashift_entry(0), _ashift_entry(1).replace('multi_priority="0"', 'multi_priority="1"')])
    assert several.geometry(1200, 800, None).rotation is None


def test_other_unmodelled_modules_still_warn_next_to_a_modelled_rotation():
    sidecar = _v5([_ashift_entry(0), _entry(1, "liquify", bytes(8), 1)])
    geometry = sidecar.geometry(1200, 800, None)
    assert geometry.rotation is not None and any("liquify" in w for w in geometry.warnings)


def test_masks_on_modules_before_the_rotation_are_refused_and_listed_with_a_warning():
    exposure = struct.pack("<i4f2i", 0, 0.0, 1.0, 50.0, -4.0, 0, 1)
    shape = [{"type": "circle", "x": 0.5, "y": 0.5, "radius": 0.1}]
    sidecar = _v5([_ashift_entry(0, box=framing.inscribed_box(1200, 800, 5)), _entry(1, "hazeremoval", bytes(16), 1),
                   _entry(2, "exposure", exposure, 7)])
    geometry = sidecar.geometry(1200, 800, None)
    assert geometry.rotation is not None and sidecar.runs_before_rotation("hazeremoval")
    assert not sidecar.runs_before_rotation("exposure") and not sidecar.runs_before_rotation("nonsense")
    with pytest.raises(masks.MaskError) as info:
        masks.add_mask(sidecar, "hazeremoval", shape, geometry)
    assert info.value.code == "mask_before_rotation" and "straighten(0)" in info.value.hint
    masks.add_mask(sidecar, "exposure", shape, geometry)                    # after the rotation: fine
    # a mask that was drawn on such a module before the photo was rotated is listed, with a note
    early = _v5([_entry(0, "hazeremoval", bytes(16), 1)])
    masks.add_mask(early, "hazeremoval", shape, PLAIN)
    ashift = masks._entry_attributes(early.latest("hazeremoval"))
    ashift.update(operation="ashift", modversion="5", params=masks.encode_blob(
        struct.pack(framing._ASHIFT_HEAD, 5.0, 0, 0, 0, 28.0, 1.0, 100.0, 1.0, 0, 2, *framing.inscribed_box(1200, 800, 5))
        + bytes(framing._ASHIFT_SIZE - 56)))
    early.append_history(ashift, early.forms())
    listed = masks.list_masks(early, early.geometry(1200, 800, None))
    assert any("hazeremoval" in w and "approximate" in w for w in listed["warnings"])


# ---- reverse direction: a shape placed before the rotation is reported where it is drawn after it ----

def test_a_shape_placed_before_straighten_is_reported_where_it_is_drawn_afterwards():
    before = _v5([_entry(0, "flip", FLIP_AUTO, 2), _entry(1, "exposure", struct.pack("<i4f2i", 0, 0.0, 1.0, 50.0, -4.0, 0, 1), 7)])
    masks.add_mask(before, "exposure", [{"type": "circle", "x": 0.3, "y": 0.25, "radius": 0.08}], before.geometry(1200, 800, None))
    sidecar = masks.Sidecar.parse(before.to_text())
    framing.set_straighten(sidecar, sidecar.geometry(1200, 800, None), 5)
    geometry = sidecar.geometry(1200, 800, None)
    shape = masks.list_masks(sidecar, geometry)["modules"][0]["shapes"][0]
    # derived by hand: the photo point (360, 200) px, turned by 5 degrees about the photo centre, then shifted into
    # the fitted frame (1064 x 709 px, centred on the photo)
    turn = math.radians(5)
    dx, dy = 360 - 600, 200 - 400
    x = 532 + dx * math.cos(turn) + dy * math.sin(turn)
    y = 354.5 - dx * math.sin(turn) + dy * math.cos(turn)
    assert (shape["x"] * 1064, shape["y"] * 709) == pytest.approx((x, y), abs=1.5)
    assert shape["radius"] == pytest.approx(0.08 * 1200 / 1064, abs=0.003)       # the same disc, now of a narrower picture
    assert (shape["x"], shape["y"]) != pytest.approx((0.3, 0.25), abs=0.02)


# ---- the framing helpers ----------------------------------------------------------------------

def test_frame_size_uses_the_modelled_rotation_once():
    sidecar, geometry = straightened(5, False)
    width, height = framing.frame_size(sidecar, geometry)
    assert (width, height) == pytest.approx((1265, 901), abs=1.5)
    sidecar, geometry = straightened(5, True, crop=(0.1, 0.1, 0.9, 0.9))
    assert framing.frame_size(sidecar, geometry) == pytest.approx((1064, 709), abs=1.5)
    result = framing.set_crop(sidecar, geometry, 0.0, 0.0, 1.0, 1.0, aspect="1:1")
    assert result["size_px"][0] == result["size_px"][1] == pytest.approx(709, abs=1.5)


def test_straighten_still_reports_a_note_when_the_module_order_is_unusual():
    sidecar = masks.Sidecar.parse(_xmp([_entry(0, "flip", FLIP_AUTO, 2)]))      # no module order recorded
    result = framing.set_straighten(sidecar, sidecar.geometry(1200, 800, None), 5)
    assert any("module order is unusual" in w and "approximate" in w for w in result["warnings"])
