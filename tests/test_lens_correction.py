"""Offline tests for lens_correction. The parameter layout was read from darktable 5.6.0's lens.cc and
proven live on a raw whose lens is not named: nothing was corrected until a lens was chosen through
this tool, after which the picture changed and the choice read back."""

from __future__ import annotations

import struct

import pytest

from darktable_mcp import lens, masks, server
from tests.test_masks import _entry
from tests.test_tone_curve import _fake

FMT = "<3i5fi128s128si2f5fifi3f2f"


def _params(camera: str = "Canon EOS 350D DIGITAL", lens_name: str = "n/a", method: int = 1, flags: int = 7) -> bytes:
    return struct.pack(FMT, method, flags, 0, 1.0, 1.622, 160.0, 4.5, 1000.0, 1, camera.encode(), lens_name.encode(),
                       0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1, 1.0, 0, 0.0, 0.5, 0.5, 0.0, 0.0)


def _sidecar(with_lens: bool = True, version: int = 10, params: bytes | None = None) -> masks.Sidecar:
    entries = [_entry(0, "exposure", b"\x00" * 28, 7)]
    if with_lens:
        entries.append(_entry(1, "lens", params or _params(), version))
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


DATABASE = '''<lensdatabase version="2">
    <mount><name>Canon EF-S</name><compat>Canon EF</compat><compat>M42</compat></mount>
    <mount><name>Sony E</name></mount>
    <camera><maker>Canon</maker><model>Canon EOS 350D DIGITAL</model><model lang="en">EOS 350D</model>
        <mount>Canon EF-S</mount><cropfactor>1.622</cropfactor></camera>
    <lens><maker>Canon</maker><model>Canon EF-S 18-55mm f/3.5-5.6</model><mount>Canon EF-S</mount></lens>
    <lens><maker>Canon</maker><model>Canon EF 50mm f/1.8 II</model><mount>Canon EF</mount></lens>
    <lens><maker>Sony</maker><model>E PZ 16-50mm f/3.5-5.6 OSS</model><mount>Sony E</mount></lens>
    <lens><maker>Pentacon</maker><model>Pentacon 50mm f/1.8</model><model lang="en">Pentacon auto 50</model>
        <mount>M42</mount></lens>
</lensdatabase>'''


@pytest.fixture
def data(tmp_path, monkeypatch):
    (tmp_path / "slr.xml").write_text(DATABASE, encoding="utf-8")
    (tmp_path / "broken.xml").write_text("<lensdatabase><lens>", encoding="utf-8")
    monkeypatch.setenv("DARKTABLE_LENSFUN_DIR", str(tmp_path))
    lens._load.cache_clear()
    yield lens.database()
    lens._load.cache_clear()


def test_layout_is_356_bytes():
    assert lens._PARAMS.size == 356 == len(_params())


def test_database_is_read_and_a_broken_file_skipped(data):
    assert len(data["lenses"]) == 4 and len(data["cameras"]) == 1
    assert data["mounts"]["Canon EF-S"] == {"Canon EF", "M42"}


def test_no_database(tmp_path, monkeypatch):
    monkeypatch.setenv("DARKTABLE_LENSFUN_DIR", str(tmp_path / "missing"))
    assert lens.database() is None
    assert "not found" in lens.read(_sidecar(), None)["database"]


def test_find_puts_lenses_that_fit_the_camera_first(data):
    found = lens.find_lenses(data, "50", "Canon EOS 350D DIGITAL")
    assert [(m["lens"], m["fits_camera"]) for m in found["lenses"]] == [
        ("Canon EF 50mm f/1.8 II", True), ("Pentacon 50mm f/1.8", True), ("E PZ 16-50mm f/3.5-5.6 OSS", False)]
    assert lens.find_lenses(data, "CANON 18-55")["lenses"] == [
        {"lens": "Canon EF-S 18-55mm f/3.5-5.6", "maker": "Canon", "fits_camera": None}]
    assert lens.find_lenses(data, "auto pentacon")["found"] == 1            # the other-language name counts
    assert lens.find_lenses(data, "zzz")["found"] == 0
    assert "note" in lens.find_lenses(data, "f/", limit=2) and "camera_note" in lens.find_lenses(data, "50", "Nope")


def test_reading(data):
    assert lens.read(_sidecar(with_lens=False), data)["enabled"] is False
    state = lens.read(_sidecar(), data)
    assert state["camera"] == "Canon EOS 350D DIGITAL" and state["lens"] == "n/a" and state["focal_length"] == 160.0
    assert state["method"] == "Lensfun database" and state["corrections"] == "all"
    assert state["camera_in_database"] is True and state["lens_in_database"] is False and "advice" in state
    for flags, label in ((4, "only distortion"), (1, "only TCA"), (2, "only vignetting"), (5, "distortion & TCA")):
        assert lens.read(_sidecar(params=_params(flags=flags)), data)["corrections"] == label
    assert "advice" not in lens.read(_sidecar(params=_params(method=2)), data)


def test_choosing_a_lens_and_the_shooting_data(data):
    sidecar = _sidecar(params=_params(method=2, flags=4))
    result = lens.write(sidecar, data, lens="canon ef-s 18-55MM f/3.5-5.6", focal_length=18, aperture=3.5)
    assert result["lens"] == "Canon EF-S 18-55mm f/3.5-5.6" and result["lens_in_database"] and "advice" not in result
    assert result["method"] == "Lensfun database" and result["corrections"] == "only distortion"
    item = masks.Sidecar.parse(sidecar.to_text()).latest("lens")
    values = struct.unpack(FMT, item.params)
    assert item.enabled and item.num == result["history_item"] == 2
    assert values[10].rstrip(b"\0") == b"Canon EF-S 18-55mm f/3.5-5.6" and values[9].rstrip(b"\0") == b"Canon EOS 350D DIGITAL"
    assert values[5:8] == (18.0, 3.5, 1000.0) and values[21] == 1 and values[0] == 1
    again = lens.write(sidecar, data, distance=2.5)
    assert again["lens"] == result["lens"] and again["distance"] == 2.5 and again["focal_length"] == 18.0


@pytest.mark.parametrize("arguments, code", [
    ({"lens": "No Such Lens"}, "unknown_lens"), ({"camera": "Nope"}, "unknown_camera"),
    ({"focal_length": 0}, "bad_value"), ({"aperture": True}, "bad_value"), ({"distance": "far"}, "bad_value"),
])
def test_bad_input_is_refused(data, arguments, code):
    with pytest.raises(masks.MaskError) as caught:
        lens.write(_sidecar(), data, **arguments)
    assert caught.value.code == code


def test_without_a_database_a_name_is_taken_as_given_and_other_versions_refused(data):
    assert lens.write(_sidecar(), None, lens="Some Lens 35mm")["lens"] == "Some Lens 35mm"
    with pytest.raises(masks.MaskError):
        lens.write(_sidecar(), None, lens="x" * 200)
    with pytest.raises(masks.MaskError) as caught:
        lens.write(_sidecar(version=9), data, focal_length=50)
    assert caught.value.code == "unsupported_module_version"
    with pytest.raises(masks.MaskError) as caught:
        lens.write(_sidecar(with_lens=False), data, focal_length=50)
    assert caught.value.code == "not_in_edit"


def test_tool_reads_finds_and_writes(monkeypatch, data):
    calls = _fake(monkeypatch, _sidecar())
    assert server.lens_correction()["result"]["lens"] == "n/a" and calls == [("sidecar", False)]
    del calls[:]
    found = server.lens_correction(find="50")["result"]
    assert found["lenses"][0]["fits_camera"] is True and calls == [("sidecar", False)]     # camera from the photo
    del calls[:]
    reply = server.lens_correction(lens="Canon EF 50mm f/1.8 II", focal_length=50)
    assert reply["ok"] and reply["result"]["lens"] == "Canon EF 50mm f/1.8 II"
    assert calls == [("set_module_op", "lens", True), ("sidecar", True)]


def test_tool_without_a_database_cannot_search(monkeypatch, tmp_path):
    monkeypatch.setenv("DARKTABLE_LENSFUN_DIR", str(tmp_path / "missing"))
    _fake(monkeypatch, _sidecar())
    assert server.lens_correction(find="50")["error"] == "no_lens_database"


def test_set_module_params_accepts_a_list_that_varies(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda name, *a, **k: {"index": 0})
    reply = server.set_module_params("lens", {"correction_method": "only manual vignette", "mode": "distort"})
    assert reply["result"]["applied"] == {"correction_method": "only manual vignette"}
    assert "mode" in reply["result"]["failed"]
