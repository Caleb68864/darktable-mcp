"""Offline tests for tone_curve. The parameter layout was read from darktable 5.6.0's tonecurve.c and
proven live: on a grey-step chart every curve node landed on its output within 0.1 lightness."""

from __future__ import annotations

import struct

import pytest

from darktable_mcp import curves, masks, server
from tests.test_masks import _entry


def _default_params() -> bytes:
    values = [0.0] * 120
    values[2], values[3] = 1.0, 1.0                                   # L: (0,0) (1,1)
    for base in (40, 80):                                             # a, b: three nodes on the diagonal
        values[base + 2] = values[base + 3] = 0.5
        values[base + 4] = values[base + 5] = 1.0
    return struct.pack("<120f3i3i4i", *values, 2, 3, 3, 2, 2, 2, 3, 0, 1, 1)


def _sidecar(with_curve: bool = True, enabled: bool = True, version: int = 5, params: bytes | None = None
             ) -> masks.Sidecar:
    entries = [_entry(0, "exposure", b"\x00" * 28, 7)]
    if with_curve:
        entry = _entry(1, "tonecurve", params or _default_params(), version)
        entries.append(entry if enabled else entry.replace('darktable:enabled="1"', 'darktable:enabled="0"'))
    text = f'''<?xml version="1.0" encoding="UTF-8"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="XMP Core 4.4.0-Exiv2">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/"
    xmlns:darktable="http://darktable.sf.net/" darktable:xmp_version="5"
    darktable:history_end="{len(entries)}" darktable:iop_order_version="5">
   <darktable:masks_history><rdf:Seq/></darktable:masks_history>
   <darktable:history><rdf:Seq>{"".join(entries)}</rdf:Seq></darktable:history>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>'''
    return masks.Sidecar.parse(text)


def test_layout_is_520_bytes():
    assert curves._PARAMS.size == 520 == len(_default_params())


def test_points_are_sorted_and_the_ends_anchored():
    assert curves.clean_points([[75, 82], [25, 20]]) == [(0.0, 0.0), (25.0, 20.0), (75.0, 82.0), (100.0, 100.0)]
    assert curves.clean_points([[0, 8], [30, 30]]) == [(0.0, 8.0), (30.0, 30.0), (100.0, 100.0)]
    assert curves.clean_points([[0, 0], [100, 90]]) == [(0.0, 0.0), (100.0, 90.0)]
    assert len(curves.clean_points([[k * 5 + 5, k * 5 + 5] for k in range(18)])) == 20


@pytest.mark.parametrize("points", [
    None, [], "x", [[50]], [[50, 60, 70]], [[50, "60"]], [[True, 5]], [[50, 120]], [[-1, 5]],
    [[50, 50], [50.2, 60]], [[0.2, 5]], [[k * 5 + 2, 50] for k in range(19)], [[float("nan"), 5]],
])
def test_bad_points_are_refused(points):
    with pytest.raises(ValueError):
        curves.clean_points(points)


def test_reading_an_unused_or_default_curve():
    unused = curves.read_curve(_sidecar(with_curve=False))
    assert unused["is_straight"] and unused["enabled"] is False and "note" in unused
    default = curves.read_curve(_sidecar())
    assert default["points"] == [[0.0, 0.0], [100.0, 100.0]] and default["is_straight"]
    assert default["color_space"] == "RGB, linked channels" and default["interpolation"] == "smooth"
    assert curves.read_curve(_sidecar(enabled=False))["enabled"] is False


def test_writing_replaces_the_lightness_curve_only():
    sidecar = _sidecar(enabled=False)
    points = curves.clean_points([[25, 20], [75, 82]])
    result = curves.write_curve(sidecar, points, "cubic")
    assert result["points"] == [[0.0, 0.0], [25.0, 20.0], [75.0, 82.0], [100.0, 100.0]]
    assert result["color_space"] == "Lab, linked channels" and result["interpolation"] == "cubic"
    item = masks.Sidecar.parse(sidecar.to_text()).latest("tonecurve")
    assert item.enabled and item.num == result["history_item"] == 2 and item.modversion == 5
    values = curves._PARAMS.unpack(item.params)
    before = curves._PARAMS.unpack(_default_params())
    assert values[:8] == pytest.approx((0, 0, 0.25, 0.20, 0.75, 0.82, 1, 1)) and set(values[8:40]) == {0.0}
    assert values[40:120] == before[40:120]                    # the a and b curves are untouched
    assert values[120:] == (4, 3, 3, 0, 2, 2, 1, 0, 1, 1)
    assert curves.read_curve(sidecar)["points"] == result["points"]


def test_writing_needs_a_known_version_and_the_module_in_the_edit():
    with pytest.raises(masks.MaskError) as caught:
        curves.write_curve(_sidecar(with_curve=False), [(0.0, 0.0), (100.0, 100.0)])
    assert caught.value.code == "not_in_edit"
    for sidecar in (_sidecar(version=4), _sidecar(params=b"\x00" * 100)):
        with pytest.raises(masks.MaskError) as caught:
            curves.write_curve(sidecar, [(0.0, 0.0), (100.0, 100.0)])
        assert caught.value.code == "unsupported_module_version"
    with pytest.raises(masks.MaskError):
        curves.write_curve(_sidecar(), [(0.0, 0.0), (100.0, 100.0)], "wavy")


def _fake(monkeypatch, sidecar):
    calls = []

    def call(name, *args, **kwargs):
        calls.append((name, *args))
        return {"enabled": True}

    def edit(run, write=True):
        calls.append(("sidecar", write))
        return {"ok": True, "result": run(sidecar, None)}

    monkeypatch.setattr(server.bridge, "call", call)
    monkeypatch.setattr(server, "_sidecar_edit", edit)
    return calls


def test_tool_switches_the_module_on_then_writes(monkeypatch):
    calls = _fake(monkeypatch, _sidecar())
    reply = server.tone_curve([[25, 20], [75, 82]])
    assert reply["ok"] and reply["result"]["points"][1] == [25.0, 20.0] and "warning" not in reply["result"]
    assert calls == [("set_module_op", "tonecurve", True), ("sidecar", True)]


def test_tool_reads_without_changing_anything(monkeypatch):
    calls = _fake(monkeypatch, _sidecar())
    assert server.tone_curve()["result"]["is_straight"] is True
    assert calls == [("sidecar", False)]


def test_tool_warns_about_a_falling_curve_and_refuses_bad_input(monkeypatch):
    calls = _fake(monkeypatch, _sidecar())
    assert "inverts" in server.tone_curve([[30, 60], [70, 40]])["result"]["warning"]
    del calls[:]
    assert server.tone_curve([[50, 120]])["error"] == "bad_points"
    assert server.tone_curve([[50, 60]], interpolation="wavy")["error"] == "bad_interpolation"
    assert calls == []


def test_tool_stops_when_darktable_refuses_the_module(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: {"error": "no image open in the darkroom"})
    monkeypatch.setattr(server, "_sidecar_edit", lambda *a, **k: pytest.fail("edited"))
    assert server.tone_curve([[50, 60]])["ok"] is False


def _ab_values(sidecar):
    return curves._PARAMS.unpack(masks.Sidecar.parse(sidecar.to_text()).latest("tonecurve").params)


def test_color_points_use_the_lab_axis_and_anchor_its_ends():
    assert curves.clean_color_points([[0, 6]]) == [(-128.0, -128.0), (0.0, 6.0), (128.0, 128.0)]
    assert curves.clean_color_points([[-128, -100], [128, 100]]) == [(-128.0, -100.0), (128.0, 100.0)]
    for bad in ([[0, 200]], [[-130, 0]], [[0, 0], [0.5, 3]], "x", []):
        with pytest.raises(ValueError):
            curves.clean_color_points(bad)


def test_reading_shows_the_color_curves():
    default = curves.read_curve(_sidecar())
    assert default["a"] == default["b"] == [[-128.0, -128.0], [0.0, 0.0], [128.0, 128.0]]
    assert "color_note" not in default and default["is_straight"]
    unused = curves.read_curve(_sidecar(with_curve=False))
    assert unused["a"] == unused["b"] == [[-128.0, -128.0], [128.0, 128.0]]


def test_a_color_curve_switches_to_independent_channels_and_keeps_the_rest():
    sidecar = _sidecar()
    curves.write_curve(sidecar, curves.clean_points([[25, 20]]))
    result = curves.write_curve(sidecar, None, "cubic", b=curves.clean_color_points([[-40, -40], [0, 0], [40, 55]]))
    assert result["color_space"] == "Lab, independent channels" and "independent" in result["note"]
    assert result["points"] == [[0.0, 0.0], [25.0, 20.0], [100.0, 100.0]]          # lightness kept
    assert result["b"] == [[-128.0, -128.0], [-40.0, -40.0], [0.0, 0.0], [40.0, 55.0], [128.0, 128.0]]
    assert result["a"] == [[-128.0, -128.0], [0.0, 0.0], [128.0, 128.0]] and result["is_straight"] is False
    values = _ab_values(sidecar)
    assert values[80:90] == pytest.approx((0, 0, 88 / 256, 88 / 256, 0.5, 0.5, 168 / 256, 183 / 256, 1, 1))
    assert values[120:127] == (3, 3, 5, 2, 2, 0, 0)       # L keeps "smooth", b takes "cubic", mode independent
    # a later lightness-only call keeps the colour curve and the mode
    later = curves.write_curve(sidecar, curves.clean_points([[50, 60]]))
    assert later["b"] == result["b"] and later["color_space"] == "Lab, independent channels"


def test_straightening_the_color_curves_links_the_channels_again():
    sidecar = _sidecar()
    curves.write_curve(sidecar, None, a=curves.clean_color_points([[0, 5]]))
    result = curves.write_curve(sidecar, None, a=curves.clean_color_points([[-128, -128], [128, 128]]))
    assert result["color_space"] == "Lab, linked channels" and "note" not in result and result["is_straight"]


def test_color_curves_that_were_never_in_effect_are_dropped():
    values = list(curves._PARAMS.unpack(_default_params()))
    values[42], values[43] = 0.5, 0.6                      # a bent a curve, in "RGB, linked channels"
    sidecar = _sidecar(params=curves._PARAMS.pack(*values))
    assert "color_note" in curves.read_curve(sidecar)
    result = curves.write_curve(sidecar, None, b=curves.clean_color_points([[0, 4]]))
    assert "a curve" in result["dropped"] and result["a"] == [[-128.0, -128.0], [128.0, 128.0]]
    assert result["b"][1] == [0.0, 4.0]


def test_tool_takes_color_curves_alone_and_names_the_bad_one(monkeypatch):
    calls = _fake(monkeypatch, _sidecar())
    reply = server.tone_curve(a=[[-40, -52], [0, 0], [40, 52]])
    assert reply["ok"] and reply["result"]["a"][1] == [-40.0, -52.0] and "warning" not in reply["result"]
    assert reply["result"]["points"] == [[0.0, 0.0], [100.0, 100.0]]
    assert calls == [("set_module_op", "tonecurve", True), ("sidecar", True)]
    del calls[:]
    bad = server.tone_curve([[50, 60]], b=[[0, 300]])
    assert bad["error"] == "bad_points" and bad["message"].startswith("b:") and calls == []
    assert "b" in server.tone_curve(b=[[-40, 40], [40, -40]])["result"]["warning"]
