"""Offline tests for apply_lut. The parameter layout was read from darktable 5.6.0's lut3d.c and
proven live with generated .cube files: a red/blue swap LUT swapped red and blue on a JPEG and a
raw, and when darktable's own LUT folder was a different one the tool's warning said so."""

from __future__ import annotations

import struct

import pytest
from PIL import Image

from darktable_mcp import headless, luts, masks, server
from tests.test_masks import _entry
from tests.test_tone_curve import _fake

FMT = "<512s3i12288s128s"


CUBE = "TITLE \"t\"\n# note\nLUT_3D_SIZE 2\nDOMAIN_MIN 0.0 0.0 0.0\nDOMAIN_MAX 1.0 1.0 1.0\n" + "0.0 0.5 1.0\n" * 8
THREE_DL = "# note\n3DMESH\nMesh 2 12\n0 341 682 1023\n" + "0 2048 4095\n" * 64 + "\nLUT8\ngamma 1.0\n"


def _params(file: bytes = b"", space: int = 0) -> bytes:
    return struct.pack(FMT, file, space, 0, 0, b"", b"")


def _sidecar(with_module: bool = True, version: int = 3, params: bytes | None = None) -> masks.Sidecar:
    entries = [_entry(0, "exposure", b"\x00" * 28, 7)]
    if with_module:
        entries.append(_entry(1, "lut3d", params or _params(), version))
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


@pytest.fixture
def folder(tmp_path, monkeypatch):
    root = tmp_path / "luts"
    (root / "film").mkdir(parents=True)
    for name in ("identity.cube", "film/Warm Fade.CUBE"):
        (root / name).write_text(CUBE, encoding="utf-8")
    (root / "film/old.3dl").write_text(THREE_DL, encoding="utf-8")
    Image.new("RGB", (8, 8)).save(root / "hald.png")
    for name in ("notes.txt", "packed.gmz"):
        (root / name).write_text("x", encoding="utf-8")
    (tmp_path / "outside.cube").write_text("x", encoding="utf-8")
    monkeypatch.setenv("DARKTABLE_LUT_DIR", str(root))
    return root


def test_layout_is_12940_bytes():
    assert luts._PARAMS.size == 12940 == len(_params())


def test_folder_from_the_environment_or_darktables_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("DARKTABLE_LUT_DIR", "/some/where")
    assert luts.lut_folder() == (luts.Path("/some/where"), "DARKTABLE_LUT_DIR")
    monkeypatch.delenv("DARKTABLE_LUT_DIR")
    monkeypatch.setenv("DARKTABLE_CONFIG_DIR", str(tmp_path))
    assert luts.lut_folder() == (None, "")
    (tmp_path / "darktablerc").write_text("a/b=1\nplugins/darkroom/lut3d/def_path=\n", encoding="utf-8")
    assert luts.lut_folder() == (None, "")
    (tmp_path / "darktablerc").write_text("a/b=1\nplugins/darkroom/lut3d/def_path=/my luts/x\nz=2\n", encoding="utf-8")
    assert luts.lut_folder() == (luts.Path("/my luts/x"), "darktable's preferences")


def test_listing_and_search(folder):
    listing = luts.list_luts(folder)
    assert listing["files"] == ["hald.png", "identity.cube", "film/Warm Fade.CUBE", "film/old.3dl"]
    assert luts.list_luts(folder, "warm FILM")["files"] == ["film/Warm Fade.CUBE"]
    assert luts.list_luts(folder, "zzz")["found"] == 0
    assert "note" in luts.list_luts(folder, limit=2)
    empty = folder.parent / "empty"
    empty.mkdir()
    assert "no .cube" in luts.list_luts(empty)["note"]


def test_resolving_a_file(folder):
    assert luts.resolve(folder, "film/Warm Fade.CUBE") == "film/Warm Fade.CUBE"
    assert luts.resolve(folder, str(folder / "film" / "old.3dl")) == "film/old.3dl"
    assert luts.resolve(folder, " film/../identity.cube ") == "identity.cube"
    for file, code in (("nope.cube", "no_such_lut"), ("notes.txt", "unsupported_lut"), ("packed.gmz", "unsupported_lut"),
                       ("../outside.cube", "outside_lut_folder"), (str(folder.parent / "outside.cube"), "outside_lut_folder")):
        with pytest.raises(masks.MaskError) as caught:
            luts.resolve(folder, file)
        assert caught.value.code == code, file


def test_reading_and_writing():
    assert luts.read(_sidecar(with_module=False)) == {"module": "lut3d", "enabled": False, "file": None}
    assert luts.read(_sidecar())["file"] is None
    sidecar = _sidecar(params=_params(b"old.cube", 2))
    assert luts.read(sidecar)["color_space"] == "gamma Rec709 RGB"
    result = luts.write(sidecar, "film/Warm Fade.cube", "Adobe RGB", "pyramid")
    assert result["file"] == "film/Warm Fade.cube" and result["color_space"] == "Adobe RGB"
    item = masks.Sidecar.parse(sidecar.to_text()).latest("lut3d")
    values = struct.unpack(FMT, item.params)
    assert item.enabled and item.num == result["history_item"] == 2
    assert values[0].rstrip(b"\0") == b"film/Warm Fade.cube" and values[1:4] == (1, 2, 0)
    assert set(values[4]) == {0} and set(values[5]) == {0}
    for arguments, code in ((("a.cube", "xyz"), "bad_color_space"), (("a.cube", "sRGB", "x"), "bad_interpolation")):
        with pytest.raises(masks.MaskError) as caught:
            luts.write(sidecar, *arguments)
        assert caught.value.code == code
    with pytest.raises(masks.MaskError) as caught:
        luts.write(_sidecar(version=2), "a.cube")
    assert caught.value.code == "unsupported_module_version"
    with pytest.raises(masks.MaskError) as caught:
        luts.write(_sidecar(with_module=False), "a.cube")
    assert caught.value.code == "not_in_edit"


def test_tool_without_a_folder_says_how_to_set_it_up(tmp_path, monkeypatch):
    monkeypatch.delenv("DARKTABLE_LUT_DIR", raising=False)
    monkeypatch.setenv("DARKTABLE_CONFIG_DIR", str(tmp_path))
    reply = server.apply_lut()
    assert reply["error"] == "no_lut_folder" and "preferences" in reply["hint"]
    monkeypatch.setenv("DARKTABLE_LUT_DIR", str(tmp_path / "missing"))
    assert "does not exist" in server.apply_lut(file="a.cube")["message"]


def test_tool_lists_applies_and_refuses(folder, monkeypatch):
    calls = _fake(monkeypatch, _sidecar())
    pictures = iter([[10] * 12, [90] * 12])
    monkeypatch.setattr(server, "_picture_fingerprint", lambda: next(pictures))
    listing = server.apply_lut(search="warm")["result"]
    assert listing["files"] == ["film/Warm Fade.CUBE"] and listing["in_use"]["file"] is None
    assert listing["folder_from"] == "DARKTABLE_LUT_DIR" and calls == [("sidecar", False)]
    del calls[:]
    reply = server.apply_lut(file="film/Warm Fade.CUBE")
    assert reply["ok"] and reply["result"]["file"] == "film/Warm Fade.CUBE" and "warning" not in reply["result"]
    assert calls == [("set_module_op", "lut3d", False), ("set_module_op", "lut3d", True), ("sidecar", True)]
    del calls[:]
    assert server.apply_lut(file="nope.cube")["error"] == "no_such_lut"
    assert server.apply_lut(file="identity.cube", color_space="xyz")["error"] == "bad_color_space"
    assert server.apply_lut(file="identity.cube", interpolation="x")["error"] == "bad_interpolation"
    assert calls == []


def test_tool_warns_when_the_picture_did_not_change(folder, monkeypatch):
    _fake(monkeypatch, _sidecar())
    monkeypatch.setattr(server, "_picture_fingerprint", lambda: [10] * 12)
    assert "did not change" in server.apply_lut(file="identity.cube")["result"]["warning"]
    monkeypatch.setattr(server, "_picture_fingerprint", lambda: None)            # the check itself failed
    assert "warning" not in server.apply_lut(file="identity.cube")["result"]


def test_separate_renders_are_told_the_lut_folder(folder, tmp_path, monkeypatch):
    seen = {}

    class Done:
        returncode, stdout, stderr = 0, "", ""

    def run(cmd, **_kwargs):
        seen["cmd"] = cmd
        return Done()

    photo = tmp_path / "p.jpg"
    photo.write_bytes(b"x")
    monkeypatch.setattr(headless, "find_cli", lambda: "darktable-cli")
    monkeypatch.setattr(headless.subprocess, "run", run)
    headless.render(photo, tmp_path / "out.jpg")
    assert seen["cmd"][-2:] == ["--conf", f"plugins/darkroom/lut3d/def_path={folder}"]
    monkeypatch.delenv("DARKTABLE_LUT_DIR")
    monkeypatch.setenv("DARKTABLE_CONFIG_DIR", str(tmp_path / "noconfig"))
    headless.render(photo, tmp_path / "out2.jpg")
    assert not any("lut3d" in part for part in seen["cmd"])


@pytest.mark.parametrize("name, content, reason", [
    ("a.cube", "x", "no LUT_3D_SIZE"),
    ("a.cube", "LUT_1D_SIZE 4\n0 0 0\n", "1D LUT"),
    ("a.cube", "LUT_3D_SIZE 2\n" + "0 0 0\n" * 7, "should have 8 rows"),
    ("a.cube", "LUT_3D_SIZE 2\nDOMAIN_MAX 2 2 2\n" + "0 0 0\n" * 8, "DOMAIN_MAX"),
    ("a.cube", "LUT_3D_SIZE 2\nDOMAIN_MIN -1 0 0\n" + "0 0 0\n" * 8, "DOMAIN_MIN"),
    ("a.cube", "LUT_3D_SIZE 300\n", "limit of 256"),
    ("a.3dl", "0 512 1023\n1 2 3\n", "no line of input steps"),
    ("a.3dl", "0 20 40 60\n" + "1 2 3\n" * 64, "too low"),
    ("a.3dl", "0 341 682 1023\n" + "1 2 3\n" * 65, "should have 64 rows"),
    ("a.png", b"not an image", ""),
])
def test_files_darktable_would_reject_are_refused_with_the_reason(folder, name, content, reason):
    if isinstance(content, bytes):
        (folder / name).write_bytes(content)
    else:
        (folder / name).write_text(content, encoding="utf-8")
    assert reason in luts.unreadable(folder / name)
    with pytest.raises(masks.MaskError) as caught:
        luts.resolve(folder, name)
    assert caught.value.code == "unsupported_lut" and "darktable cannot read" in str(caught.value)


def test_hald_images_must_be_square_with_a_cube_side(folder):
    for size, fine in (((64, 64), True), ((512, 512), True), ((50, 30), False), ((64, 32), False), ((100, 100), False)):
        Image.new("RGB", size).save(folder / "h.png")
        assert (luts.unreadable(folder / "h.png") is None) == fine, size
    assert "50x30" not in (luts.unreadable(folder / "h.png") or "") and "100x100" in luts.unreadable(folder / "h.png")


def test_good_files_pass(folder):
    for name in ("identity.cube", "film/old.3dl", "hald.png"):
        assert luts.unreadable(folder / name) is None, name
