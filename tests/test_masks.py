"""Offline tests for drawn masks and retouch spots written into an XMP sidecar.

The binary layouts and coordinate conventions asserted here were measured against real
darktable 5.6.0 renders (darktable-cli and a live session); see the README section on masks.
"""

from __future__ import annotations

import struct

import pytest
from PIL import Image

from darktable_mcp import masks, server


def _entry(num: int, operation: str, params: bytes, modversion: int = 1, enabled: int = 1,
           blend: bytes | None = None, blendop_version: int = 14) -> str:
    blend = masks._default_blend() if blend is None else blend
    return (f'<rdf:li darktable:num="{num}" darktable:operation="{operation}" darktable:enabled="{enabled}" '
            f'darktable:modversion="{modversion}" darktable:params="{masks.encode_blob(params)}" '
            f'darktable:multi_name="" darktable:multi_name_hand_edited="0" darktable:multi_priority="0" '
            f'darktable:blendop_version="{blendop_version}" '
            f'darktable:blendop_params="{masks.encode_blob(blend)}"/>')


def _xmp(entries: list[str], history_end: int | None = None, masks_rows: str = "", version: str = "5") -> str:
    end = len(entries) if history_end is None else history_end
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="XMP Core 4.4.0-Exiv2">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/"
    xmlns:darktable="http://darktable.sf.net/" xmp:Rating="3" darktable:xmp_version="{version}"
    darktable:history_end="{end}" darktable:history_current_hash="abc">
   <darktable:masks_history><rdf:Seq>{masks_rows}</rdf:Seq></darktable:masks_history>
   <darktable:history><rdf:Seq>{"".join(entries)}</rdf:Seq></darktable:history>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>'''


EXPOSURE = struct.pack("<i4fi", 0, 0.0, 0.5, 50.0, -4.0, 0)
FLIP_AUTO = struct.pack("<i", -1)
PLAIN = masks.Geometry(1200, 800)


def _sidecar(*extra: str, **kwargs) -> masks.Sidecar:
    entries = [_entry(0, "flip", FLIP_AUTO, 2), _entry(1, "exposure", EXPOSURE, 6), *extra]
    return masks.Sidecar.parse(_xmp(entries, **kwargs))


def _reparse(sidecar: masks.Sidecar) -> masks.Sidecar:
    return masks.Sidecar.parse(sidecar.to_text())


# ---- blobs ----------------------------------------------------------------------------------

def test_blob_round_trip_short_hex_and_long_compressed():
    short = bytes(range(16))
    assert masks.encode_blob(short) == short.hex()
    long = bytes(420)
    encoded = masks.encode_blob(long)
    assert encoded.startswith("gz") and encoded[2:4].isdigit()
    assert masks.decode_blob(encoded) == long
    assert masks.decode_blob(short.hex()) == short


def test_blob_decodes_a_value_written_by_darktable():
    # colorin's blend settings as darktable 5.6.0 wrote them: 420 bytes, blending off.
    blob = masks.decode_blob("gz11eJxjYIAACQYYOOHEgAZY0QWAgBGLGANDgz0Ej1Q+dcF/IADRAGpyHQU=")
    assert len(blob) == 420
    assert struct.unpack_from("<I", blob, 0)[0] == 0 and struct.unpack_from("<i", blob, 24)[0] == 0
    # everything after blend_cst (which depends on the module) matches our default blob
    assert blob[8:] == masks._default_blend()[8:]


def test_bad_blob_is_a_mask_error():
    with pytest.raises(masks.MaskError) as info:
        masks.decode_blob("gz01not-base64!")
    assert info.value.code == "bad_sidecar"


# ---- geometry -------------------------------------------------------------------------------

@pytest.mark.parametrize("orientation", range(8))
@pytest.mark.parametrize("crop", [(0.0, 0.0, 1.0, 1.0), (0.1, 0.2, 0.7, 0.9)])
def test_geometry_round_trips(orientation, crop):
    geometry = masks.Geometry(3516, 2328, orientation, crop, (42, 14, 0, 0))
    for point in [(0.0, 0.0), (0.3, 0.25), (1.0, 0.6)]:
        back = geometry.to_display(*geometry.to_mask(*point))
        assert back == pytest.approx(point, abs=1e-9)
    assert geometry.length_to_display(geometry.length_to_mask(0.1)) == pytest.approx(0.1)


def test_geometry_known_values():
    assert PLAIN.to_mask(0.25, 0.375) == pytest.approx((0.25, 0.375))
    # radius is a fraction of the displayed width, stored relative to the short input side
    assert PLAIN.length_to_mask(0.05) == pytest.approx(60 / 800)
    # rotate -90 (EXIF 6, darktable orientation 5): display is 800 wide; top-left of the display
    # is the bottom-left of the stored image
    turned = masks.Geometry(1200, 800, 5)
    assert turned.display_size == (800.0, 1200.0)
    assert turned.to_mask(0.0, 0.0) == pytest.approx((0.0, 1.0))
    assert turned.to_mask(1.0, 0.0) == pytest.approx((0.0, 0.0))
    assert turned.length_to_mask(0.1) == pytest.approx(80 / 800)
    # raw sensor border: display x=0.3 is 42 px + 30% of the visible 3474 px
    raw = masks.Geometry(3516, 2328, 0, border=(42, 14, 0, 0))
    assert raw.to_mask(0.3, 0.25) == pytest.approx(((42 + 0.3 * 3474) / 3516, (14 + 0.25 * 2314) / 2328))
    cropped = masks.Geometry(1200, 800, 0, crop=(0.1, 0.2, 0.7, 0.9))
    assert cropped.to_mask(0.5, 0.5) == pytest.approx((0.4, 0.55))
    assert cropped.length_to_mask(0.1) == pytest.approx(0.1 * 720 / 800)


def test_angles_follow_rotation_and_mirroring():
    assert PLAIN.angle_to_mask(30) == pytest.approx(30)
    assert masks.Geometry(1200, 800, 2).angle_to_mask(30) == pytest.approx(150)   # mirrored
    assert masks.Geometry(1200, 800, 3).angle_to_mask(30) == pytest.approx(-150)  # 180 degrees
    assert masks.Geometry(1200, 800, 2).mirrored and not masks.Geometry(1200, 800, 5).mirrored
    assert masks.Geometry(1200, 800, 4).mirrored and not PLAIN.mirrored


def test_sidecar_geometry_reads_flip_crop_and_raw_border():
    sidecar = _sidecar(_entry(2, "crop", struct.pack("<4f2i", 0.1, 0.2, 0.7, 0.9, -1, -1), 3),
                       _entry(3, "rawprepare", struct.pack("<4i", 42, 14, 0, 0) + bytes(16), 2))
    geometry = sidecar.geometry(3516, 2328, exif_orientation=6)
    assert geometry.orientation == 5 and geometry.border == (42, 14, 0, 0)
    assert geometry.crop == pytest.approx((0.1, 0.2, 0.7, 0.9))
    assert geometry.warnings == ()
    explicit = masks.Sidecar.parse(_xmp([_entry(0, "flip", struct.pack("<i", 3), 2)]))
    assert explicit.geometry(1200, 800, exif_orientation=6).orientation == 3
    disabled = masks.Sidecar.parse(_xmp([_entry(0, "flip", struct.pack("<i", 3), 2, enabled=0)]))
    assert disabled.geometry(1200, 800, exif_orientation=6).orientation == 0


def test_unknown_orientation_is_refused_only_when_the_photo_is_shown_rotated():
    sidecar = _sidecar()
    with pytest.raises(masks.MaskError) as info:
        sidecar.geometry(1200, 800, None, swapped=True)
    assert info.value.code == "orientation_unknown"
    assert sidecar.geometry(1200, 800, None, swapped=False).orientation == 0
    assert "assumed unrotated" in sidecar.geometry(1200, 800, None).warnings[0]


def test_unmodelled_geometry_modules_warn():
    sidecar = _sidecar(_entry(2, "ashift", bytes(8), 5), _entry(3, "lens", bytes(8), 10, enabled=0))
    warnings = sidecar.geometry(1200, 800, 1).warnings
    assert len(warnings) == 1 and "perspective" in warnings[0]


def test_exif_orientation_readers(tmp_path):
    jpeg = tmp_path / "a.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6
    Image.new("RGB", (8, 8)).save(jpeg, exif=exif)
    assert masks.read_exif_orientation(jpeg) == 6
    plain = tmp_path / "b.jpg"
    Image.new("RGB", (8, 8)).save(plain)
    assert masks.read_exif_orientation(plain) is None
    tiff = b"MM\x00\x2a\x00\x00\x00\x08" + struct.pack(">H", 1) + struct.pack(">HHIHH", 0x0112, 3, 1, 8, 0)
    (tmp_path / "c.nef").write_bytes(tiff + bytes(4))
    assert masks.read_exif_orientation(tmp_path / "c.nef") == 8
    little = b"II\x2a\x00\x08\x00\x00\x00" + struct.pack("<H", 1) + struct.pack("<HHIHH", 0x0112, 3, 1, 3, 0)
    (tmp_path / "d.cr3").write_bytes(b"\x00\x00\x00\x18ftypcrx " + bytes(40) + b"\x00\x00\x00\x40CMT1" + little + bytes(4))
    assert masks.read_exif_orientation(tmp_path / "d.cr3") == 3
    (tmp_path / "e.raf").write_bytes(b"FUJIFILMCCD-RAW " + bytes(64))
    assert masks.read_exif_orientation(tmp_path / "e.raf") is None
    assert masks.read_exif_orientation(tmp_path / "missing.jpg") is None


# ---- shapes ---------------------------------------------------------------------------------

def test_build_shapes_pack_darktable_structs():
    kind, points, count = masks.build_shape({"type": "circle", "x": 0.25, "y": 0.375, "radius": 0.05,
                                             "feather": 0.0}, PLAIN)
    assert (kind, count) == (masks.TYPE_CIRCLE, 1)
    assert struct.unpack("<4f", points) == pytest.approx((0.25, 0.375, 0.075, 0.0))

    kind, points, count = masks.build_shape({"type": "ellipse", "x": 0.5, "y": 0.5, "radius_x": 0.2,
                                             "radius_y": 0.04, "rotation": 30}, PLAIN)
    assert kind == masks.TYPE_ELLIPSE and len(points) == 28
    assert struct.unpack("<6fi", points) == pytest.approx((0.5, 0.5, 0.3, 0.06, 30.0, 0.03, 0))

    kind, points, count = masks.build_shape({"type": "polygon", "points": [[0.1, 0.1], [0.4, 0.1], [0.4, 0.6]],
                                             "feather": 0}, PLAIN)
    assert (kind, count, len(points)) == (masks.TYPE_PATH, 3, 3 * 36)
    assert struct.unpack_from("<8fi", points, 36) == pytest.approx((0.4, 0.1, 0.4, 0.1, 0.4, 0.1, 0, 0, 2))


def test_gradient_direction_convention():
    # Measured on real renders: darktable rotation 0 keeps the top, 90 keeps the left.
    def rotation(spec, geometry=PLAIN):
        kind, points, _ = masks.build_shape({"type": "gradient", "x": 0.5, "y": 0.4, **spec}, geometry)
        assert kind == masks.TYPE_GRADIENT and len(points) == 28
        return struct.unpack("<6fi", points)[2]

    assert rotation({}) == pytest.approx(0.0)                 # default 90: fades downwards (sky)
    assert rotation({"rotation": 0}) == pytest.approx(90.0)   # fades to the right
    assert abs(rotation({"rotation": 270})) == pytest.approx(180.0)
    # the same on-screen request on a 180-degree-rotated photo is the opposite stored angle
    assert abs(rotation({}, masks.Geometry(1200, 800, 3))) == pytest.approx(180.0)


@pytest.mark.parametrize("spec,fragment", [
    ("circle", "must be an object"),
    ({"type": "star"}, "shape type"),
    ({"type": "circle", "x": 0.5, "y": 0.5}, "'radius'"),
    ({"type": "circle", "x": 1.5, "y": 0.5, "radius": 0.1}, "'x'"),
    ({"type": "circle", "x": True, "y": 0.5, "radius": 0.1}, "'x'"),
    ({"type": "circle", "x": float("nan"), "y": 0.5, "radius": 0.1}, "'x'"),
    ({"type": "circle", "x": 0.5, "y": 0.5, "radius": 0.1, "radious": 1}, "unknown keys"),
    ({"type": "polygon", "points": [[0, 0], [1, 1]]}, "3 to 200"),
    ({"type": "polygon", "points": [[0, 0], [1, 1], [0.5]]}, "[x, y] pair"),
])
def test_bad_shapes_are_refused(spec, fragment):
    with pytest.raises(masks.MaskError) as info:
        masks.build_shape(spec, PLAIN)
    assert info.value.code == "bad_shape" and fragment in str(info.value)


# ---- add_mask -------------------------------------------------------------------------------

def test_add_mask_appends_history_and_points_the_module_at_a_group():
    sidecar = _sidecar()
    result = masks.add_mask(sidecar, "exposure", [{"x": 0.25, "y": 0.375, "radius": 0.05}], PLAIN)
    assert result["history_item"] == 2 and result["shapes_in_mask"] == 1
    sidecar = _reparse(sidecar)
    assert sidecar.history_end == 3
    assert "history_current_hash" not in sidecar.to_text()
    assert 'xmp:Rating="3"' in sidecar.to_text()  # unrelated data and prefixes survive
    item = sidecar.latest("exposure")
    assert item.num == 2 and item.params == EXPOSURE
    blend = item.blendop
    forms = {form.id: form for form in sidecar.forms()}
    group = forms[struct.unpack_from("<i", blend, 24)[0]]
    assert struct.unpack_from("<I", blend, 0)[0] == 3            # enabled + drawn mask
    assert group.type == masks.TYPE_GROUP and group.name == "grp exposure"
    (shape_id, parent, state, opacity), = group.members()
    assert parent == group.id and state == 3 and opacity == 1.0
    assert forms[shape_id].type == masks.TYPE_CIRCLE and len(forms) == 2
    assert all(form.version == 6 for form in forms.values())


def test_second_add_extends_the_group_and_replace_starts_over():
    sidecar = _sidecar()
    masks.add_mask(sidecar, "exposure", [{"x": 0.2, "y": 0.2, "radius": 0.05}], PLAIN)
    masks.add_mask(sidecar, "exposure", [{"x": 0.6, "y": 0.6, "radius": 0.05, "combine": "difference",
                                          "opacity": 0.5}], PLAIN)
    sidecar = _reparse(sidecar)
    listing = masks.list_masks(sidecar, PLAIN)
    assert [shape["x"] for shape in listing["modules"][0]["shapes"]] == [0.2, 0.6]
    group = next(form for form in sidecar.forms() if form.is_group)
    assert [member[2] for member in group.members()] == [3, 3 | 32]
    assert group.members()[1][3] == 0.5
    # every history entry that carries forms carries the complete list
    assert len(sidecar.forms()) == 3

    masks.add_mask(sidecar, "exposure", [{"x": 0.5, "y": 0.5, "radius": 0.1}], PLAIN, replace_existing=True)
    sidecar = _reparse(sidecar)
    assert len(sidecar.forms()) == 2
    assert [shape["x"] for shape in masks.list_masks(sidecar, PLAIN)["modules"][0]["shapes"]] == [0.5]


def test_invert_sets_and_clears_the_drawn_mask_polarity_bit():
    sidecar = _sidecar()
    masks.add_mask(sidecar, "exposure", [{"x": 0.5, "y": 0.5, "radius": 0.1}], PLAIN, invert=True)
    assert struct.unpack_from("<I", sidecar.latest("exposure").blendop, 20)[0] & 0x04
    assert masks.list_masks(sidecar, PLAIN)["modules"][0]["inverted"] is True
    masks.add_mask(sidecar, "exposure", [{"x": 0.2, "y": 0.5, "radius": 0.1}], PLAIN)
    assert not struct.unpack_from("<I", sidecar.latest("exposure").blendop, 20)[0] & 0x04


def test_add_mask_errors():
    sidecar = _sidecar()
    for operation, shapes, code in [("sigmoid", [{"x": 0.5, "y": 0.5, "radius": 0.1}], "module_not_in_history"),
                                    ("retouch", [{"x": 0.5, "y": 0.5, "radius": 0.1}], "bad_module"),
                                    ("exposure", [], "bad_shape"), ("exposure", "circle", "bad_shape"),
                                    ("exposure", [{"x": 0.5, "y": 0.5, "radius": 0.1, "combine": "xor"}], "bad_shape")]:
        with pytest.raises(masks.MaskError) as info:
            masks.add_mask(sidecar, operation, shapes, PLAIN)
        assert info.value.code == code
    assert sidecar.history_end == 2 and sidecar.forms() == []  # nothing was written


def test_clear_mask_restores_whole_image_blending():
    sidecar = _sidecar()
    with pytest.raises(masks.MaskError) as info:
        masks.clear_mask(sidecar, "exposure")
    assert info.value.code == "no_mask"
    masks.add_mask(sidecar, "exposure", [{"x": 0.5, "y": 0.5, "radius": 0.1}], PLAIN)
    assert masks.clear_mask(sidecar, "exposure")["shapes_removed"] == 1
    sidecar = _reparse(sidecar)
    blend = sidecar.latest("exposure").blendop
    assert struct.unpack_from("<I", blend, 0)[0] == 0 and struct.unpack_from("<i", blend, 24)[0] == 0
    # darktable keeps the previous shape list when an entry carries none; the shapes are simply
    # unreferenced (darktable drops unused shapes itself), so no module lists a mask any more.
    assert masks.list_masks(sidecar, PLAIN)["modules"] == []


def test_undone_history_steps_are_dropped_like_a_new_edit_in_darktable():
    sidecar = _sidecar(_entry(2, "exposure", struct.pack("<i4fi", 0, 0.0, 2.0, 50.0, -4.0, 0), 6), history_end=2)
    assert sidecar.latest("exposure").params == EXPOSURE  # entry 2 is undone
    masks.add_mask(sidecar, "exposure", [{"x": 0.5, "y": 0.5, "radius": 0.1}], PLAIN)
    sidecar = _reparse(sidecar)
    assert [item.num for item in sidecar.active_history()] == [0, 1, 2]
    assert sidecar.latest("exposure").params == EXPOSURE and sidecar.history_end == 3


def test_only_the_newest_forms_snapshot_counts():
    def row(num, form_id):
        return (f'<rdf:li darktable:mask_num="{num}" darktable:mask_id="{form_id}" darktable:mask_type="1" '
                f'darktable:mask_name="c" darktable:mask_version="6" darktable:mask_points="{bytes(16).hex()}" '
                f'darktable:mask_nb="1" darktable:mask_src="{bytes(8).hex()}"/>')
    sidecar = _sidecar(masks_rows=row(0, 11) + row(1, 11) + row(1, 12) + row(5, 13))
    assert [form.id for form in sidecar.forms()] == [11, 12]   # num 5 is beyond history_end


@pytest.mark.parametrize("kwargs,entry", [
    ({"version": "4"}, None),
    ({}, _entry(0, "exposure", EXPOSURE, 6, blendop_version=13)),
    ({}, _entry(0, "exposure", EXPOSURE, 6, blend=bytes(100))),
])
def test_other_format_versions_are_refused(kwargs, entry):
    with pytest.raises(masks.MaskError) as info:
        sidecar = masks.Sidecar.parse(_xmp([entry or _entry(0, "exposure", EXPOSURE, 6)], **kwargs))
        masks.add_mask(sidecar, "exposure", [{"x": 0.5, "y": 0.5, "radius": 0.1}], PLAIN)
    assert info.value.code == "unsupported_version"


def test_old_mask_versions_and_broken_sidecars_are_refused():
    old = ('<rdf:li darktable:mask_num="0" darktable:mask_id="5" darktable:mask_type="1" darktable:mask_name="c" '
           f'darktable:mask_version="5" darktable:mask_points="{bytes(16).hex()}" darktable:mask_nb="1" '
           f'darktable:mask_src="{bytes(8).hex()}"/>')
    with pytest.raises(masks.MaskError) as info:
        _sidecar(masks_rows=old).forms()
    assert info.value.code == "unsupported_version"
    for text in ("<not xml", "<x:xmpmeta xmlns:x='adobe:ns:meta/'/>"):
        with pytest.raises(masks.MaskError) as info:
            masks.Sidecar.parse(text)
        assert info.value.code == "bad_sidecar"


# ---- retouch --------------------------------------------------------------------------------

def test_retouch_creates_the_module_entry_with_spots():
    sidecar = _sidecar()
    result = masks.add_retouch(sidecar, [
        {"x": 0.25, "y": 0.375, "radius": 0.035},
        {"x": 0.75, "y": 0.75, "radius": 0.04, "mode": "clone", "source_x": 0.5, "source_y": 0.75},
        {"x": 0.5, "y": 0.2, "radius": 0.05, "mode": "fill", "fill_color": [1, 0, 0]},
        {"x": 0.5, "y": 0.5, "radius": 0.05, "mode": "blur", "blur_radius": 30},
    ], PLAIN)
    assert result["spots_total"] == 4
    assert result["spots"][0] == {"mode": "heal", "source_x": 0.3375, "source_y": 0.375, "source_defaulted": True}
    sidecar = _reparse(sidecar)
    item = sidecar.latest("retouch")
    assert item.enabled and item.modversion == 3 and item.blendop_version == 14
    params = item.params
    assert len(params) == 13260
    rows, tail = masks._retouch_unpack(item)
    assert [row[2] for row in rows] == [2, 1, 4, 3]                 # heal, clone, fill, blur
    assert all(row[1] == 0 and row[10] == 2 for row in rows)        # full image scale, distort mode 2
    assert rows[2][5] == 1 and rows[2][6:9] == (1.0, 0.0, 0.0) and rows[3][4] == 30.0
    assert tail[0] == 3 and tail[4:7] == (-3.0, 0.0, 3.0) and tail[-1] == 2000
    forms = {form.id: form for form in sidecar.forms()}
    group = forms[struct.unpack_from("<i", item.blendop, 24)[0]]
    assert struct.unpack_from("<I", item.blendop, 0)[0] == 0        # retouch does not use blend masking
    assert group.type == masks.TYPE_GROUP | masks.TYPE_CLONE and group.name == "grp retouch"
    assert [member[0] for member in group.members()] == [row[0] for row in rows]
    types = [forms[row[0]].type for row in rows]
    assert types == [1 | 8, 1 | 8, 1 | 128, 1 | 128]
    assert struct.unpack("<2f", forms[rows[1][0]].source) == pytest.approx((0.5, 0.75))


def test_retouch_adds_to_existing_spots_and_clears():
    sidecar = _sidecar()
    masks.add_retouch(sidecar, [{"x": 0.2, "y": 0.2, "radius": 0.02}], PLAIN)
    sidecar = _reparse(sidecar)
    assert masks.add_retouch(sidecar, [{"x": 0.6, "y": 0.6, "radius": 0.02}], PLAIN)["spots_total"] == 2
    listing = masks.list_masks(_reparse(sidecar), PLAIN)
    assert [(s["x"], s["y"]) for s in listing["modules"][0]["shapes"]] == [(0.2, 0.2), (0.6, 0.6)]
    assert "source_x" in listing["modules"][0]["shapes"][0]
    assert masks.add_retouch(sidecar, [{"x": 0.4, "y": 0.4, "radius": 0.02}], PLAIN,
                             replace_existing=True)["spots_total"] == 1
    assert masks.clear_mask(sidecar, "retouch")["shapes_removed"] == 1
    sidecar = _reparse(sidecar)
    assert masks._retouch_unpack(sidecar.latest("retouch"))[0] == []
    assert masks.list_masks(sidecar, PLAIN)["modules"] == []
    # and spots can be added again afterwards
    assert masks.add_retouch(sidecar, [{"x": 0.4, "y": 0.4, "radius": 0.02}], PLAIN)["spots_total"] == 1


def test_default_source_stays_inside_the_photo():
    sidecar = _sidecar()
    result = masks.add_retouch(sidecar, [{"x": 0.97, "y": 0.5, "radius": 0.02}], PLAIN)
    assert result["spots"][0]["source_x"] == pytest.approx(0.92)


@pytest.mark.parametrize("spots,code", [
    ([], "bad_shape"), (["x"], "bad_shape"),
    ([{"x": 0.5, "y": 0.5, "radius": 0.02, "mode": "erase"}], "bad_shape"),
    ([{"type": "gradient", "x": 0.5, "y": 0.5}], "bad_shape"),
    ([{"type": "polygon", "points": [[0, 0], [0.1, 0], [0.1, 0.1]]}], "bad_shape"),
    ([{"x": 0.5, "y": 0.5, "radius": 0.02, "mode": "fill", "fill_color": [1, 2]}], "bad_shape"),
    ([{"x": 0.5, "y": 0.5, "radius": 0.02}] * 101, "bad_shape"),
])
def test_bad_spots_are_refused(spots, code):
    with pytest.raises(masks.MaskError) as info:
        masks.add_retouch(_sidecar(), spots, PLAIN)
    assert info.value.code == code


def test_retouch_spot_limit():
    sidecar = _sidecar()
    for _ in range(3):
        masks.add_retouch(sidecar, [{"x": 0.5, "y": 0.5, "radius": 0.01}] * 100, PLAIN)
    with pytest.raises(masks.MaskError) as info:
        masks.add_retouch(sidecar, [{"x": 0.5, "y": 0.5, "radius": 0.01}], PLAIN)
    assert info.value.code == "too_many_spots"


# ---- server tools ---------------------------------------------------------------------------

class FakeDarktable:
    """Stands in for the bridge: serves a sidecar file and records what gets applied."""

    def __init__(self, tmp_path, text, info=None):
        self.photo = tmp_path / "IMG_1.jpg"
        Image.new("RGB", (12, 8)).save(self.photo)
        self.sidecar = tmp_path / "IMG_1.jpg.xmp"
        if text is not None:
            self.sidecar.write_text(text, encoding="utf-8")
        self.info = {"sidecar": str(self.sidecar), "path": str(tmp_path), "filename": "IMG_1.jpg", "id": 1,
                     "width": 1200, "height": 800, "final_width": 0, "final_height": 0, **(info or {})}
        self.calls, self.applied = [], None

    def call(self, name, *args, **kwargs):
        self.calls.append(name)
        if name == "sidecar_info":
            return self.info
        if name == "apply_sidecar":
            self.applied = open(args[0], encoding="utf-8").read()
            self.applied_path = args[0]
            return {"applied": "IMG_1.jpg"}
        raise AssertionError(name)


def test_add_mask_tool_round_trips_through_darktable(monkeypatch, tmp_path):
    fake = FakeDarktable(tmp_path, _sidecar().to_text())
    monkeypatch.setattr(server, "bridge", fake)
    result = server.add_mask("Exposure", [{"type": "circle", "x": 0.5, "y": 0.5, "radius": 0.1}])
    assert result["ok"] and result["result"]["image"] == "IMG_1.jpg"
    assert fake.calls == ["sidecar_info", "apply_sidecar"]
    applied = masks.Sidecar.parse(fake.applied)
    assert masks.list_masks(applied, PLAIN)["modules"][0]["module"] == "exposure"
    import os
    assert not os.path.exists(fake.applied_path)           # temp file removed
    assert "mask_id" not in fake.sidecar.read_text()        # the photo's own sidecar is left to darktable


def test_friendly_module_names_and_retouch_and_listing(monkeypatch, tmp_path):
    text = _sidecar(_entry(2, "colorbalancergb", bytes(8), 5)).to_text()
    fake = FakeDarktable(tmp_path, text)
    monkeypatch.setattr(server, "bridge", fake)
    assert server.add_mask("color_balance", [{"x": 0.5, "y": 0.5, "radius": 0.1}])["result"]["module"] == "colorbalancergb"
    fake.sidecar.write_text(fake.applied, encoding="utf-8")
    assert server.retouch([{"x": 0.3, "y": 0.3, "radius": 0.02}])["result"]["spots_total"] == 1
    fake.sidecar.write_text(fake.applied, encoding="utf-8")
    fake.calls.clear()
    listing = server.list_masks()
    assert fake.calls == ["sidecar_info"]                   # listing never writes
    assert [m["module"] for m in listing["result"]["modules"]] == ["colorbalancergb", "retouch"]
    assert server.clear_mask("retouch")["result"]["shapes_removed"] == 1


def test_tool_errors_are_structured(monkeypatch, tmp_path):
    fake = FakeDarktable(tmp_path, _sidecar().to_text())
    monkeypatch.setattr(server, "bridge", fake)
    assert server.add_mask("sigmoid", [{"x": 0.5, "y": 0.5, "radius": 0.1}])["error"] == "module_not_in_history"
    assert server.add_mask("exposure", [{"x": 5, "y": 0.5, "radius": 0.1}])["error"] == "bad_shape"
    assert server.add_mask("../etc", [])["error"] == "unknown_module"
    assert server.add_mask("", [])["error"] == "bad_module"
    assert server.add_mask("exposure", [{"x": 0.5, "y": 0.5, "radius": 0.1}], invert="yes")["error"] == "bad_flag"
    assert server.retouch([{"x": 0.5, "y": 0.5, "radius": 0.1}], replace=1)["error"] == "bad_flag"
    assert server.clear_mask("exposure")["error"] == "no_mask"
    assert fake.applied is None                               # nothing reached darktable

    missing = FakeDarktable(tmp_path / "x", None) if (tmp_path / "x").mkdir() is None else None
    monkeypatch.setattr(server, "bridge", missing)
    result = server.list_masks()
    assert result["error"] == "no_sidecar" and "sidecar" in result["hint"]

    class Failing(FakeDarktable):
        def call(self, name, *args, **kwargs):
            if name == "apply_sidecar":
                return {"error": "darktable could not read the sidecar"}
            return super().call(name, *args, **kwargs)

    monkeypatch.setattr(server, "bridge", Failing(tmp_path, _sidecar().to_text()))
    assert server.retouch([{"x": 0.5, "y": 0.5, "radius": 0.02}])["error"] == "darktable_error"

    class NoImage(FakeDarktable):
        def call(self, name, *args, **kwargs):
            return {"error": "no image open in the darkroom"}

    monkeypatch.setattr(server, "bridge", NoImage(tmp_path, _sidecar().to_text()))
    assert server.list_masks() == {"ok": False, "error": "darktable_error",
                                   "message": "no image open in the darkroom"}


def test_rotated_photo_uses_exif_orientation(monkeypatch, tmp_path):
    fake = FakeDarktable(tmp_path, _sidecar().to_text(), {"final_width": 800, "final_height": 1200})
    exif = Image.Exif()
    exif[0x0112] = 6
    Image.new("RGB", (12, 8)).save(fake.photo, exif=exif)
    monkeypatch.setattr(server, "bridge", fake)
    assert server.add_mask("exposure", [{"x": 0.0, "y": 0.0, "radius": 0.1, "feather": 0}])["ok"]
    forms = masks.Sidecar.parse(fake.applied).forms()
    circle = next(form for form in forms if not form.is_group)
    assert struct.unpack("<4f", circle.points)[:2] == pytest.approx((0.0, 1.0))
