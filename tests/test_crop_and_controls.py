"""Offline tests for crop, straighten and the wider control set; the live bridge is always faked.

The binary layouts asserted here (`crop` v3: 4 floats + 2 ints; `ashift` v5: 892 bytes) and the
rotation direction were measured against real darktable 5.6.0 renders in a live session.
"""

from __future__ import annotations

import math
import struct

import pytest
from PIL import Image

from darktable_mcp import controls, framing, masks, server


# ---- a minimal sidecar ----------------------------------------------------------------------

def _entry(num: int, operation: str, params: bytes, modversion: int = 1, enabled: int = 1,
           blend: bytes | None = None) -> str:
    blend = masks._default_blend() if blend is None else blend
    return (f'<rdf:li darktable:num="{num}" darktable:operation="{operation}" darktable:enabled="{enabled}" '
            f'darktable:modversion="{modversion}" darktable:params="{masks.encode_blob(params)}" '
            f'darktable:multi_name="" darktable:multi_name_hand_edited="0" darktable:multi_priority="0" '
            f'darktable:blendop_version="14" darktable:blendop_params="{masks.encode_blob(blend)}"/>')


def _xmp(entries: list[str]) -> str:
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="XMP Core 4.4.0-Exiv2">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/"
    xmlns:darktable="http://darktable.sf.net/" xmp:Rating="3" darktable:xmp_version="5"
    darktable:history_end="{len(entries)}" darktable:history_current_hash="abc">
   <darktable:masks_history><rdf:Seq></rdf:Seq></darktable:masks_history>
   <darktable:history><rdf:Seq>{"".join(entries)}</rdf:Seq></darktable:history>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>'''


FLIP_AUTO = struct.pack("<i", -1)
PLAIN = masks.Geometry(1200, 800)


def _sidecar(*extra: str) -> masks.Sidecar:
    return masks.Sidecar.parse(_xmp([_entry(0, "flip", FLIP_AUTO, 2), *extra]))


def _reparse(sidecar: masks.Sidecar) -> masks.Sidecar:
    return masks.Sidecar.parse(sidecar.to_text())


def _crop_box(sidecar: masks.Sidecar) -> tuple[float, ...]:
    return struct.unpack("<4f2i", sidecar.latest("crop").params)


def _ashift(sidecar: masks.Sidecar) -> tuple:
    return struct.unpack_from("<8f2i4f", sidecar.latest("ashift").params)


# ---- crop -----------------------------------------------------------------------------------

def test_crop_writes_one_complete_history_entry():
    sidecar = _sidecar()
    result = framing.set_crop(sidecar, PLAIN, 0.1, 0.2, 0.9, 0.8)
    again = _reparse(sidecar)
    item = again.latest("crop")
    assert item.enabled and item.modversion == 3 and item.blendop_version == 14
    assert len(item.params) == 24
    left, top, right, bottom, ratio_n, ratio_d = struct.unpack("<4f2i", item.params)
    assert (left, top, right, bottom) == pytest.approx((0.1, 0.2, 0.9, 0.8))
    assert (ratio_n, ratio_d) == (-1, -1)
    assert again.history_end == 2 and result["history_item"] == 1
    assert result["size_px"] == [960, 480] and result["aspect"] == 2.0
    # a module without blending support: blend colorspace "none", the rest of the default
    blend = item.blendop
    assert len(blend) == 420 and blend[4:8] == bytes(4) and blend[8:] == masks._default_blend()[8:]
    # the same left/top/right/bottom convention that masks.Geometry reads back
    assert again.geometry(1200, 800, None).crop == pytest.approx((0.1, 0.2, 0.9, 0.8))


def test_crop_replaces_instead_of_nesting_and_full_frame_removes_it():
    sidecar = _sidecar()
    framing.set_crop(sidecar, PLAIN, 0.1, 0.1, 0.5, 0.5)
    framing.set_crop(sidecar, PLAIN, 0.0, 0.0, 0.5, 1.0)
    assert _crop_box(sidecar)[:4] == pytest.approx((0.0, 0.0, 0.5, 1.0))
    removed = framing.set_crop(sidecar, PLAIN, 0, 0, 1, 1)
    assert removed["removed"] is True and "size_px" not in removed
    item = sidecar.latest("crop")
    assert not item.enabled and struct.unpack("<4f", item.params[:16]) == (0.0, 0.0, 1.0, 1.0)
    assert sidecar.geometry(1200, 800, None).crop == (0.0, 0.0, 1.0, 1.0)


def test_crop_keeps_existing_attributes_and_masks():
    exposure = _entry(1, "exposure", struct.pack("<i4fi", 0, 0.0, 0.5, 50.0, -4.0, 0), 6)
    sidecar = _sidecar(exposure)
    masks.add_mask(sidecar, "exposure", [{"type": "circle", "x": 0.5, "y": 0.5, "radius": 0.1}], PLAIN)
    before = len(sidecar.forms())
    framing.set_crop(sidecar, PLAIN, 0.2, 0.2, 0.8, 0.8)
    assert before and len(sidecar.forms()) == before        # the mask snapshot travels with the new entry
    framing.set_crop(sidecar, PLAIN, 0.3, 0.3, 0.7, 0.7)
    assert [i.operation for i in sidecar.active_history()].count("crop") == 2
    assert masks.list_masks(sidecar, sidecar.geometry(1200, 800, None))["modules"][0]["module"] == "exposure"


@pytest.mark.parametrize("box", [(0.5, 0.0, 0.5, 1.0), (0.6, 0.0, 0.5, 1.0), (0.0, 0.7, 1.0, 0.3),
                                 (-0.1, 0, 1, 1), (0, 0, 1.01, 1), (0, 0, 0.01, 1), (0, 0, 1, 0.015)])
def test_bad_crop_boxes_are_refused(box):
    with pytest.raises(masks.MaskError) as info:
        framing.set_crop(_sidecar(), PLAIN, *box)
    assert info.value.code == "bad_crop"


@pytest.mark.parametrize("value", [math.nan, math.inf, True, "0.5", None])
def test_non_numbers_are_refused(value):
    with pytest.raises(masks.MaskError) as info:
        framing.set_crop(_sidecar(), PLAIN, value, 0, 1, 1)
    assert info.value.code == "bad_value"


@pytest.mark.parametrize("aspect,expected", [("1:1", 1.0), ("16:9", 16 / 9), ("2:3", 2 / 3),
                                             ("4/5", 0.8), ("16x9", 16 / 9), (" 5 : 4 ", 1.25)])
def test_aspect_crops_are_centred_and_exact(aspect, expected):
    sidecar = _sidecar()
    result = framing.set_crop(sidecar, PLAIN, 0, 0, 1, 1, aspect)
    left, top, right, bottom = _crop_box(sidecar)[:4]
    assert (right - left) * 1200 / ((bottom - top) * 800) == pytest.approx(expected, rel=1e-4)
    assert (left + right) / 2 == pytest.approx(0.5, abs=1e-6) and (top + bottom) / 2 == pytest.approx(0.5, abs=1e-6)
    assert result["aspect"] == pytest.approx(expected, abs=1e-3)
    assert left == 0.0 or top == 0.0          # the largest box that fits: it touches the frame


def test_aspect_inside_a_given_box_and_original():
    sidecar = _sidecar()
    framing.set_crop(sidecar, PLAIN, 0.1, 0.1, 0.6, 0.9, "3:2")
    left, top, right, bottom = _crop_box(sidecar)[:4]
    assert (left, right) == pytest.approx((0.1, 0.6)) and (top, bottom) == pytest.approx((0.25, 0.75))
    framing.set_crop(sidecar, PLAIN, 0.1, 0.1, 0.6, 0.9, "original")
    left, top, right, bottom = _crop_box(sidecar)[:4]
    assert (right - left) * 1200 / ((bottom - top) * 800) == pytest.approx(1.5, rel=1e-4)


def test_aspect_follows_the_displayed_orientation():
    portrait = masks.Geometry(1200, 800, orientation=5)          # shown 800 wide by 1200 high
    sidecar = _sidecar()
    framing.set_crop(sidecar, portrait, 0, 0, 1, 1, "1:1")
    left, top, right, bottom = _crop_box(sidecar)[:4]
    assert (left, right) == pytest.approx((0.0, 1.0)) and (bottom - top) == pytest.approx(800 / 1200, rel=1e-4)


def test_aspect_that_is_the_whole_frame_removes_the_crop():
    sidecar = _sidecar()
    assert framing.set_crop(sidecar, PLAIN, 0, 0, 1, 1, "3:2")["removed"] is True


@pytest.mark.parametrize("text", ["wide", "3", "0:5", "1:20", "", "3:", 1.5, None])
def test_bad_aspects_are_refused(text):
    with pytest.raises(masks.MaskError) as info:
        framing.parse_aspect(text)
    assert info.value.code == "bad_aspect"


# ---- straighten -----------------------------------------------------------------------------

def _corners_inside(width, height, degrees, box):
    """Rotate the photo by `degrees` and check the crop box stays inside it (no empty corners)."""
    cl, cr, ct, cb = box
    angle = math.radians(abs(degrees))
    out_w = width * math.cos(angle) + height * math.sin(angle)
    out_h = width * math.sin(angle) + height * math.cos(angle)
    half_w, half_h = (cr - cl) * out_w / 2, (cb - ct) * out_h / 2
    for sx in (-1, 1):
        for sy in (-1, 1):
            x, y = sx * half_w, sy * half_h
            back_x = x * math.cos(angle) + y * math.sin(angle)
            back_y = -x * math.sin(angle) + y * math.cos(angle)
            if abs(back_x) > width / 2 + 1e-6 or abs(back_y) > height / 2 + 1e-6:
                return False
    return True


@pytest.mark.parametrize("degrees", [0.5, 3, -3, 5, -7.5, 10, -10])
@pytest.mark.parametrize("size", [(1200, 800), (800, 1200), (3474, 2314), (1000, 1000)])
def test_inscribed_box_is_inside_the_photo_keeps_aspect_and_is_largest(degrees, size):
    width, height = size
    box = framing.inscribed_box(width, height, degrees)
    assert _corners_inside(width, height, degrees, box)
    angle = math.radians(abs(degrees))
    out_w = width * math.cos(angle) + height * math.sin(angle)
    out_h = width * math.sin(angle) + height * math.cos(angle)
    cl, cr, ct, cb = box
    assert (cr - cl) * out_w / ((cb - ct) * out_h) == pytest.approx(width / height, rel=1e-9)
    # largest: growing the box by 0.5% pokes out of the photo
    grown = (cl - 0.0025, cr + 0.0025, ct - 0.0025, cb + 0.0025)
    assert not _corners_inside(width, height, degrees, grown)


def test_straighten_writes_a_darktable_shaped_ashift_entry():
    sidecar = _sidecar()
    result = framing.set_straighten(sidecar, PLAIN, 5)
    item = _reparse(sidecar).latest("ashift")
    assert item.enabled and item.modversion == 5 and len(item.params) == 892
    values = _ashift(sidecar)
    assert values[0] == pytest.approx(5.0) and values[1:4] == (0.0, 0.0, 0.0)
    assert values[4:8] == (28.0, 1.0, 100.0, 1.0)            # darktable's defaults for the rest
    assert values[8:10] == (0, 2)                            # generic lens model, "original format" crop
    assert values[10:14] == pytest.approx(framing.inscribed_box(1200, 800, 5))
    assert set(item.params[56:]) == {0}                      # no saved guide lines
    assert item.blendop[4:8] == bytes(4)
    assert result["degrees"] == 5.0 and result["cropped_to_fit"] and any("approximate" in w for w in result["warnings"])


def test_straighten_without_cropping_and_removal():
    sidecar = _sidecar()
    framing.set_straighten(sidecar, PLAIN, -4, crop_to_fit=False)
    values = _ashift(sidecar)
    assert values[0] == pytest.approx(-4.0) and values[9] == 0 and values[10:14] == (0.0, 1.0, 0.0, 1.0)
    result = framing.set_straighten(sidecar, PLAIN, 0)
    assert result["removed"] is True and not sidecar.latest("ashift").enabled
    assert _ashift(sidecar)[0] == 0.0 and _ashift(sidecar)[10:14] == (0.0, 1.0, 0.0, 1.0)


def test_straighten_updates_an_existing_rotation_in_place():
    sidecar = _sidecar()
    framing.set_straighten(sidecar, PLAIN, 5)
    framing.set_straighten(sidecar, PLAIN, 2)
    assert _ashift(sidecar)[0] == pytest.approx(2.0)
    assert [i.operation for i in sidecar.active_history()].count("ashift") == 2


@pytest.mark.parametrize("degrees,code", [(10.5, "bad_degrees"), (-11, "bad_degrees"), (math.nan, "bad_value"),
                                          (math.inf, "bad_value"), ("5", "bad_value"), (True, "bad_value")])
def test_straighten_refuses_unverified_angles(degrees, code):
    with pytest.raises(masks.MaskError) as info:
        framing.set_straighten(_sidecar(), PLAIN, degrees)
    assert info.value.code == code


def test_straighten_refuses_mirrored_photos_and_existing_perspective():
    with pytest.raises(masks.MaskError) as info:
        framing.set_straighten(_sidecar(), masks.Geometry(1200, 800, orientation=2), 3)
    assert info.value.code == "mirrored_photo"
    shifted = list(framing._ASHIFT_DEFAULTS)
    shifted[1] = 0.2                                          # vertical lens shift
    perspective = _entry(1, "ashift", struct.pack("<8f2i4f", *shifted) + bytes(836), 5)
    with pytest.raises(masks.MaskError) as info:
        framing.set_straighten(_sidecar(perspective), PLAIN, 3)
    assert info.value.code == "perspective_active"


def test_straighten_refuses_unknown_module_versions():
    old = _entry(1, "ashift", bytes(500), 4)
    with pytest.raises(masks.MaskError) as info:
        framing.set_straighten(_sidecar(old), PLAIN, 3)
    assert info.value.code == "unsupported_version"


def test_crop_aspect_after_straighten_uses_the_rotated_frame():
    sidecar = _sidecar()
    framing.set_straighten(sidecar, PLAIN, 5)
    width, height = framing.frame_size(sidecar, PLAIN)
    assert width / height == pytest.approx(1.5, rel=1e-4)      # aspect preserved by the fit crop
    scale = min(1200 / (1200 * math.cos(math.radians(5)) + 800 * math.sin(math.radians(5))),
                800 / (1200 * math.sin(math.radians(5)) + 800 * math.cos(math.radians(5))))
    assert width == pytest.approx(1200 * scale, rel=1e-4)
    framing.set_straighten(sidecar, PLAIN, 5, crop_to_fit=False)
    width, height = framing.frame_size(sidecar, PLAIN)
    assert width == pytest.approx(1200 * math.cos(math.radians(5)) + 800 * math.sin(math.radians(5)))


def test_crop_aspect_is_refused_when_the_frame_size_is_unknown():
    shifted = list(framing._ASHIFT_DEFAULTS)
    shifted[2] = 0.1
    sidecar = _sidecar(_entry(1, "ashift", struct.pack("<8f2i4f", *shifted) + bytes(836), 5))
    with pytest.raises(masks.MaskError) as info:
        framing.set_crop(sidecar, PLAIN, 0, 0, 1, 1, "1:1")
    assert info.value.code == "aspect_unavailable"
    assert framing.set_crop(sidecar, PLAIN, 0.1, 0.1, 0.9, 0.9)["crop"]["left"] == 0.1   # plain fractions still work


# ---- the tools, against a fake darktable ----------------------------------------------------

class FakeDarktable:
    def __init__(self, tmp_path, text):
        Image.new("RGB", (12, 8)).save(tmp_path / "IMG_1.jpg")
        self.sidecar = tmp_path / "IMG_1.jpg.xmp"
        self.sidecar.write_text(text, encoding="utf-8")
        self.info = {"sidecar": str(self.sidecar), "path": str(tmp_path), "filename": "IMG_1.jpg", "id": 1,
                     "width": 1200, "height": 800, "final_width": 1200, "final_height": 800}
        self.calls, self.applied = [], None

    def call(self, name, *args, **kwargs):
        self.calls.append(name)
        if name == "sidecar_info":
            return self.info
        if name == "apply_sidecar":
            self.applied = open(args[0], encoding="utf-8").read()
            return {"applied": "IMG_1.jpg"}
        raise AssertionError(name)


def test_crop_tool_applies_through_the_sidecar(monkeypatch, tmp_path):
    fake = FakeDarktable(tmp_path, _sidecar().to_text())
    monkeypatch.setattr(server, "bridge", fake)
    out = server.crop(0.25, 0.25, 0.75, 0.75)
    assert out["ok"] and out["result"]["size_px"] == [600, 400] and out["result"]["image"] == "IMG_1.jpg"
    assert fake.calls == ["sidecar_info", "apply_sidecar"]
    assert masks.Sidecar.parse(fake.applied).geometry(1200, 800, None).crop == pytest.approx((0.25, 0.25, 0.75, 0.75))
    fake.sidecar.write_text(fake.applied, encoding="utf-8")
    out = server.crop(0.0, 0.0, 1.0, 1.0, aspect="1:1")
    assert out["ok"] and out["result"]["size_px"] == [800, 800]


def test_crop_tool_errors_are_structured_and_never_write(monkeypatch, tmp_path):
    fake = FakeDarktable(tmp_path, _sidecar().to_text())
    monkeypatch.setattr(server, "bridge", fake)
    assert server.crop(0.6, 0, 0.4, 1)["error"] == "bad_crop"
    assert server.crop(0, 0, 1, 1, aspect="tall")["error"] == "bad_aspect"
    assert server.crop(0, 0, 1, 1, aspect=3)["error"] == "bad_aspect"
    assert server.crop(0, 0, math.nan, 1)["error"] == "bad_value"
    assert server.straighten(45)["error"] == "bad_degrees"
    assert server.straighten(2, crop_to_fit="yes")["error"] == "bad_flag"
    assert "apply_sidecar" not in fake.calls and fake.applied is None


def test_straighten_tool_applies_through_the_sidecar(monkeypatch, tmp_path):
    fake = FakeDarktable(tmp_path, _sidecar().to_text())
    monkeypatch.setattr(server, "bridge", fake)
    out = server.straighten(-3.5)
    assert out["ok"] and out["result"]["degrees"] == -3.5 and out["result"]["cropped_to_fit"] is True
    assert masks.Sidecar.parse(fake.applied).latest("ashift").enabled


def test_crop_and_straighten_need_a_sidecar(monkeypatch, tmp_path):
    fake = FakeDarktable(tmp_path, _sidecar().to_text())
    fake.sidecar.unlink()
    monkeypatch.setattr(server, "bridge", fake)
    assert server.crop(0, 0, 0.5, 0.5)["error"] == "no_sidecar"
    assert server.straighten(2)["error"] == "no_sidecar"


# ---- wider control set ----------------------------------------------------------------------

def test_every_control_path_is_an_action_path():
    for name, path in controls.CONTROLS.items():
        parts = path.split("/")
        assert parts[0] == "iop" and len(parts) >= 3 and all(parts), (name, path)
        assert name == name.lower() and " " not in name


def test_new_controls_exist_with_the_verified_paths():
    expected = {
        "local_contrast": "iop/bilat/detail", "sharpen": "iop/sharpen/amount",
        "dehaze": "iop/hazeremoval/strength", "vignette": "iop/vignette/brightness",
        "grain": "iop/grain/strength", "denoise_strength": "iop/denoiseprofile/strength",
        "agx_contrast": "iop/agx/curve/contrast", "agx_slope": "iop/agx/look/slope",
        "sigmoid_skew": "iop/sigmoid/skew", "chroma": "iop/colorbalancergb/global chroma",
        "brilliance_shadows": "iop/colorbalancergb/brilliance/shadows",
    }
    for name, path in expected.items():
        assert controls.CONTROLS[name] == path


def test_modules_registry_matches_lua_and_names_real_operations():
    import re
    from pathlib import Path
    src = (Path(controls.__file__).parent / "lua" / "dtmcp.lua").read_text(encoding="utf-8")
    block = src.split("local MODULES = {", 1)[1].split("}", 1)[0]
    lua_modules = dict(re.findall(r"(\w+)\s*=\s*\"(\w+)\"", block))
    assert lua_modules == controls.MODULES
    for friendly in ("local_contrast", "sharpen", "dehaze", "vignette", "grain", "agx"):
        assert friendly in controls.MODULES


def test_every_control_is_in_the_guide():
    for name in controls.CONTROLS:
        assert name in controls.INTENT_GUIDE, f"the guide does not mention control '{name}'"
    for tool in ("crop", "straighten"):
        assert f"`{tool}(" in controls.INTENT_GUIDE


def test_set_control_reports_the_applied_value_not_the_slider_position(monkeypatch):
    # darktable's readback is a position plus flag bits (+2 for sliders that span zero, +4 percent)
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: {"ok": True, "path": "p", "readback": 2.8, "applied": 0.3})
    out = server.set_control("chroma", 0.3)["result"]
    assert out["value"] == 0.3 and out["units"] == "real" and out["clamped"] is False
    assert out["normalized"] == pytest.approx(0.8) and "readback" not in out and "applied" not in out


def test_set_control_flags_a_value_darktable_clamped(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: {"ok": True, "path": "p", "readback": 1.0, "applied": 30.018})
    out = server.set_control("grain_size", 400)["result"]
    assert out["value"] == 30.018 and out["clamped"] is True


def test_set_control_exposure_keeps_ev_units(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: {"ok": True, "readback": 0.5714, "applied": 1.0})
    out = server.set_control("exposure", 1.0)["result"]
    assert out["value"] == 1.0 and out["units"] == "EV"


def test_new_modules_can_be_toggled_and_masked(monkeypatch):
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: calls.append(a) or {"ok": True})
    assert server.set_module("dehaze", True)["ok"]
    assert calls == [("set_module", "dehaze", True)]
    assert server._operation("local_contrast") == ("bilat", None)
    assert server._operation("agx") == ("agx", None)


def test_new_looks_use_verified_controls():
    for look in ("crisp", "grainy", "vignetted", "film"):
        assert look in controls.LOOKS, look


def test_raw_only_controls_are_guarded_in_the_lua_helper():
    """Acting on the highlights module's widgets with a non-raw photo open crashed darktable live,
    so the helper must refuse before touching it (in both set_control and adjust)."""
    import re
    from pathlib import Path
    src = (Path(controls.__file__).parent / "lua" / "dtmcp.lua").read_text(encoding="utf-8")
    raw_only = set(re.findall(r"(\w+)\s*=\s*true", src.split("local RAW_ONLY = {", 1)[1].split("}", 1)[0]))
    assert "highlights" in raw_only
    assert controls.CONTROLS["highlight_clip"].split("/")[1] in raw_only
    assert src.count("needs_raw(path)") >= 2


def test_recipes_accept_the_new_controls_and_modules():
    assert server._validate_recipe_step({"control": "local_contrast", "value": 0.8}) == ("control", "local_contrast", "0.8")
    assert server._validate_recipe_step({"control": "agx_contrast", "value": 4}) == ("control", "agx_contrast", "4.0")
    assert server._validate_recipe_step({"module": "dehaze", "enabled": True}) == ("module", "dehaze", "true")
    assert server._validate_recipe_step({"control": "crop", "value": 1})["error"] == "unknown_control"
