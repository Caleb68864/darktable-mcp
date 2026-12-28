"""Offline tests for rgb_levels. The parameter layout was read from darktable 5.6.0's rgblevels.c
and proven live on a JPEG and a raw (see the pull request for the measurements)."""

from __future__ import annotations

import struct

import pytest

from darktable_mcp import levels, masks, server
from tests.test_masks import _entry, _xmp
from tests.test_tone_curve import _fake

DEFAULT = struct.pack("<2i9f", 0, 1, *([0.0, 0.5, 1.0] * 3))


def _sidecar(params: bytes | None = DEFAULT, version: int = 1) -> masks.Sidecar:
    entries = [_entry(0, "exposure", b"\x00" * 28, 7)]
    if params is not None:
        entries.append(_entry(1, "rgblevels", params, version))
    return masks.Sidecar.parse(_xmp(entries))


def _stored(sidecar: masks.Sidecar) -> tuple:
    return struct.unpack("<2i9f", sidecar.latest("rgblevels").params)


def test_layout_is_44_bytes():
    assert levels._PARAMS.size == 44


def test_reading():
    assert levels.read(_sidecar(None))["enabled"] is False
    result = levels.read(_sidecar())
    assert result["mode"] == "linked" and result["all"] == {"black": 0.0, "grey": 0.5, "white": 1.0}
    assert result["preserve_colors"] == "luminance"
    independent = struct.pack("<2i9f", 1, 0, 0.0, 0.5, 1.0, 0.1, 0.4, 0.9, 0.0, 0.5, 0.8)
    result = levels.read(_sidecar(independent))
    assert result["mode"] == "independent" and result["green"] == {"black": 0.1, "grey": 0.4, "white": 0.9}
    assert "all" not in result


def test_grey_keeps_its_place_between_black_and_white():
    assert levels.place((0.0, 0.5, 1.0), 0.1, None, 0.9) == pytest.approx((0.1, 0.5, 0.9))
    assert levels.place((0.0, 0.25, 1.0), None, None, 0.8) == pytest.approx((0.0, 0.2, 0.8))
    assert levels.place((0.0, 0.5, 1.0), None, 0.3, None) == (0.0, 0.3, 1.0)
    assert levels.place((0.2, 0.5, 0.8), 0.4, 0.45, None) == (0.4, 0.45, 0.8)


@pytest.mark.parametrize("black, grey, white", [(0.6, None, 0.6), (0.9, None, 0.5), (None, 0.0, None), (0.2, 0.1, None),
                                                (None, 1.0, None), (-0.1, None, None), (None, None, 1.5),
                                                (True, None, None), ("0.1", None, None)])
def test_bad_points_are_refused(black, grey, white):
    with pytest.raises(masks.MaskError) as caught:
        levels.place((0.0, 0.5, 1.0), black, grey, white)
    assert caught.value.code == "bad_levels"


def test_writing_all_channels():
    sidecar = _sidecar()
    result = levels.write(sidecar, "all", black=0.1, white=0.8, preserve_colors="none")
    assert result["all"] == {"black": 0.1, "grey": 0.45, "white": 0.8} and result["preserve_colors"] == "none"
    stored = _stored(sidecar)
    assert stored[:2] == (0, 0) and stored[2:5] == pytest.approx((0.1, 0.45, 0.8)) and stored[5:8] == stored[2:5]
    assert sidecar.latest("rgblevels").enabled


def test_writing_one_channel_makes_them_independent_and_all_links_them_again():
    sidecar = _sidecar()
    levels.write(sidecar, "all", black=0.1)
    result = levels.write(sidecar, "blue", white=0.9)
    assert result["mode"] == "independent" and result["blue"]["white"] == 0.9
    assert result["red"] == result["green"] == {"black": 0.1, "grey": 0.55, "white": 1.0}      # started from the linked points
    assert result["blue"]["black"] == 0.1
    assert "has no effect" in levels.write(sidecar, "red", grey=0.5, preserve_colors="none")["note"]
    result = levels.write(sidecar, "all", white=0.95)
    assert result["mode"] == "linked" and "replaced" in result["note"]
    stored = _stored(sidecar)
    assert stored[0] == 0 and stored[2:5] == stored[5:8] == stored[8:11]


def test_writing_needs_the_module_a_known_version_and_good_names():
    for sidecar, code in ((_sidecar(None), "not_in_edit"), (_sidecar(version=2), "unsupported_module_version"),
                          (_sidecar(DEFAULT + b"\0\0\0\0"), "unsupported_module_version")):
        with pytest.raises(masks.MaskError) as caught:
            levels.write(sidecar, "all", black=0.1)
        assert caught.value.code == code
    for arguments, code in ((("luma",), "bad_channel"), (("all", None, None, None, "hue"), "bad_preserve_colors")):
        with pytest.raises(masks.MaskError) as caught:
            levels.write(_sidecar(), *arguments)
        assert caught.value.code == code


def test_tool_reads_writes_and_refuses(monkeypatch):
    sidecar = _sidecar()
    calls = _fake(monkeypatch, sidecar)
    assert server.rgb_levels()["result"]["all"]["white"] == 1.0 and calls == [("sidecar", False)]
    assert server.rgb_levels(black=0.05, white=0.9)["result"]["all"]["black"] == 0.05
    assert calls[1][:2] == ("set_module_op", "rgblevels")
    assert server.rgb_levels(channel="green", grey=0.4)["result"]["mode"] == "independent"
    before = len(calls)
    for arguments, code in (({"black": 2}, "bad_levels"), ({"black": 0.1, "channel": "x"}, "bad_channel"),
                            ({"preserve_colors": "x"}, "bad_preserve_colors"), ({"grey": "a"}, "bad_levels")):
        assert server.rgb_levels(**arguments)["error"] == code, arguments
    assert len(calls) == before                                   # refused before darktable was touched


def test_tool_stops_when_darktable_refuses_the_module(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: {"error": "no image open in the darkroom"})
    monkeypatch.setattr(server, "_sidecar_edit", lambda *a, **k: pytest.fail("edited"))
    assert server.rgb_levels(black=0.1)["ok"] is False
