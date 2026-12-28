"""Offline tests for color_zones. The parameter layout was read from darktable 5.6.0's colorzones.c
and proven live on a chart of 12 hues, 6 greys and 6 chroma steps: a point on blue changed only the
blue patch, a wider one its neighbours too, greys never moved, and selections by lightness and by
chroma hit the dark and the vivid patches."""

from __future__ import annotations

import struct

import pytest

from darktable_mcp import masks, server, zones
from tests.test_masks import _entry
from tests.test_tone_curve import _fake

FMT = "<i120f3i3if2i"


def _params(channel: int = 2, strength: float = 0.0, splines: int = 1, mode: int = 0, hue_nodes=None) -> bytes:
    nodes = [0.0] * 120
    for curve in range(3):
        pairs = [(0.25, 0.5), (0.75, 0.5)]
        if curve == 2 and hue_nodes:
            pairs = hue_nodes
        for k, (x, y) in enumerate(pairs):
            nodes[curve * 40 + 2 * k], nodes[curve * 40 + 2 * k + 1] = x, y
    counts = [2, 2, len(hue_nodes) if hue_nodes else 2]
    return struct.pack(FMT, channel, *nodes, *counts, 1, 1, 1, strength, mode, splines)


def _sidecar(with_module: bool = True, version: int = 5, params: bytes | None = None) -> masks.Sidecar:
    entries = [_entry(0, "exposure", b"\x00" * 28, 7)]
    if with_module:
        entries.append(_entry(1, "colorzones", params or _params(), version))
    text = f'''<?xml version="1.0" encoding="UTF-8"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="XMP Core 4.4.0-Exiv2">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/"
    xmlns:darktable="http://darktable.sf.net/" darktable:xmp_version="5"
    darktable:history_end="{len(entries)}" darktable:iop_order_version="4">
   <darktable:masks_history><rdf:Seq/></darktable:masks_history>
   <darktable:history><rdf:Seq>{"".join(entries)}</rdf:Seq></darktable:history>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>'''
    return masks.Sidecar.parse(text)


def _stored(sidecar: masks.Sidecar) -> tuple:
    return struct.unpack(FMT, sidecar.latest("colorzones").params)


def test_layout_is_520_bytes():
    assert zones._PARAMS.size == 520 == len(_params())


def test_the_hue_scale_runs_once_around_and_back():
    positions = [zones.hue_param(degree) for degree in range(0, 360, 15)]
    turns = sum((b - a) % 1.0 for a, b in zip(positions, positions[1:] + positions[:1]))
    assert turns == pytest.approx(1.0)
    for degree in (0, 30, 120, 215, 240, 359.5):
        assert zones.hue_degrees(zones.hue_param(degree)) == pytest.approx(degree, abs=0.05)
    assert 0.07 < zones.hue_param(0) < 0.10 and 0.36 < zones.hue_param(120) < 0.40      # Lab hue of red, of green


def test_amounts_follow_the_modules_maths():
    assert zones._to_y("saturation", -100) == 0.0 and zones._to_y("saturation", 100) == 1.0
    assert zones._to_y("lightness", 1) == 0.75 and zones._to_y("hue_shift", -90) == 0.25
    for curve, amount in (("saturation", -35.0), ("lightness", 0.7), ("hue_shift", 25.0)):
        assert zones._from_y(curve, zones._to_y(curve, amount)) == pytest.approx(amount)


def test_a_point_gets_a_no_change_node_on_each_side():
    nodes = zones.build_nodes("saturation", "hue", [(240.0, -50.0)], 30.0)
    assert [y for _x, y in nodes] == [0.5, 0.25, 0.5]
    assert nodes[0][0] == pytest.approx(zones.hue_param(210)) and nodes[2][0] == pytest.approx(zones.hue_param(270))
    # near neighbours share the space between them; a point at red wraps around the end of the scale
    close = zones.build_nodes("saturation", "hue", [(0.0, -50.0), (20.0, 30.0)], 30.0)
    assert sorted(y for _x, y in close) == [0.25, 0.5, 0.5, 0.65] and close == sorted(close)
    assert all(0.0 <= x < 1.0 for x, _y in close)
    assert zones.build_nodes("hue_shift", "hue", [], 30.0) == [(0.25, 0.5), (0.75, 0.5)]


def test_lightness_and_chroma_selections_keep_their_ends():
    nodes = zones.build_nodes("lightness", "lightness", [(10.0, 1.0), (95.0, -0.5)], 15.0)
    assert nodes == [pytest.approx(n) for n in [(0.1, 0.75), (0.25, 0.5), (0.8, 0.5), (0.95, 0.375)]]
    middle = zones.build_nodes("saturation", "lightness", [(50.0, 40.0)], 15.0)
    assert [round(x, 2) for x, _y in middle] == [0.0, 0.35, 0.5, 0.65, 1.0]
    smooth = zones.build_nodes("saturation", "chroma", [(64.0, -40.0)], 32.0)
    strong = zones.build_nodes("saturation", "chroma", [(64.0, -40.0)], 32.0, strong=True)
    assert (0.5, 0.3) in [(round(x, 3), round(y, 3)) for x, y in smooth]
    assert (0.354, 0.3) in [(round(x, 3), round(y, 3)) for x, y in strong]
    assert zones.build_nodes("saturation", "chroma", [], 15.0) == [(0.0, 0.5), (1.0, 0.5)]


@pytest.mark.parametrize("curve,select_by,points", [
    ("saturation", "hue", "x"), ("saturation", "hue", [[1]]), ("saturation", "hue", [["sky", 150]]),
    ("saturation", "hue", [["nocolour", 10]]), ("saturation", "lightness", [["red", 5]]),
    ("lightness", "lightness", [[120, 1]]), ("lightness", "hue", [[10, 3]]), ("hue_shift", "hue", [[10, True]]),
    ("saturation", "hue", [[10, 5]] * 7), ("hue_shift", "hue", [[400, 5]])])
def test_bad_points_are_refused(curve, select_by, points):
    with pytest.raises(ValueError):
        zones.clean_points(curve, select_by, points)


def test_names_widths_and_crowded_points():
    assert zones.clean_points("saturation", "hue", [[" Sky ", 30], [360, -10]]) == [(215.0, 30.0), (0.0, -10.0)]
    assert zones.clean_width("hue", None) == 30.0 and zones.clean_width("chroma", 40) == 40.0
    for select_by, width in (("hue", 500), ("hue", 1), ("lightness", 80), ("hue", "wide"), ("hue", True)):
        with pytest.raises(ValueError):
            zones.clean_width(select_by, width)
    with pytest.raises(ValueError):
        zones.build_nodes("hue_shift", "hue", [(10.0, 1.0), (10.5, 2.0)], 30.0)


def test_reading():
    unused = zones.read(_sidecar(with_module=False))
    assert unused["enabled"] is False and unused["saturation"] == [] and unused["select_by"] == "hue"
    flat = zones.read(_sidecar())
    assert flat["lightness"] == flat["saturation"] == flat["hue_shift"] == [] and flat["strong"] is False
    drawn = zones.read(_sidecar(params=_params(strength=100.0, hue_nodes=[(0.2, 0.5), (zones.hue_param(120), 0.55), (0.6, 0.5)])))
    assert drawn["hue_shift"] == [[120.0, 36.0]] and drawn["mix"] == 100.0        # with darktable's mix slider applied


def test_writing_keeps_the_other_curves():
    sidecar = _sidecar(params=_params(hue_nodes=[(0.2, 0.5), (0.4, 0.6), (0.6, 0.5)]))
    result = zones.write(sidecar, "hue", {"saturation": [(240.0, -60.0)]}, 30.0)
    assert result["saturation"] == [[240.0, -60.0]] and result["changed"] == ["saturation"] and "note" not in result
    values = _stored(sidecar)
    assert values[0] == 2 and values[122] == 3 and values[125] == zones.MONOTONE
    assert values[41:47] == pytest.approx((zones.hue_param(210), 0.5, zones.hue_param(240), 0.2, zones.hue_param(270), 0.5))
    assert values[81:87] == pytest.approx((0.2, 0.5, 0.4, 0.6, 0.6, 0.5)) and values[123] == 3      # hue curve kept
    item = masks.Sidecar.parse(sidecar.to_text()).latest("colorzones")
    assert item.enabled and item.num == result["history_item"] == 2
    flat = zones.write(sidecar, "hue", {"saturation": []}, 30.0, strong=True)
    assert flat["saturation"] == [] and flat["strong"] is True and _stored(sidecar)[128] == 1


def test_another_selection_makes_the_kept_curves_flat():
    sidecar = _sidecar(params=_params(hue_nodes=[(0.2, 0.5), (0.4, 0.6), (0.6, 0.5)]))
    result = zones.write(sidecar, "lightness", {"saturation": [(0.0, -80.0)]}, 25.0)
    assert result["select_by"] == "lightness" and result["hue_shift"] == [] and "hue_shift" in result["note"]
    assert result["saturation"] == [[0.0, -80.0]]
    old = _sidecar(params=_params(splines=0, strength=50.0))                       # nothing drawn: nothing to say
    kept = zones.write(old, "hue", {"lightness": [(60.0, -1.0)]}, 30.0)
    assert "note" not in kept and _stored(old)[127] == 0.0 and _stored(old)[129] == zones.SPLINES_V2


def test_writing_needs_a_known_version_and_the_module_in_the_edit():
    with pytest.raises(masks.MaskError) as caught:
        zones.write(_sidecar(with_module=False), "hue", {"saturation": []}, 30.0)
    assert caught.value.code == "not_in_edit"
    for sidecar in (_sidecar(version=4), _sidecar(params=b"\x00" * 100)):
        with pytest.raises(masks.MaskError) as caught:
            zones.write(sidecar, "hue", {"saturation": []}, 30.0)
        assert caught.value.code == "unsupported_module_version"


def test_tool_reads_writes_and_refuses(monkeypatch):
    calls = _fake(monkeypatch, _sidecar())
    assert server.color_zones()["result"]["saturation"] == [] and calls == [("sidecar", False)]
    del calls[:]
    reply = server.color_zones(saturation=[["sky", 30]], lightness=[["sky", -0.4]])
    assert reply["ok"] and reply["result"]["saturation"] == [[215.0, 30.0]] and reply["result"]["lightness"] == [[215.0, -0.4]]
    assert calls == [("set_module_op", "colorzones", True), ("sidecar", True)]
    del calls[:]
    for kwargs, code in (({"select_by": "colour", "saturation": [[1, 1]]}, "bad_select_by"),
                         ({"saturation": [["sky", 150]]}, "bad_points"), ({"saturation": [[10, 5]], "width": 500}, "bad_points"),
                         ({"hue_shift": [[10, 1], [10.5, 2]]}, "bad_points"), ({"saturation": [[10, 5]], "strong": "yes"}, "bad_strong")):
        assert server.color_zones(**kwargs)["error"] == code
    assert calls == []


def test_tool_stops_when_darktable_refuses_the_module(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: {"error": "no image open in the darkroom"})
    monkeypatch.setattr(server, "_sidecar_edit", lambda *a, **k: pytest.fail("edited"))
    assert server.color_zones(saturation=[["red", 10]])["ok"] is False
