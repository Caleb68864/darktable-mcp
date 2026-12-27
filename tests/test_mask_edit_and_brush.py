"""The brush shape, and edit_mask: changing or removing one shape in place."""

from __future__ import annotations

import struct

import pytest

from darktable_mcp import masks, overlay, server
from tests.test_masks import _reparse, _sidecar

G = masks.Geometry(1200, 800)


def _flat(points):
    return [value for point in points for value in point]


def _shapes(sidecar, module="exposure"):
    listed = masks.list_masks(sidecar, G)["modules"]
    return next(m for m in listed if m["module"] == module)["shapes"]


# ---- brush ----------------------------------------------------------------------------------

def test_brush_packs_darktable_brush_nodes():
    kind, points, count = masks.build_shape(
        {"type": "brush", "points": [[0.25, 0.5], [0.75, 0.5]], "width": 0.1, "hardness": 0.5, "smooth": False}, G)
    assert kind == masks.TYPE_BRUSH and count == 2 and len(points) == 2 * 44
    node = struct.unpack_from("<10fi", points)
    assert node[0:2] == pytest.approx((0.25, 0.5)) and node[2:6] == pytest.approx((0.25, 0.5, 0.25, 0.5))
    # half the width, as a fraction of the short side: 0.05 * 1200 px / 800 px
    assert node[6] == pytest.approx(0.075) and node[7] == pytest.approx(0.075)
    assert node[8] == pytest.approx(1.0) and node[9] == pytest.approx(0.5) and node[10] == masks.STATE_USER


def test_smooth_brush_control_points_match_darktables_catmull_rom():
    pts = [[0.2, 0.7], [0.5, 0.3], [0.8, 0.7]]
    _, packed, _ = masks.build_shape({"type": "brush", "points": pts}, G)
    nodes = [struct.unpack_from("<10fi", packed, 44 * i) for i in range(3)]
    assert all(node[10] == masks.STATE_NORMAL for node in nodes)
    # middle node: ctrl1 = P + (prev - next)/6, ctrl2 = P + (next - prev)/6
    assert nodes[1][2:4] == pytest.approx((0.5 - 0.6 / 6, 0.3))
    assert nodes[1][4:6] == pytest.approx((0.5 + 0.6 / 6, 0.3))
    # first node: the missing neighbour is the mirror of the second node
    assert nodes[0][4:6] == pytest.approx((0.2 + 0.6 / 6, 0.7 - 0.8 / 6))
    assert nodes[2][2:4] == pytest.approx((0.8 - 0.6 / 6, 0.7 - 0.8 / 6))


@pytest.mark.parametrize("spec", [
    {"type": "brush", "points": [[0.1, 0.1]]},
    {"type": "brush", "points": [[0.1, 0.1], [0.2, 1.2]]},
    {"type": "brush", "points": [[0.1, 0.1], [0.2, 0.2]], "feather": 0.1},
    {"type": "brush", "points": [[0.1, 0.1], [0.2, 0.2]], "width": 0},
    {"type": "brush", "points": [[0.1, 0.1], [0.2, 0.2]], "hardness": 0},
    {"type": "brush", "points": [[0.1, 0.1], [0.2, 0.2]], "smooth": "yes"},
])
def test_bad_brushes_are_refused(spec):
    with pytest.raises(masks.MaskError):
        masks.build_shape(spec, G)


@pytest.mark.parametrize("orientation", range(8))
def test_brush_round_trips_through_list_masks(orientation):
    geometry = masks.Geometry(1200, 800, orientation=orientation)
    spec = {"type": "brush", "points": [[0.2, 0.7], [0.5, 0.3], [0.8, 0.6]], "width": 0.06, "hardness": 0.4}
    sidecar = _sidecar()
    masks.add_mask(sidecar, "exposure", [spec], geometry)
    shape = masks.list_masks(_reparse(sidecar), geometry)["modules"][0]["shapes"][0]
    assert shape["type"] == "brush" and shape["smooth"] is True
    assert _flat(shape["points"]) == pytest.approx(_flat(spec["points"]), abs=1e-4)
    assert shape["width"] == pytest.approx(0.06, abs=1e-4) and shape["hardness"] == pytest.approx(0.4, abs=1e-4)


def test_brush_retouch_spot_needs_a_source():
    spot = {"type": "brush", "points": [[0.2, 0.4], [0.3, 0.4]], "mode": "heal"}
    with pytest.raises(masks.MaskError):
        masks.add_retouch(_sidecar(), [spot], G)
    sidecar = _sidecar()
    masks.add_retouch(sidecar, [{**spot, "source_x": 0.5, "source_y": 0.4}], G)
    shape = _shapes(_reparse(sidecar), "retouch")[0]
    assert shape["type"] == "brush" and shape["source_x"] == pytest.approx(0.5)


def test_brush_outline_is_drawn_as_a_band():
    from PIL import Image

    image = Image.new("RGB", (600, 400), (0, 0, 0))
    modules = [{"module": "exposure", "instance": 0, "shapes": [
        {"type": "brush", "points": [[0.2, 0.5], [0.8, 0.5]], "width": 0.1, "smooth": True}]}]
    out = overlay.draw_masks(image, modules)
    assert out.getpixel((300, 170)) != (0, 0, 0) or out.getpixel((300, 171)) != (0, 0, 0)   # upper edge
    assert out.getpixel((300, 200)) == (0, 0, 0)                                              # centre is clear


# ---- list_masks additions -------------------------------------------------------------------

def test_list_masks_reports_feather_opacity_and_combine():
    sidecar = _sidecar()
    masks.add_mask(sidecar, "exposure", [
        {"type": "circle", "x": 0.3, "y": 0.5, "radius": 0.1, "feather": 0.05, "opacity": 0.6},
        {"type": "ellipse", "x": 0.6, "y": 0.5, "radius_x": 0.1, "radius_y": 0.05, "combine": "difference"},
        {"type": "polygon", "points": [[0.1, 0.1], [0.2, 0.1], [0.2, 0.2]], "feather": 0.03}], G)
    a, b, c = _shapes(sidecar)
    assert (a["feather"], a["opacity"], a["combine"]) == (pytest.approx(0.05), 0.6, "union")
    assert b["combine"] == "difference" and b["feather"] == pytest.approx(0.02)
    assert c["feather"] == pytest.approx(0.03)


# ---- edit_mask ------------------------------------------------------------------------------

def _one_circle():
    sidecar = _sidecar()
    masks.add_mask(sidecar, "exposure", [{"type": "circle", "x": 0.3, "y": 0.5, "radius": 0.05, "feather": 0.01}], G)
    return sidecar, _shapes(sidecar)[0]["id"]


def test_move_and_scale_keep_the_id_and_other_settings():
    sidecar, shape_id = _one_circle()
    forms_before = len(sidecar.forms())
    result = masks.edit_mask(sidecar, "exposure", shape_id, G, move=[0.2, -0.1], scale=2.0)
    shape = _shapes(_reparse(sidecar))[0]
    assert shape["id"] == shape_id and len(sidecar.forms()) == forms_before
    assert (shape["x"], shape["y"], shape["radius"]) == pytest.approx((0.5, 0.4, 0.1), abs=1e-4)
    assert shape["feather"] == pytest.approx(0.01, abs=1e-4)
    assert result["shape"]["x"] == pytest.approx(0.5, abs=1e-4) and result["shapes_in_mask"] == 1


def test_changes_override_move_and_scale():
    sidecar, shape_id = _one_circle()
    masks.edit_mask(sidecar, "exposure", shape_id, G, move=[0.1, 0], scale=3,
                    changes={"radius": 0.07, "feather": 0.04, "opacity": 0.5})
    shape = _shapes(sidecar)[0]
    assert (shape["x"], shape["radius"], shape["feather"], shape["opacity"]) == pytest.approx((0.4, 0.07, 0.04, 0.5), abs=1e-4)


def test_repeated_edits_do_not_drift():
    sidecar, shape_id = _one_circle()
    for _ in range(25):
        masks.edit_mask(sidecar, "exposure", shape_id, G, move=[0.01, 0.01])
        masks.edit_mask(sidecar, "exposure", shape_id, G, move=[-0.01, -0.01])
    shape = _shapes(sidecar)[0]
    assert (shape["x"], shape["y"], shape["radius"]) == pytest.approx((0.3, 0.5, 0.05), abs=2e-5)


@pytest.mark.parametrize("orientation", range(8))
def test_edit_moves_on_screen_in_every_orientation(orientation):
    geometry = masks.Geometry(1200, 800, orientation=orientation)
    sidecar = _sidecar()
    masks.add_mask(sidecar, "exposure", [{"type": "ellipse", "x": 0.3, "y": 0.4, "radius_x": 0.1, "radius_y": 0.05,
                                          "rotation": 20}], geometry)
    shape_id = masks.list_masks(sidecar, geometry)["modules"][0]["shapes"][0]["id"]
    masks.edit_mask(sidecar, "exposure", shape_id, geometry, move=[0.1, 0.2])
    shape = masks.list_masks(sidecar, geometry)["modules"][0]["shapes"][0]
    assert (shape["x"], shape["y"]) == pytest.approx((0.4, 0.6), abs=1e-4)
    assert (shape["radius_x"], shape["radius_y"], shape["rotation"]) == pytest.approx((0.1, 0.05, 20), abs=1e-2)


def test_scaling_points_is_about_their_centre():
    sidecar = _sidecar()
    masks.add_mask(sidecar, "exposure", [{"type": "polygon", "points": [[0.4, 0.4], [0.6, 0.4], [0.6, 0.6], [0.4, 0.6]]}], G)
    shape_id = _shapes(sidecar)[0]["id"]
    masks.edit_mask(sidecar, "exposure", shape_id, G, scale=0.5)
    assert _flat(_shapes(sidecar)[0]["points"]) == pytest.approx([0.45, 0.45, 0.55, 0.45, 0.55, 0.55, 0.45, 0.55], abs=1e-4)


def test_gradient_edit_and_no_scale():
    sidecar = _sidecar()
    masks.add_mask(sidecar, "exposure", [{"type": "gradient", "x": 0.5, "y": 0.4, "rotation": 90, "softness": 0.5}], G)
    shape_id = _shapes(sidecar)[0]["id"]
    masks.edit_mask(sidecar, "exposure", shape_id, G, move=[0, 0.1], changes={"softness": 0.2})
    shape = _shapes(sidecar)[0]
    assert (shape["y"], shape["rotation"], shape["softness"]) == pytest.approx((0.5, 90, 0.2), abs=1e-3)
    with pytest.raises(masks.MaskError):
        masks.edit_mask(sidecar, "exposure", shape_id, G, scale=2)


def test_remove_one_shape_keeps_the_others_and_the_last_removal_clears_the_mask():
    sidecar = _sidecar()
    masks.add_mask(sidecar, "exposure", [{"type": "circle", "x": 0.3, "y": 0.5, "radius": 0.05},
                                         {"type": "circle", "x": 0.7, "y": 0.5, "radius": 0.05, "combine": "difference"}], G)
    first, second = (s["id"] for s in _shapes(sidecar))
    result = masks.edit_mask(sidecar, "exposure", first, G, remove=True)
    left = _shapes(_reparse(sidecar))
    assert result["shapes_in_mask"] == 1 and [s["id"] for s in left] == [second]
    assert left[0]["combine"] == "union"            # it now starts the mask
    assert all(form.id != first for form in sidecar.forms())
    masks.edit_mask(sidecar, "exposure", second, G, remove=True)
    assert masks.list_masks(_reparse(sidecar), G)["modules"] == []
    with pytest.raises(masks.MaskError) as error:
        masks.edit_mask(sidecar, "exposure", second, G, remove=True)
    assert error.value.code == "no_mask"


def test_retouch_spot_moves_with_its_source_and_can_be_removed():
    sidecar = _sidecar()
    masks.add_retouch(sidecar, [{"x": 0.3, "y": 0.4, "radius": 0.02, "mode": "heal", "source_x": 0.5, "source_y": 0.4},
                                {"x": 0.7, "y": 0.2, "radius": 0.02, "mode": "blur"}], G)
    heal, blur = (s["id"] for s in _shapes(sidecar, "retouch"))
    masks.edit_mask(sidecar, "retouch", heal, G, move=[0.05, 0.1])
    spot = _shapes(sidecar, "retouch")[0]
    assert (spot["x"], spot["y"], spot["source_x"], spot["source_y"]) == pytest.approx((0.35, 0.5, 0.55, 0.5), abs=1e-4)
    masks.edit_mask(sidecar, "retouch", heal, G, changes={"source_x": 0.8})
    assert _shapes(sidecar, "retouch")[0]["source_x"] == pytest.approx(0.8, abs=1e-4)
    masks.edit_mask(sidecar, "retouch", heal, G, remove=True)
    rows, _tail = masks._retouch_unpack(_reparse(sidecar).latest("retouch"))
    assert [row[0] for row in rows] == [blur]
    assert [s["id"] for s in _shapes(sidecar, "retouch")] == [blur]


@pytest.mark.parametrize("kwargs,code", [
    ({"move": [2, 0]}, "bad_change"),
    ({"move": [0.9, 0]}, "bad_shape"),             # leaves the photo
    ({"scale": 0}, "bad_change"),
    ({"changes": {"type": "ellipse"}}, "bad_change"),
    ({"changes": {"colour": 1}}, "bad_shape"),
    ({"changes": "radius=1"}, "bad_change"),
    ({}, "bad_change"),
    ({"remove": True, "move": [0.1, 0]}, "bad_change"),
])
def test_bad_edits_are_refused_and_change_nothing(kwargs, code):
    sidecar, shape_id = _one_circle()
    before = sidecar.to_text()
    with pytest.raises(masks.MaskError) as error:
        masks.edit_mask(sidecar, "exposure", shape_id, G, **kwargs)
    assert error.value.code == code and sidecar.to_text() == before


def test_unknown_shape_and_module_errors():
    sidecar, shape_id = _one_circle()
    with pytest.raises(masks.MaskError) as error:
        masks.edit_mask(sidecar, "exposure", shape_id + 99, G, move=[0.1, 0])
    assert error.value.code == "unknown_shape" and str(shape_id) in error.value.hint
    with pytest.raises(masks.MaskError) as error:
        masks.edit_mask(sidecar, "sharpen", shape_id, G, move=[0.1, 0])
    assert error.value.code == "module_not_in_history"


def test_edit_mask_tool_checks_arguments_before_touching_darktable(monkeypatch):
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: calls.append(a) or {})
    assert server.edit_mask("exposure", "1", move=[0.1, 0])["error"] == "bad_shape_id"
    assert server.edit_mask("exposure", True, move=[0.1, 0])["error"] == "bad_shape_id"
    assert server.edit_mask("exposure", 1, remove="yes")["error"] == "bad_flag"
    assert server.edit_mask("exposure", 1, move=[0.1, 0], instance=-1)["ok"] is False
    assert calls == []
