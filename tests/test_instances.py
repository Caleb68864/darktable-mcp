"""Offline tests for extra module instances (add_module_instance) and smooth polygon masks.

How darktable 5.6.0 stores an instance was read from its source (develop.c, iop_order.c, exif.cc), from
the sidecar a live session wrote after "duplicate instance", and proven by darktable-cli renders of two
masked exposure instances (see the README section on local edits): a history entry with a
`multi_priority`, plus an explicit `iop_order_list`. Without that list darktable drops the entry.
"""

from __future__ import annotations

import math
import struct

import pytest
from PIL import Image

from darktable_mcp import masks, overlay, server
from tests.test_masks import PLAIN, FakeDarktable, _entry, _reparse

# dt_iop_exposure_params_t v7 as darktable wrote it for +1 EV
EXPOSURE_V7 = struct.pack("<i4f2i", 0, 0.0, 1.0, 50.0, -4.0, 0, 1)


def _sidecar(version: str = "5", order_list: str | None = None, exposure: bytes = EXPOSURE_V7,
             modversion: int = 7, extra: tuple[str, ...] = ()) -> masks.Sidecar:
    entries = [_entry(0, "flip", struct.pack("<i", -1), 2),
               _entry(1, "exposure", exposure, modversion), *extra]
    text = f'''<?xml version="1.0" encoding="UTF-8"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="XMP Core 4.4.0-Exiv2">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/"
    xmlns:darktable="http://darktable.sf.net/" xmp:Rating="3" darktable:xmp_version="5"
    darktable:history_end="{len(entries)}" darktable:iop_order_version="{version}"
    {f'darktable:iop_order_list="{order_list}"' if order_list else ""}>
   <darktable:masks_history><rdf:Seq/></darktable:masks_history>
   <darktable:history><rdf:Seq>{"".join(entries)}</rdf:Seq></darktable:history>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>'''
    return masks.Sidecar.parse(text)


def _ev(item: masks.HistoryItem) -> float:
    return struct.unpack("<i4f2i", item.params)[2]


def _order(sidecar: masks.Sidecar, operation: str = "exposure") -> list[int]:
    return [number for op, number in sidecar.iop_order_list() if op == operation]


def _instance_entries(sidecar: masks.Sidecar, operation: str = "exposure") -> list[masks.HistoryItem]:
    return [item for item in sidecar.active_history() if item.operation == operation]


# ---- the pipeline order ---------------------------------------------------------------------

def test_builtin_orders_match_darktable_5_6_0():
    raw, jpeg = masks.BUILTIN_ORDERS[4], masks.BUILTIN_ORDERS[5]
    assert len(raw) == len(jpeg) == 93 and sorted(raw) == sorted(jpeg)
    for order in (raw, jpeg):                       # what darktable's own sanity check demands
        assert order[0] == "rawprepare" and order[-1] == "gamma"
        assert len(set(order)) == len(order)
    assert jpeg.index("colorin") < jpeg.index("exposure") < jpeg.index("colorbalancergb")
    assert raw.index("exposure") < raw.index("colorin")     # exposure runs before the colour profile on raw
    assert jpeg.index("colorin") == jpeg.index("demosaic") + 1     # ...and after it for non-raw files


# ---- add_instance ---------------------------------------------------------------------------

def test_instance_is_a_new_history_entry_plus_an_explicit_pipeline_order():
    sidecar = _sidecar()
    assert masks._DT + "iop_order_list" not in sidecar.description.attrib       # darktable writes none yet
    result = masks.add_instance(sidecar, "exposure", settings={"exposure": -0.7})
    assert result["instance"] == 1 and result["settings"] == {"exposure": -0.7}

    entry = sidecar.latest("exposure", 1)
    assert entry.multi_priority == 1 and entry.enabled and entry.modversion == 7
    assert entry.multi_name == "1" and entry.element.get(masks._DT + "multi_name_hand_edited") == "0"
    assert _ev(entry) == pytest.approx(-0.7) and _ev(sidecar.latest("exposure", 0)) == 1.0   # base untouched
    assert entry.num == 2 and sidecar.history_end == 3

    # blending is back to the default: off, opacity 100, normal, scene-referred RGB, no mask
    blend = entry.blendop
    assert blend == _scene_default_blend()
    assert struct.unpack_from("<I", blend, 0)[0] == 0 and struct.unpack_from("<i", blend, 24)[0] == 0

    # the order list darktable needs: the built-in order with exposure,1 right behind exposure,0
    order = sidecar.iop_order_list()
    expected = [(name, 0) for name in masks.BUILTIN_ORDERS[5]]
    expected.insert(expected.index(("exposure", 0)) + 1, ("exposure", 1))
    assert order == expected
    text = _reparse(sidecar).description.get(masks._DT + "iop_order_list")
    assert text.startswith("rawprepare,0,") and text.endswith(",gamma,0") and "exposure,0,exposure,1," in text


def _scene_default_blend() -> bytes:
    blend = bytearray(masks._default_blend())
    masks._reset_parametric(blend)
    return bytes(blend)


def test_raw_photos_use_the_raw_order_and_old_orders_are_refused():
    raw = _sidecar(version="4")
    masks.add_instance(raw, "exposure")
    order = raw.iop_order_list()
    assert order[0] == ("rawprepare", 0) and order[-1] == ("gamma", 0)
    assert order.index(("exposure", 1)) == order.index(("exposure", 0)) + 1
    assert order.index(("exposure", 0)) < order.index(("colorin", 0))

    for version in ("0", "1", "2", "3", ""):
        with pytest.raises(masks.MaskError) as info:
            masks.add_instance(_sidecar(version=version), "exposure")
        assert info.value.code == "unsupported_order"


def test_later_instances_follow_the_last_one_and_numbers_are_not_reused():
    sidecar = _sidecar()
    masks.add_instance(sidecar, "exposure", name="face")
    masks.add_instance(sidecar, "exposure")
    assert _order(sidecar) == [0, 1, 2]
    first, second = sidecar.latest("exposure", 1), sidecar.latest("exposure", 2)
    assert (first.multi_name, first.element.get(masks._DT + "multi_name_hand_edited")) == ("face", "1")
    assert (second.multi_name, second.element.get(masks._DT + "multi_name_hand_edited")) == ("2", "0")
    masks.remove_instance(sidecar, "exposure", 2)
    assert masks.add_instance(sidecar, "exposure")["instance"] == 3      # a removed instance keeps its number
    assert _order(sidecar) == [0, 1, 2, 3]
    # entries are consecutive and the whole thing survives a save and reload
    assert [item.num for item in _reparse(sidecar).active_history()] == list(range(sidecar.history_end))


def test_existing_custom_order_is_extended_in_place():
    entries = ",".join(f"{name},0" for name in masks.BUILTIN_ORDERS[5])
    custom = entries.replace("exposure,0", "exposure,0,exposure,1")        # darktable's own list shape
    sidecar = _sidecar(version="0", order_list=custom, extra=(
        _entry(2, "exposure", EXPOSURE_V7, 7).replace('multi_priority="0"', 'multi_priority="1"'),))
    assert masks.add_instance(sidecar, "exposure")["instance"] == 2
    assert _order(sidecar) == [0, 1, 2]
    assert sidecar.iop_order_list().count(("exposure", 2)) == 1


def test_a_copy_of_the_base_keeps_everything_but_the_exposure_value():
    sidecar = _sidecar()
    masks.add_instance(sidecar, "exposure", settings={"black": 0.02})
    copy = sidecar.latest("exposure", 1).params
    assert struct.unpack("<i4f2i", copy) == pytest.approx((0, 0.02, 1.0, 50.0, -4.0, 0, 1))
    masks.add_instance(sidecar, "exposure")                                 # no settings: an exact copy
    assert sidecar.latest("exposure", 2).params == EXPOSURE_V7


def test_only_the_modules_that_work_get_instances():
    for operation in ("temperature", "colorin", "crop", "flip", "retouch", "gamma"):
        with pytest.raises(masks.MaskError) as info:
            masks.add_instance(_sidecar(), operation)
        assert info.value.code == "no_instances"
    with pytest.raises(masks.MaskError) as info:           # allowed, but not in this photo's edit
        masks.add_instance(_sidecar(), "sigmoid")
    assert info.value.code == "module_not_in_history"
    other = _sidecar(extra=(_entry(2, "colorbalancergb", bytes(16), 5),))
    assert masks.add_instance(other, "colorbalancergb")["instance"] == 1
    assert other.latest("colorbalancergb", 1).params == bytes(16)           # settings carry over unchanged
    assert other.latest("colorbalancergb", 1).modversion == 5


@pytest.mark.parametrize("settings, code", [
    ({"exposure": 99}, "bad_value"), ({"exposure": "dark"}, "bad_value"), ({"exposure": math.nan}, "bad_value"),
    ({"exposure": True}, "bad_value"), ({"black": 2}, "bad_value"), ({"contrast": 1}, "unsupported_setting"),
    ({}, "bad_settings"), ("exposure=-1", "bad_settings"), ([], "bad_settings")])
def test_bad_settings_are_refused(settings, code):
    sidecar = _sidecar()
    with pytest.raises(masks.MaskError) as info:
        masks.add_instance(sidecar, "exposure", settings=settings)
    assert info.value.code == code
    assert sidecar.history_end == 2                         # nothing was written


def test_settings_need_the_verified_parameter_layout():
    with pytest.raises(masks.MaskError) as info:            # exposure v6 / a 24-byte blob is not what was verified
        masks.add_instance(_sidecar(exposure=EXPOSURE_V7[:24], modversion=6), "exposure", settings={"exposure": -1})
    assert info.value.code == "unsupported_version"
    deflicker = struct.pack("<i4f2i", 1, 0.0, 1.0, 50.0, -4.0, 0, 1)
    with pytest.raises(masks.MaskError) as info:
        masks.add_instance(_sidecar(exposure=deflicker), "exposure", settings={"exposure": -1})
    assert info.value.code == "unsupported_setting"
    with pytest.raises(masks.MaskError) as info:            # other modules take no overrides
        masks.add_instance(_sidecar(extra=(_entry(2, "colorbalancergb", bytes(16), 5),)), "colorbalancergb",
                           settings={"contrast": 1})
    assert info.value.code == "unsupported_setting"
    # without overrides a copy needs no layout knowledge at all
    assert masks.add_instance(_sidecar(exposure=EXPOSURE_V7[:24], modversion=6), "exposure")["instance"] == 1


@pytest.mark.parametrize("name", ["x" * 41, "tab\there", 5, None])
def test_bad_names_are_refused(name):
    with pytest.raises(masks.MaskError) as info:
        masks.add_instance(_sidecar(), "exposure", name=name)
    assert info.value.code == "bad_name"


def test_instance_limit():
    sidecar = _sidecar()
    for expected in range(1, masks.MAX_INSTANCE + 1):
        assert masks.add_instance(sidecar, "exposure")["instance"] == expected
    with pytest.raises(masks.MaskError) as info:
        masks.add_instance(sidecar, "exposure")
    assert info.value.code == "too_many_instances"


# ---- masks and blending of one instance -----------------------------------------------------

CIRCLE = [{"type": "circle", "x": 0.5, "y": 0.5, "radius": 0.1}]


def test_every_mask_tool_takes_an_instance_and_leaves_the_others_alone():
    sidecar = _sidecar()
    masks.add_mask(sidecar, "exposure", CIRCLE, PLAIN)                       # the base: a face
    masks.add_instance(sidecar, "exposure")
    base_blend = sidecar.latest("exposure", 0).blendop
    masks.add_mask(sidecar, "exposure", [{"type": "gradient", "x": 0.5, "y": 0.4}], PLAIN, instance=1)
    assert sidecar.latest("exposure", 0).blendop == base_blend               # not touched
    groups = [form for form in sidecar.forms() if form.is_group]
    assert len(groups) == 2                                                   # one group each
    ids = [struct.unpack_from("<i", sidecar.latest("exposure", i).blendop, 24)[0] for i in (0, 1)]
    assert ids[0] != ids[1] and all(ids) and {g.id for g in groups} == set(ids)

    masks.set_blend(sidecar, "exposure", opacity=60, instance=1)
    assert masks.describe_blend(sidecar.latest("exposure", 1).blendop)["blend"]["opacity"] == 60.0
    assert sidecar.latest("exposure", 0).blendop == base_blend

    masks.add_parametric_mask(sidecar, "exposure", "luminance", 60, 100, instance=1)
    assert sidecar.latest("exposure", 0).blendop == base_blend
    assert masks.describe_blend(sidecar.latest("exposure", 1).blendop)["parametric"][0]["channel"] == "luminance"

    masks.clear_mask(sidecar, "exposure", instance=1)
    assert sidecar.latest("exposure", 0).blendop == base_blend
    assert struct.unpack_from("<i", sidecar.latest("exposure", 1).blendop, 24)[0] == 0
    assert len([form for form in sidecar.forms() if form.is_group]) == 1     # only the base's group is left


def test_unknown_instances_are_refused_everywhere():
    sidecar = _sidecar()
    for call in (lambda: masks.add_mask(sidecar, "exposure", CIRCLE, PLAIN, instance=1),
                 lambda: masks.set_blend(sidecar, "exposure", opacity=50, instance=2),
                 lambda: masks.add_parametric_mask(sidecar, "exposure", "luminance", 0, 30, instance=1),
                 lambda: masks.clear_mask(sidecar, "exposure", instance=1)):
        with pytest.raises(masks.MaskError) as info:
            call()
        assert info.value.code == "module_not_in_history"


def test_remove_instance_switches_it_off_and_keeps_the_rest():
    sidecar = _sidecar()
    masks.add_instance(sidecar, "exposure")
    masks.add_mask(sidecar, "exposure", CIRCLE, PLAIN, instance=1)
    result = masks.remove_instance(sidecar, "exposure", 1)
    assert result == {"module": "exposure", "instance": 1, "history_item": 4, "enabled": False}
    assert not sidecar.latest("exposure", 1).enabled and sidecar.latest("exposure", 0).enabled
    assert _order(sidecar) == [0, 1]
    for instance, code in ((0, "bad_instance"), (1, "already_off"), (4, "no_such_instance")):
        with pytest.raises(masks.MaskError) as info:
            masks.remove_instance(sidecar, "exposure", instance)
        assert info.value.code == code


def test_list_masks_always_shows_extra_instances():
    sidecar = _sidecar()
    assert masks.list_masks(sidecar, PLAIN)["modules"] == []                 # a plain module stays unlisted
    masks.add_instance(sidecar, "exposure", name="sky")
    masks.add_mask(sidecar, "exposure", CIRCLE, PLAIN)
    modules = masks.list_masks(sidecar, PLAIN)["modules"]
    assert [(m["module"], m["instance"]) for m in modules] == [("exposure", 0), ("exposure", 1)]
    assert modules[1]["name"] == "sky" and modules[1]["shapes"] == [] and modules[1]["blend"]["mask_mode"] == "off"
    assert "name" not in modules[0] and modules[0]["shapes"][0]["type"] == "circle"


def test_action_position_counts_instances_in_pipeline_order():
    sidecar = _sidecar()
    assert masks.action_position(sidecar, "exposure", 0) == 1
    masks.add_instance(sidecar, "exposure")
    masks.add_instance(sidecar, "exposure")
    assert [masks.action_position(sidecar, "exposure", i) for i in (0, 1, 2)] == [1, 2, 3]
    # a user moved instance 2 in front of instance 1 in darktable: the order list says so
    order = sidecar.iop_order_list()
    a, b = order.index(("exposure", 1)), order.index(("exposure", 2))
    order[a], order[b] = order[b], order[a]
    sidecar.set_iop_order_list(order)
    assert [masks.action_position(sidecar, "exposure", i) for i in (0, 2, 1)] == [1, 2, 3]
    with pytest.raises(masks.MaskError) as info:
        masks.action_position(sidecar, "exposure", 5)
    assert info.value.code == "no_such_instance"
    # an instance that was undone (above history_end) does not count as present
    undone = _sidecar()
    masks.add_instance(undone, "exposure")
    undone.description.set(masks._DT + "history_end", "2")
    assert masks.action_position(undone, "exposure", 0) == 1
    with pytest.raises(masks.MaskError):
        masks.action_position(undone, "exposure", 1)


# ---- the server tools -----------------------------------------------------------------------

def test_tools_round_trip_through_darktable(monkeypatch, tmp_path):
    fake = FakeDarktable(tmp_path, _sidecar().to_text())
    monkeypatch.setattr(server, "bridge", fake)
    added = server.add_module_instance("exposure", name="sky", settings={"exposure": -0.7})
    assert added["ok"] and added["result"]["instance"] == 1 and added["result"]["name"] == "sky"
    applied = masks.Sidecar.parse(fake.applied)
    assert _ev(applied.latest("exposure", 1)) == pytest.approx(-0.7) and _order(applied) == [0, 1]

    fake.sidecar.write_text(fake.applied, encoding="utf-8")
    masked = server.add_mask("exposure", CIRCLE, instance=1)
    assert masked["ok"]
    fake.sidecar.write_text(fake.applied, encoding="utf-8")
    listing = server.list_masks()["result"]["modules"]
    assert [(m["module"], m["instance"], len(m["shapes"])) for m in listing] == [("exposure", 1, 1)]
    assert server.set_blend("exposure", opacity=40, instance=1)["result"]["opacity"] == 40.0
    fake.sidecar.write_text(fake.applied, encoding="utf-8")
    assert server.remove_module_instance("exposure", 1)["result"]["enabled"] is False


@pytest.mark.parametrize("call", [
    lambda: server.add_mask("exposure", CIRCLE, instance=-1),
    lambda: server.add_mask("exposure", CIRCLE, instance=True),
    lambda: server.add_mask("exposure", CIRCLE, instance=10),
    lambda: server.add_mask("exposure", CIRCLE, instance="1"),
    lambda: server.clear_mask("exposure", instance=1.5),
    lambda: server.set_blend("exposure", opacity=5, instance=99),
    lambda: server.add_parametric_mask("exposure", "luminance", 0, 30, instance=-2),
    lambda: server.remove_module_instance("exposure", True),
    lambda: server.set_control("exposure", 1.0, instance=-1)])
def test_bad_instance_values_never_reach_darktable(monkeypatch, tmp_path, call):
    fake = FakeDarktable(tmp_path, _sidecar().to_text())
    monkeypatch.setattr(server, "bridge", fake)
    reply = call()
    assert reply["ok"] is False and reply["error"] == "bad_instance"
    assert fake.calls == []


@pytest.mark.parametrize("call, code", [
    (lambda: server.add_module_instance(5), "bad_module"),
    (lambda: server.add_module_instance("exposure", name=5), "bad_name"),
    (lambda: server.add_module_instance("exposure", name="x" * 50), "bad_name"),
    (lambda: server.add_module_instance("Not A Module!"), "unknown_module"),
    (lambda: server.add_module_instance("temperature"), "no_instances"),
    (lambda: server.add_module_instance("exposure", settings={"exposure": 50}), "bad_value")])
def test_instance_tool_errors_are_structured(monkeypatch, tmp_path, call, code):
    monkeypatch.setattr(server, "bridge", FakeDarktable(tmp_path, _sidecar().to_text()))
    reply = call()
    assert reply["ok"] is False and reply["error"] == code


class _ControlBridge(FakeDarktable):
    def call(self, name, *args, **kwargs):
        if name == "set_control":
            self.calls.append((name, *args))
            return {"ok": True, "path": "iop/exposure/exposure", "readback": 0.5}
        return super().call(name, *args, **kwargs)


def test_set_control_addresses_instances_by_pipeline_position(monkeypatch, tmp_path):
    sidecar = _sidecar()
    masks.add_instance(sidecar, "exposure")
    fake = _ControlBridge(tmp_path, sidecar.to_text())
    monkeypatch.setattr(server, "bridge", fake)
    monkeypatch.setattr(server, "_extra_instances", set())
    reply = server.set_control("exposure", -0.7, instance=1)
    assert reply["ok"] and reply["result"]["instance"] == 1
    assert ("set_control", "exposure", -0.7, 2) in fake.calls         # the 2nd exposure in the pipeline
    assert "apply_sidecar" not in fake.calls                          # looking up the position never writes
    # with extra instances around, even the first instance is addressed by position (darktable's own
    # default would be whichever instance was used last)
    fake.calls.clear()
    assert server.set_control("exposure", 0.5)["result"]["instance"] == 0
    assert ("set_control", "exposure", 0.5, 1) in fake.calls
    missing = server.set_control("exposure", 1.0, instance=2)
    assert missing["ok"] is False and missing["error"] == "no_such_instance"


def test_set_control_is_unchanged_without_extra_instances(monkeypatch, tmp_path):
    fake = _ControlBridge(tmp_path, _sidecar().to_text())
    monkeypatch.setattr(server, "bridge", fake)
    monkeypatch.setattr(server, "_extra_instances", set())
    assert server.set_control("exposure", 0.5)["ok"]
    assert fake.calls == [("set_control", "exposure", 0.5)]           # no sidecar round trip, no position


# ---- smooth polygons ------------------------------------------------------------------------

def _catmull(points):
    """darktable's _path_init_ctrl_points (path.c), transcribed: ctrl points of every node."""
    n = len(points)
    out = []
    for k in range(n):
        p1, p2, p3, p4, p5 = (points[(k + d) % n] for d in (-2, -1, 0, 1, 2))
        # _path_catmull_to_bezier(p1, p2, p3, p4) -> (bx1, bx2); (p2, p3, p4, p5) -> (bx1', bx2')
        ctrl1 = tuple((p2[i] + 6 * p3[i] - p4[i]) / 6 for i in (0, 1))
        ctrl2 = tuple((-p2[i] + 6 * p3[i] + p4[i]) / 6 for i in (0, 1))
        out.append((ctrl1, ctrl2))
    return out


def _nodes(points: bytes, count: int):
    return [struct.unpack_from("<8fi", points, 36 * i) for i in range(count)]


POINTS = [[0.2, 0.3], [0.5, 0.15], [0.8, 0.3], [0.85, 0.6], [0.5, 0.85], [0.25, 0.65]]


def test_smooth_polygon_stores_darktables_catmull_rom_control_points():
    kind, packed, count = masks.build_shape({"type": "polygon", "points": POINTS, "smooth": True, "feather": 0.0},
                                            PLAIN)
    assert kind == masks.TYPE_PATH and count == 6
    corners = [PLAIN.to_mask(*p) for p in POINTS]
    for node, (ctrl1, ctrl2) in zip(_nodes(packed, count), _catmull(corners)):
        assert node[8] == masks.STATE_NORMAL                           # darktable computes/keeps them as a smooth node
        assert node[2:4] == pytest.approx(ctrl1, abs=1e-6) and node[4:6] == pytest.approx(ctrl2, abs=1e-6)
    assert sum((list(n[0:2]) for n in _nodes(packed, count)), []) == pytest.approx(sum(map(list, corners), []),
                                                                                  abs=1e-6)
    # the control points are not the corners (that would be a straight edge)
    assert any(abs(n[2] - n[0]) > 1e-3 for n in _nodes(packed, count))


def test_straight_polygon_is_unchanged_and_smooth_must_be_a_boolean():
    _kind, packed, count = masks.build_shape({"type": "polygon", "points": POINTS}, PLAIN)
    for node in _nodes(packed, count):
        assert node[8] == masks.STATE_USER and node[0:2] == node[2:4] == node[4:6]
    assert masks.build_shape({"type": "polygon", "points": POINTS, "smooth": False}, PLAIN)[1] == packed
    for bad in ("yes", 1, None):
        with pytest.raises(masks.MaskError) as info:
            masks.build_shape({"type": "polygon", "points": POINTS, "smooth": bad}, PLAIN)
        assert info.value.code == "bad_shape"
    with pytest.raises(masks.MaskError):                              # smooth only exists for polygons
        masks.build_shape({"type": "circle", "x": 0.5, "y": 0.5, "radius": 0.1, "smooth": True}, PLAIN)


@pytest.mark.parametrize("orientation", [0, 1, 2, 3, 4, 5, 6, 7])
def test_describe_form_round_trips_smooth_polygons(orientation):
    geometry = masks.Geometry(1200, 800, orientation, crop=(0.1, 0.05, 0.95, 0.9))
    for smooth in (True, False):
        kind, packed, count = masks.build_shape({"type": "polygon", "points": POINTS, "smooth": smooth}, geometry)
        form = masks.Form(id=1, type=kind, name="p", points=packed, count=count)
        info = masks.describe_form(form, geometry)
        assert info["smooth"] is smooth
        assert sum(info["points"], []) == pytest.approx(sum(POINTS, []), abs=2e-4)


def test_smooth_works_for_retouch_spots_and_masks():
    sidecar = _sidecar()
    spot = {"type": "polygon", "smooth": True, "points": POINTS, "source_x": 0.1, "source_y": 0.1}
    masks.add_retouch(sidecar, [spot], PLAIN)
    masks.add_mask(sidecar, "exposure", [{"type": "polygon", "smooth": True, "points": POINTS}], PLAIN)
    described = [info for m in masks.list_masks(_reparse(sidecar), PLAIN)["modules"] for info in m["shapes"]]
    assert [i["smooth"] for i in described] == [True, True]


def test_overlay_draws_the_curve_not_the_chords():
    points = [(200.0, 200.0), (800.0, 200.0), (800.0, 800.0), (200.0, 800.0)]
    curve = overlay._smooth_outline(points)
    assert len(curve) == 4 * 16
    for corner in points:                                             # passes through every point
        assert min(math.dist(corner, p) for p in curve) < 1e-9
    # between the corners it bows outward from the chord (Catmull-Rom overshoot at a square's corners)
    assert max(abs(p[1] - 200) for p in curve if 300 < p[0] < 700) > 5

    image = Image.new("RGB", (1000, 1000), (128, 128, 128))
    shape = {"type": "polygon", "points": [[x / 1000, y / 1000] for x, y in points], "smooth": True}
    drawn = overlay.draw_masks(image, [{"module": "exposure", "instance": 0, "shapes": [shape]}])
    straight = overlay.draw_masks(image, [{"module": "exposure", "instance": 0,
                                           "shapes": [{**shape, "smooth": False}]}])
    assert drawn.tobytes() != straight.tobytes()
    ys = [y for y in range(1000) if drawn.getpixel((500, y)) != (128, 128, 128)]
    assert ys and min(ys) < 197                                       # the curve leaves the straight top edge


def test_overlay_labels_extra_instances():
    image = Image.new("RGB", (400, 300), (128, 128, 128))
    shape = {"type": "circle", "x": 0.5, "y": 0.5, "radius": 0.1}
    base = overlay.draw_masks(image, [{"module": "exposure", "instance": 0, "shapes": [shape]}])
    extra = overlay.draw_masks(image, [{"module": "exposure", "instance": 1, "shapes": [shape]}])
    assert base.tobytes() != extra.tobytes()                          # "exposure[1]" is a longer label
