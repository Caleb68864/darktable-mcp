"""Offline tests for channel_mixer. The parameter layout was read from darktable 5.6.0's
channelmixerrgb.c and proven live on a JPEG and a raw: grey weights left no colour at all, an
identity mix changed nothing, and swapping red and blue turned a blue area red."""

from __future__ import annotations

import struct

import pytest

from darktable_mcp import masks, mixer, server
from tests.test_masks import _entry
from tests.test_tone_curve import _fake

FMT = "<24f6i4i4f2i"


def _params(grey=(0.0, 0.0, 0.0), normalize_red: int = 0, red=(1.0, 0.0, 0.0)) -> bytes:
    rows = [*red, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0] + [0.0] * 8 + [*grey, 0.0]
    return struct.pack(FMT, *rows, normalize_red, 0, 0, 0, 0, 1, 3, 2, 5, 3, 0.345, 0.358, 5003.0, 1.0, 1, 2)


def _sidecar(with_module: bool = True, version: int = 3, params: bytes | None = None) -> masks.Sidecar:
    entries = [_entry(0, "exposure", b"\x00" * 28, 7)]
    if with_module:
        entries.append(_entry(1, "channelmixerrgb", params or _params(), version))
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


def test_layout_is_160_bytes():
    assert mixer._PARAMS.size == 160 == len(_params())


@pytest.mark.parametrize("weights", [None, [1, 2], [1, 0, 5], "abc", [True, 0, 0], [0, float("nan"), 1], [1, "0", 0]])
def test_bad_weights_are_refused(weights):
    with pytest.raises(ValueError):
        mixer.clean_weights("red", weights)


def test_grey_weights_must_add_up_to_something():
    with pytest.raises(ValueError):
        mixer.clean_weights("grey", [0.2, -0.3, 0.0])
    assert mixer.clean_weights("grey", [0, 0, 0]) == [0.0, 0.0, 0.0]
    assert mixer.clean_weights("red", [0.2, -0.3, 0.0]) == [0.2, -0.3, 0.0]


def test_reading():
    unused = mixer.read(_sidecar(with_module=False))
    assert unused["enabled"] is False and unused["red"] == [1.0, 0.0, 0.0] and not unused["black_and_white"]
    neutral = mixer.read(_sidecar())
    assert neutral["black_and_white"] is False and neutral["grey"] is None and neutral["colours_mixed"] is False
    grey = mixer.read(_sidecar(params=_params(grey=(1.0, 1.0, 2.0))))
    assert grey["black_and_white"] and grey["grey"] == [0.25, 0.25, 0.5]           # shown as darktable applies them
    scaled = mixer.read(_sidecar(params=_params(normalize_red=1, red=(2.0, 1.0, 1.0))))
    assert scaled["red"] == [0.5, 0.25, 0.25] and scaled["colours_mixed"]


def test_writing_keeps_the_other_rows_and_the_white_balance():
    sidecar = _sidecar(params=_params(normalize_red=1))
    result = mixer.write(sidecar, {"grey": [0.9, 0.3, -0.2]})
    assert result["black_and_white"] and result["grey"] == [0.9, 0.3, -0.2] and result["changed"] == ["grey"]
    item = masks.Sidecar.parse(sidecar.to_text()).latest("channelmixerrgb")
    values = struct.unpack(FMT, item.params)
    before = struct.unpack(FMT, _params(normalize_red=1))
    assert item.enabled and item.num == result["history_item"] == 2
    assert values[20:23] == pytest.approx((0.9, 0.3, -0.2)) and values[:20] == before[:20]
    assert values[24:30] == (1, 0, 0, 0, 0, 1) and values[30:] == before[30:]

    mixed = mixer.write(sidecar, {"red": [0.0, 0.0, 1.0], "blue": [1.0, 0.0, 0.0]})
    assert mixed["red"] == [0.0, 0.0, 1.0] and mixed["green"] == [0.0, 1.0, 0.0] and mixed["colours_mixed"]
    assert mixed["black_and_white"] and "warning" not in mixed
    colour = mixer.write(sidecar, {"grey": [0.0, 0.0, 0.0]})
    assert colour["black_and_white"] is False and colour["grey"] is None
    assert struct.unpack(FMT, sidecar.latest("channelmixerrgb").params)[24] == 0     # a row given is taken as given
    assert "red row" in mixer.write(sidecar, {"red": [1.3, 0.0, 0.0]})["warning"]


def test_colorfulness_and_brightness_rows():
    assert mixer.read(_sidecar(with_module=False))["colorfulness"] == [0.0, 0.0, 0.0]
    sidecar = _sidecar(params=_params(grey=(0.5, 0.5, 0.0)))
    before = struct.unpack(FMT, sidecar.latest("channelmixerrgb").params)
    result = mixer.write(sidecar, {"colorfulness": [0.3, 0.0, -0.2], "brightness": [0.0, 0.2, 0.0]})
    assert result["colorfulness"] == [0.3, 0.0, -0.2] and result["brightness"] == [0.0, 0.2, 0.0]
    assert result["changed"] == ["colorfulness", "brightness"] and "warning" not in result
    values = struct.unpack(FMT, sidecar.latest("channelmixerrgb").params)
    assert values[12:15] == pytest.approx((0.3, 0.0, -0.2)) and values[16:19] == pytest.approx((0.0, 0.2, 0.0))
    assert values[:12] == before[:12] and values[20:24] == before[20:24] and values[30:] == before[30:]
    assert values[27:29] == (0, 0)                                    # taken as given, not averaged out
    assert mixer.read(sidecar)["brightness"] == [0.0, 0.2, 0.0]
    # a photo edited in darktable with "normalize" ticked: shown as darktable applies it
    raw = list(before); raw[12:15] = [0.3, 0.0, 0.0]; raw[27] = 1
    shown = mixer.read(_sidecar(params=struct.pack(FMT, *raw)))["colorfulness"]
    assert shown == [0.2, -0.1, -0.1]


def test_tool_takes_colorfulness_and_brightness(monkeypatch):
    calls = _fake(monkeypatch, _sidecar())
    reply = server.channel_mixer(colorfulness=[0.2, 0.2, 0.2], brightness=[0, 0, -0.2])
    assert reply["ok"] and reply["result"]["changed"] == ["colorfulness", "brightness"]
    assert calls == [("set_module_op", "channelmixerrgb", True), ("sidecar", True)]
    assert server.channel_mixer(brightness=[0, 3, 0])["error"] == "bad_weights"
    assert server.channel_mixer(colorfulness=[1, 2])["message"].startswith("colorfulness")


def test_writing_needs_a_known_version_and_the_module_in_the_edit():
    with pytest.raises(masks.MaskError) as caught:
        mixer.write(_sidecar(with_module=False), {"grey": [1.0, 0.0, 0.0]})
    assert caught.value.code == "not_in_edit"
    for sidecar in (_sidecar(version=2), _sidecar(params=b"\x00" * 100)):
        with pytest.raises(masks.MaskError) as caught:
            mixer.write(sidecar, {"grey": [1.0, 0.0, 0.0]})
        assert caught.value.code == "unsupported_module_version"


def test_tool_reads_writes_and_refuses(monkeypatch):
    calls = _fake(monkeypatch, _sidecar())
    assert server.channel_mixer()["result"]["black_and_white"] is False and calls == [("sidecar", False)]
    del calls[:]
    reply = server.channel_mixer(grey=[0.5, 0.5, 0])
    assert reply["ok"] and reply["result"]["grey"] == [0.5, 0.5, 0.0]
    assert calls == [("set_module_op", "channelmixerrgb", True), ("sidecar", True)]
    del calls[:]
    bad = server.channel_mixer(red=[1, 0, 0], grey=[1, 2])
    assert bad["error"] == "bad_weights" and bad["message"].startswith("grey") and calls == []


def test_tool_stops_when_darktable_refuses_the_module(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: {"error": "no image open in the darkroom"})
    monkeypatch.setattr(server, "_sidecar_edit", lambda *a, **k: pytest.fail("edited"))
    assert server.channel_mixer(grey=[1, 0, 0])["ok"] is False
