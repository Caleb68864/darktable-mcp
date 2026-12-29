"""Offline tests for demosaic. The parameter layout was read from darktable 5.6.0's demosaic.c and
proven live on a Bayer raw: every method gave a different full-size export, and RCD the default one."""

from __future__ import annotations

import struct

import pytest

from darktable_mcp import demosaic, masks, server
from tests.test_masks import _entry, _xmp
from tests.test_tone_curve import _fake

FORMAT = "<ifiiiffffifi"


def _params(method: int = 5, smoothing: int = 2) -> bytes:
    return struct.pack(FORMAT, 1, 0.0, smoothing, method, 1, 0.2, 0.0, 0.4, 0.0, 8, 0.0, 0)


def _sidecar(params: bytes | None = _params(), version: int = 6) -> masks.Sidecar:
    entries = [_entry(0, "exposure", b"\x00" * 28, 7)]
    if params is not None:
        entries.append(_entry(1, "demosaic", params, version))
    return masks.Sidecar.parse(_xmp(entries))


def _stored(sidecar: masks.Sidecar) -> tuple:
    return struct.unpack(FORMAT, sidecar.latest("demosaic").params)


def test_layout_is_48_bytes():
    assert demosaic._PARAMS.size == 48


def test_reading():
    assert "note" in demosaic.read(_sidecar(None))
    result = demosaic.read(_sidecar())
    assert result["method"] == "RCD" and result["sensor"] == "Bayer" and "AMaZE" in result["methods"]
    assert "lmmse_refine" not in result and "dual_threshold" not in result
    assert demosaic.read(_sidecar(_params(6)))["lmmse_refine"] == "median"
    assert demosaic.read(_sidecar(_params(2048 | 1)))["dual_threshold"] == 0.2
    xtrans = demosaic.read(_sidecar(_params(1024 | 1)))
    assert xtrans["method"] == "Markesteijn 1-pass" and xtrans["sensor"] == "X-Trans"
    assert "RCD" not in xtrans["methods"]
    assert demosaic.read(_sidecar(_params(7)))["sensor"] == "monochrome"


@pytest.mark.parametrize("name, number", [("PPG", 0), ("amaze", 1), ("VNG4", 2), ("RCD", 5), ("lmmse", 6),
                                          ("RCD (dual)", 2053), ("AMaZE (dual)", 2049),
                                          ("passthrough (monochrome)", 3)])
def test_writing_a_bayer_method_keeps_the_other_settings(name, number):
    sidecar = _sidecar()
    result = demosaic.write(sidecar, name)
    values = _stored(sidecar)
    assert values[3] == number and result["method"].lower() == name.lower() and result["history_item"] == 2
    assert values[:3] == (1, 0.0, 2) and values[4:] == pytest.approx(_stored(_sidecar())[4:])


@pytest.mark.parametrize("name, number", [("VNG", 1024), ("Markesteijn 3-pass", 1026),
                                          ("frequency domain chroma", 1028), ("Markesteijn 3-pass (dual)", 3074),
                                          ("passthrough (monochrome)", 1027)])
def test_writing_an_xtrans_method(name, number):
    sidecar = _sidecar(_params(1024 | 1))
    assert demosaic.write(sidecar, name)["method"] == name and _stored(sidecar)[3] == number


def test_dependent_settings():
    sidecar = _sidecar()
    result = demosaic.write(sidecar, "LMMSE", lmmse_refine="3x median")
    assert result["lmmse_refine"] == "3x median" and _stored(sidecar)[4] == 2
    assert demosaic.write(sidecar, lmmse_refine="basic")["method"] == "LMMSE" and _stored(sidecar)[4] == 0
    result = demosaic.write(sidecar, "RCD (dual)", dual_threshold=0.5)
    assert result["dual_threshold"] == 0.5 and _stored(sidecar)[5] == 0.5
    assert demosaic.write(sidecar, dual_threshold=0)["dual_threshold"] == 0.0


@pytest.mark.parametrize("sidecar, kwargs, code", [
    (_sidecar(), {"method": "Markesteijn 3-pass"}, "bad_method"),
    (_sidecar(_params(1025)), {"method": "RCD"}, "bad_method"),
    (_sidecar(), {"method": "best"}, "bad_method"),
    (_sidecar(), {"method": 5}, "bad_method"),
    (_sidecar(), {"lmmse_refine": "basic"}, "bad_arguments"),
    (_sidecar(), {"dual_threshold": 0.3}, "bad_arguments"),
    (_sidecar(), {"method": "LMMSE", "lmmse_refine": "x"}, "bad_lmmse_refine"),
    (_sidecar(), {"method": "RCD (dual)", "dual_threshold": 2}, "bad_dual_threshold"),
    (_sidecar(), {"method": "RCD (dual)", "dual_threshold": True}, "bad_dual_threshold"),
    (_sidecar(_params(7)), {"method": "RCD"}, "not_applicable"),
    (_sidecar(None), {"method": "RCD"}, "not_in_edit"),
    (_sidecar(version=5), {"method": "RCD"}, "unsupported_module_version"),
    (_sidecar(b"\x00" * 40), {"method": "RCD"}, "unsupported_module_version"),
])
def test_refusals_change_nothing(sidecar, kwargs, code):
    before = sidecar.to_text()
    with pytest.raises(masks.MaskError) as caught:
        demosaic.write(sidecar, **kwargs)
    assert caught.value.code == code and sidecar.to_text() == before


def test_the_other_sensors_method_is_explained():
    with pytest.raises(masks.MaskError) as caught:
        demosaic.write(_sidecar(), "markesteijn 1-pass")
    assert "Bayer" in str(caught.value) and "RCD" in str(caught.value)


def test_tool_reads_and_writes(monkeypatch):
    calls = _fake(monkeypatch, _sidecar())
    assert server.demosaic()["result"]["method"] == "RCD"
    assert calls == [("sidecar", False)]
    del calls[:]
    reply = server.demosaic(method="AMaZE")
    assert reply["ok"] and reply["result"]["method"] == "AMaZE"
    assert calls == [("set_module_op", "demosaic", True), ("sidecar", True)]


def test_tool_stops_when_darktable_refuses_the_module(monkeypatch):
    calls = _fake(monkeypatch, _sidecar())
    monkeypatch.setattr(server, "_guard", lambda run: {"ok": False, "error": "darktable_error", "message": "not raw"})
    assert server.demosaic(method="VNG4")["error"] == "darktable_error" and calls == []
