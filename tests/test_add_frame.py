"""Offline tests for add_frame. The parameter layout was read from darktable 5.6.0's borders.c and
proven live on a JPEG and a raw: an even red border on all four sides with the photo's shape kept,
a square canvas, the photo moved inside it, a dark line inside a white border, and no frame after
switching the module off."""

from __future__ import annotations

import struct

import pytest

from darktable_mcp import borders, masks, server
from tests.test_masks import _entry
from tests.test_tone_curve import _fake

FMT = "<3ff20siff20sf20sff3fii"


def _params() -> bytes:
    return struct.pack(FMT, 1.0, 1.0, 1.0, -1.0, b"constant border", 0, 0.1, 0.5, b"1/2", 0.5, b"1/2",
                       0.0, 0.5, 0.0, 0.0, 0.0, 1, 0)


def _sidecar(with_module: bool = True, version: int = 4, params: bytes | None = None) -> masks.Sidecar:
    entries = [_entry(0, "exposure", b"\x00" * 28, 7)]
    if with_module:
        entries.append(_entry(1, "borders", params or _params(), version))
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


def test_layout_is_120_bytes():
    assert borders._PARAMS.size == 120 == len(_params())


def test_colours():
    assert borders.clean_color("color", "White") == (1.0, 1.0, 1.0)
    assert borders.clean_color("color", "#ff0080") == pytest.approx((1.0, 0.0, 128 / 255))
    assert borders.clean_color("color", [0, 255, 51]) == pytest.approx((0.0, 1.0, 0.2))
    for bad in ("teal-ish", "#12", "#gggggg", [1, 2], [0, 0, 300], [True, 0, 0], 5, None):
        with pytest.raises(ValueError):
            borders.clean_color("color", bad)


def test_aspects():
    assert borders.clean_aspect("border") == -1.0 and borders.clean_aspect("Image") == 0.0
    assert borders.clean_aspect("1:1") == 1.0 and borders.clean_aspect("3:2") == 1.5
    assert borders.clean_aspect("4:5") == 1.25 and borders.clean_aspect(0.5) == 2.0     # long over short side
    assert borders.clean_aspect("16:9") == pytest.approx(16 / 9) and borders.clean_aspect("2") == 2.0
    for bad in ("5:1", "x", "1:0", 0, -2, True, None, [1, 1], float("nan")):
        with pytest.raises(ValueError):
            borders.clean_aspect(bad)


@pytest.mark.parametrize("arguments", [
    {"size_percent": 80}, {"size_percent": "8"}, {"position": [2, 0]}, {"position": [0.5]}, {"position": 0.5},
    {"line_percent": -1}, {"line_offset": 1.5}, {"line_color": "nope"},
])
def test_bad_settings_are_refused(arguments):
    with pytest.raises(ValueError):
        borders.clean(**arguments)


def test_reading_and_writing_keeps_what_is_not_given():
    assert borders.read(_sidecar(with_module=False))["enabled"] is False
    default = borders.read(_sidecar())
    assert default["size_percent"] == 10.0 and default["color"] == [255, 255, 255] and default["aspect"] == "border"
    sidecar = _sidecar()
    result = borders.write(sidecar, borders.clean(size_percent=6, color="black", aspect="1:1"))
    assert result["size_percent"] == 6.0 and result["color"] == [0, 0, 0] and result["aspect"] == 1.0
    item = masks.Sidecar.parse(sidecar.to_text()).latest("borders")
    values = struct.unpack(FMT, item.params)
    before = struct.unpack(FMT, _params())
    assert item.enabled and item.num == result["history_item"] == 2
    assert values[:4] == (0.0, 0.0, 0.0, 1.0) and values[6] == pytest.approx(0.06) and values[7:] == before[7:]
    again = borders.write(sidecar, borders.clean(position=[0.5, 0.4], line_percent=4, line_color="#808080", line_offset=0.2))
    assert again["size_percent"] == 6.0 and again["color"] == [0, 0, 0] and again["aspect"] == 1.0
    assert again["position"] == [0.5, 0.4] and again["line_percent"] == 4.0 and again["line_color"] == [128, 128, 128]
    assert again["line_offset"] == 0.2
    assert borders.write(sidecar, borders.clean(aspect="image"))["aspect"] == "image"


def test_writing_needs_a_known_version_and_the_module_in_the_edit():
    with pytest.raises(masks.MaskError) as caught:
        borders.write(_sidecar(with_module=False), {"size": 0.1})
    assert caught.value.code == "not_in_edit"
    with pytest.raises(masks.MaskError) as caught:
        borders.write(_sidecar(version=3), {"size": 0.1})
    assert caught.value.code == "unsupported_module_version"


def test_tool_reads_writes_and_refuses(monkeypatch):
    calls = _fake(monkeypatch, _sidecar())
    assert server.add_frame()["result"]["size_percent"] == 10.0 and calls == [("sidecar", False)]
    del calls[:]
    reply = server.add_frame(size_percent=8, color="cream")
    assert reply["ok"] and reply["result"]["color"] == [250, 244, 228]
    assert calls == [("set_module_op", "borders", True), ("sidecar", True)]
    del calls[:]
    assert server.add_frame(aspect="9:1")["error"] == "bad_setting" and calls == []


def test_tool_stops_when_darktable_refuses_the_module(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: {"error": "no image open in the darkroom"})
    monkeypatch.setattr(server, "_sidecar_edit", lambda *a, **k: pytest.fail("edited"))
    assert server.add_frame(size_percent=5)["ok"] is False
