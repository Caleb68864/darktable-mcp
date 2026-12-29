"""Offline tests for rgb_curve. The parameter layout was read from darktable 5.6.0's rgbcurve.c and
proven live: on a grey-step chart a blue node landed on its output within 0.1, a red one where the
Rec.2020 -> sRGB maths puts it (about 1.5 times the move), and on a raw the curve only matched the
picture as seen once the module was placed after the tone mapper (before it, a move of 8 doubled red)."""

from __future__ import annotations

import struct

import pytest

from darktable_mcp import curves, masks, server
from tests.test_masks import _entry
from tests.test_tone_curve import _fake


def _params(mode: int = 0, compensate: int = 0, red: list[tuple[float, float]] | None = None) -> bytes:
    values = [0.0] * 120
    counts = []
    for channel in range(3):
        nodes = red if (channel == 0 and red) else [(0.0, 0.0), (1.0, 1.0)]
        for k, (x, y) in enumerate(nodes):
            values[40 * channel + 2 * k], values[40 * channel + 2 * k + 1] = x, y
        counts.append(len(nodes))
    return struct.pack("<120f3i3i3i", *values, *counts, 2, 2, 2, mode, compensate, 1)


def _sidecar(with_curve: bool = True, enabled: bool = True, version: int = 1, params: bytes | None = None
             ) -> masks.Sidecar:
    entries = [_entry(0, "exposure", b"\x00" * 28, 7)]
    if with_curve:
        entry = _entry(1, "rgbcurve", params or _params(), version)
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


STRAIGHT = [[0.0, 0.0], [100.0, 100.0]]


def test_layout_is_516_bytes():
    assert curves._RGB_PARAMS.size == 516 == len(_params())


def test_reading_an_unused_or_default_curve():
    unused = curves.read_rgb_curve(_sidecar(with_curve=False))
    assert unused["is_straight"] and unused["enabled"] is False and unused["blue"] == STRAIGHT
    default = curves.read_rgb_curve(_sidecar())
    assert default["red"] == default["green"] == default["blue"] == STRAIGHT and default["is_straight"]
    assert default["mode"] == "RGB, linked channels" and "linked mode" in default["note"]
    assert curves.read_rgb_curve(_sidecar(enabled=False))["enabled"] is False


def test_writing_changes_only_the_channels_given():
    sidecar = _sidecar(enabled=False)
    result = curves.write_rgb_curve(sidecar, {"blue": curves.clean_points([[25, 30]])}, "cubic")
    assert result["blue"] == [[0.0, 0.0], [25.0, 30.0], [100.0, 100.0]] and result["changed"] == ["blue"]
    assert result["red"] == result["green"] == STRAIGHT and "note" not in result
    assert result["mode"] == "RGB, independent channels" and result["middle_grey_at_50"] is True
    item = masks.Sidecar.parse(sidecar.to_text()).latest("rgbcurve")
    assert item.enabled and item.num == result["history_item"] == 2 and item.modversion == 1
    values = curves._RGB_PARAMS.unpack(item.params)
    assert values[80:86] == pytest.approx((0, 0, 0.25, 0.30, 1, 1)) and set(values[86:120]) == {0.0}
    assert values[120:] == (2, 2, 3, 2, 2, 0, 1, 1, 1)

    again = curves.write_rgb_curve(sidecar, {"red": curves.clean_points([[75, 80]])})
    assert again["blue"] == result["blue"] and again["red"][1] == [75.0, 80.0] and again["changed"] == ["red"]
    assert again["is_straight"] is False and "note" not in again
    assert curves.read_rgb_curve(sidecar)["red"] == again["red"]
    straight = curves.write_rgb_curve(sidecar, {"red": [(0.0, 0.0), (100.0, 100.0)],
                                                "blue": [(0.0, 0.0), (100.0, 100.0)]})
    assert straight["is_straight"] is True


def test_a_curve_from_another_setup_is_made_straight_and_said_so():
    linked = _sidecar(params=_params(red=[(0.0, 0.0), (0.2, 0.4), (1.0, 1.0)]))
    assert curves.read_rgb_curve(linked)["is_straight"] is False
    result = curves.write_rgb_curve(linked, {"green": curves.clean_points([[50, 46]])})
    assert result["red"] == STRAIGHT and "red curve was made straight" in result["note"]
    kept = _sidecar(params=_params(mode=1, compensate=1, red=[(0.0, 0.0), (0.2, 0.4), (1.0, 1.0)]))
    result = curves.write_rgb_curve(kept, {"green": curves.clean_points([[50, 46]])})
    assert result["red"][1] == [20.0, 40.0] and "note" not in result


def test_writing_needs_a_known_version_and_the_module_in_the_edit():
    with pytest.raises(masks.MaskError) as caught:
        curves.write_rgb_curve(_sidecar(with_curve=False), {"red": [(0.0, 0.0), (100.0, 100.0)]})
    assert caught.value.code == "not_in_edit"
    for sidecar in (_sidecar(version=2), _sidecar(params=b"\x00" * 100)):
        with pytest.raises(masks.MaskError) as caught:
            curves.write_rgb_curve(sidecar, {"red": [(0.0, 0.0), (100.0, 100.0)]})
        assert caught.value.code == "unsupported_module_version"
    with pytest.raises(masks.MaskError):
        curves.write_rgb_curve(_sidecar(), {"red": [(0.0, 0.0), (100.0, 100.0)]}, "wavy")


def test_tool_switches_the_module_on_then_writes(monkeypatch):
    calls = _fake(monkeypatch, _sidecar())
    reply = server.rgb_curve(red=[[75, 79]], blue=[[75, 71]])
    assert reply["ok"] and reply["result"]["changed"] == ["red", "blue"] and "warning" not in reply["result"]
    assert reply["result"]["blue"][1] == [75.0, 71.0]
    assert calls == [("set_module_op", "rgbcurve", True), ("sidecar", True)]


def test_tool_reads_without_changing_anything(monkeypatch):
    calls = _fake(monkeypatch, _sidecar())
    assert server.rgb_curve()["result"]["is_straight"] is True
    assert calls == [("sidecar", False)]


def test_tool_warns_about_a_falling_curve_and_refuses_bad_input(monkeypatch):
    calls = _fake(monkeypatch, _sidecar())
    warning = server.rgb_curve(green=[[30, 60], [70, 40]], red=[[50, 55]])["result"]["warning"]
    assert "green" in warning and "red" not in warning
    del calls[:]
    bad = server.rgb_curve(red=[[50, 55]], blue=[[50, 120]])
    assert bad["error"] == "bad_points" and bad["message"].startswith("blue:")
    assert server.rgb_curve(red=[])["error"] == "bad_points"
    assert server.rgb_curve(red=[[50, 60]], interpolation="wavy")["error"] == "bad_interpolation"
    assert calls == []


def test_tool_stops_when_darktable_refuses_the_module(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: {"error": "no image open in the darkroom"})
    monkeypatch.setattr(server, "_sidecar_edit", lambda *a, **k: pytest.fail("edited"))
    assert server.rgb_curve(red=[[50, 60]])["ok"] is False


def _order(sidecar):
    return [name for name, _number in sidecar.iop_order_list()]


def test_writing_places_the_module_after_the_tone_mapper_once():
    sidecar = _sidecar()
    before = _order(sidecar)
    assert before.index("rgbcurve") < before.index("sigmoid")
    assert curves.read_rgb_curve(sidecar)["position"] == "before the tone mapper"
    result = curves.write_rgb_curve(sidecar, {"red": curves.clean_points([[50, 53]])})
    assert "moved" in result and result["position"] == "after the tone mapper"
    after = _order(masks.Sidecar.parse(sidecar.to_text()))
    place = after.index("rgbcurve")
    assert after[place - 1] == "filmicrgb" and after[place + 1] == "lut3d"
    assert sorted(after) == sorted(before) and [n for n in after if n != "rgbcurve"] == [n for n in before if n != "rgbcurve"]
    again = curves.write_rgb_curve(sidecar, {"red": curves.clean_points([[50, 54]])})
    assert "moved" not in again and _order(sidecar) == after
    assert curves.read_rgb_curve(sidecar)["position"] == "after the tone mapper"


def test_an_unknown_module_order_is_left_alone():
    sidecar = _sidecar()
    sidecar.description.set(masks._DT + "iop_order_version", "2")          # a legacy order without a list
    result = curves.write_rgb_curve(sidecar, {"red": curves.clean_points([[50, 53]])})
    assert result["position"] == "unknown" and "moved" not in result and "position_note" in result


def test_one_curve_for_all_channels_links_them():
    sidecar = _sidecar()
    result = curves.write_rgb_linked(sidecar, curves.clean_points([[25, 20], [75, 82]]), "cubic", "none")
    assert result["mode"] == "RGB, linked channels" and result["preserve_colors"] == "none"
    assert result["all_channels"] == [[0.0, 0.0], [25.0, 20.0], [75.0, 82.0], [100.0, 100.0]]
    assert result["middle_grey_at_50"] is True and result["is_straight"] is False and "replaced" not in result
    values = curves._RGB_PARAMS.unpack(masks.Sidecar.parse(sidecar.to_text()).latest("rgbcurve").params)
    assert values[:8] == pytest.approx((0, 0, 0.25, 0.20, 0.75, 0.82, 1, 1))
    assert values[120:] == (4, 2, 2, 0, 2, 2, 0, 1, 0)
    assert curves.read_rgb_curve(sidecar)["all_channels"] == result["all_channels"]


def test_preserve_colors_alone_keeps_the_linked_curve():
    sidecar = _sidecar()
    first = curves.write_rgb_linked(sidecar, curves.clean_points([[50, 60]]), "cubic")
    assert first["preserve_colors"] == "luminance"                     # what the module had
    second = curves.write_rgb_linked(sidecar, None, preserve_colors="max RGB")
    assert second["all_channels"] == first["all_channels"] and second["preserve_colors"] == "max RGB"
    values = curves._RGB_PARAMS.unpack(masks.Sidecar.parse(sidecar.to_text()).latest("rgbcurve").params)
    assert values[123] == 0 and "replaced" not in second               # the curve keeps its interpolation


def test_linked_and_separate_curves_replace_each_other_and_say_so():
    sidecar = _sidecar()
    curves.write_rgb_curve(sidecar, {"red": curves.clean_points([[75, 79]]), "blue": curves.clean_points([[75, 71]])})
    with pytest.raises(masks.MaskError) as caught:
        curves.write_rgb_linked(sidecar, None, preserve_colors="none")
    assert caught.value.code == "bad_arguments"
    linked = curves.write_rgb_linked(sidecar, curves.clean_points([[50, 55]]))
    assert "red and blue" in linked["replaced"] and linked["green"] == linked["blue"] == STRAIGHT
    back = curves.write_rgb_curve(sidecar, {"green": curves.clean_points([[50, 46]])})
    assert back["mode"] == "RGB, independent channels" and back["red"] == STRAIGHT and "red" in back["note"]
    with pytest.raises(masks.MaskError) as caught:
        curves.write_rgb_linked(_sidecar(), [(0.0, 0.0), (100.0, 100.0)], preserve_colors="bright")
    assert caught.value.code == "bad_preserve_colors"


def test_tool_takes_one_curve_for_all_and_refuses_mixing(monkeypatch):
    calls = _fake(monkeypatch, _sidecar())
    reply = server.rgb_curve(all_channels=[[25, 20], [75, 82]], preserve_colors="luminance")
    assert reply["ok"] and reply["result"]["all_channels"][1] == [25.0, 20.0] and "warning" not in reply["result"]
    assert calls == [("set_module_op", "rgbcurve", True), ("sidecar", True)]
    del calls[:]
    assert server.rgb_curve(all_channels=[[50, 60]], red=[[50, 55]])["error"] == "bad_arguments"
    assert server.rgb_curve(red=[[50, 55]], preserve_colors="none")["error"] == "bad_arguments"
    assert server.rgb_curve(all_channels=[[50, 120]])["error"] == "bad_points"
    assert server.rgb_curve(all_channels=[[50, 60]], preserve_colors="bright")["error"] == "bad_preserve_colors"
    assert server.rgb_curve(all_channels=[[50, 60]], interpolation="wavy")["error"] == "bad_interpolation"
    assert calls == []
    assert "inverts" in server.rgb_curve(all_channels=[[30, 60], [70, 40]])["result"]["warning"]
