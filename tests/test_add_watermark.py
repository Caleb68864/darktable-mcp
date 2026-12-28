"""Offline tests for add_watermark. The parameter layout was read from darktable 5.6.0's watermark.c
and proven live on a JPEG and a raw: the text appeared at each named position in the colour and
width asked for, rotated and offset as asked, and was gone after switching the module off."""

from __future__ import annotations

import struct

import pytest

from darktable_mcp import headless, masks, server, watermark
from tests.test_masks import _entry
from tests.test_tone_curve import _fake


def _params(name_bytes: int = 64, file: bytes = b"darktable.svg") -> bytes:
    return (struct.pack("<4fif3i", 100.0, 100.0, 0.0, 0.0, 4, 0.0, 0, 3, 0) + file.ljust(name_bytes, b"\0")
            + struct.pack("<512s3f64s", b"", 0.0, 0.0, 0.0, b"DejaVu Sans 10"))


def _sidecar(with_module: bool = True, version: int = 7, params: bytes | None = None) -> masks.Sidecar:
    entries = [_entry(0, "exposure", b"\x00" * 28, 7)]
    if with_module:
        entries.append(_entry(1, "watermark", params or _params(), version))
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


@pytest.fixture(autouse=True)
def _config(tmp_path, monkeypatch):
    monkeypatch.setenv("DARKTABLE_CONFIG_DIR", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize("arguments", [
    {"text": ""}, {"text": "a\nb"}, {"text": 5}, {"text": "x" * 600}, {"position": "upper"}, {"position": 3},
    {"size_percent": 0}, {"opacity": 150}, {"color": "nope"}, {"offset": [3, 0]}, {"offset": 0.1},
    {"rotation": 500}, {"file": "nope.svg"}, {"shadow": "yes"}, {"font": ""},
])
def test_bad_settings_are_refused(arguments):
    with pytest.raises(ValueError):
        watermark.clean(**arguments)


def test_cleaning():
    settings = watermark.clean(text="© 2026 Jane", position="Bottom-Right", font="DejaVu Serif Bold", color="white")
    assert settings == {"text": "© 2026 Jane", "alignment": 8, "font": "DejaVu Serif Bold 10", "color": (1.0, 1.0, 1.0)}
    assert watermark.clean(position="center")["alignment"] == 4 and watermark.clean(position="top centre")["alignment"] == 1
    assert watermark.clean(font="Arial 12")["font"] == "Arial 12"
    assert watermark.clean() == {}


def test_own_marker_files_are_offered(_config):
    assert watermark.available_files()[-1] == "simple-text.svg"
    (_config / "watermarks").mkdir()
    (_config / "watermarks" / "logo.png").write_bytes(b"x")
    (_config / "watermarks" / "readme.txt").write_bytes(b"x")
    assert watermark.available_files()[0] == "logo.png" and "readme.txt" not in watermark.available_files()
    assert watermark.clean(file="logo.png") == {"file": "logo.png"}


@pytest.mark.parametrize("name_bytes", [64, 256])
def test_reading_and_writing(name_bytes):
    assert watermark.read(_sidecar(with_module=False))["enabled"] is False
    sidecar = _sidecar(params=_params(name_bytes))
    default = watermark.read(sidecar)
    assert default["file"] == "darktable.svg" and default["position"] == "centre" and default["font"] == "DejaVu Sans 10"
    result = watermark.write(sidecar, watermark.clean(text="© Jane", position="bottom right", size_percent=15,
                                                      color="white", opacity=50))
    assert result["text"] == "© Jane" and result["file"] == "simple-text.svg" and result["position"] == "bottom right"
    assert result["offset"] == [-0.02, -0.02] and result["size_percent"] == 15.0 and result["opacity"] == 50.0
    item = masks.Sidecar.parse(sidecar.to_text()).latest("watermark")
    assert item.enabled and item.num == result["history_item"] == 2 and len(item.params) == len(_params(name_bytes))
    again = watermark.write(sidecar, watermark.clean(position="top left", shadow=True))
    assert again["offset"] == [0.02, 0.02] and again["file"] == "simple-text-shadow.svg" and again["text"] == "© Jane"
    assert again["color"] == [255, 255, 255] and again["size_percent"] == 15.0
    moved = watermark.write(sidecar, watermark.clean(position="centre", offset=[0.1, -0.2], rotation=-30))
    assert moved["offset"] == [0.1, -0.2] and moved["rotation"] == -30.0
    logo = watermark.write(sidecar, watermark.clean(file="promo.svg", shadow=True))
    assert logo["file"] == "promo.svg"                                   # shadow only applies to the text markers
    assert watermark.write(sidecar, watermark.clean(text="again"))["file"] == "simple-text.svg"


def test_writing_needs_a_known_version_and_the_module_in_the_edit():
    with pytest.raises(masks.MaskError) as caught:
        watermark.write(_sidecar(with_module=False), {"scale": 10.0})
    assert caught.value.code == "not_in_edit"
    for sidecar in (_sidecar(version=6), _sidecar(params=b"\x00" * 700)):
        with pytest.raises(masks.MaskError) as caught:
            watermark.write(sidecar, {"scale": 10.0})
        assert caught.value.code == "unsupported_module_version"


def test_tool_reads_writes_and_refuses(monkeypatch):
    calls = _fake(monkeypatch, _sidecar())
    assert server.add_watermark()["result"]["file"] == "darktable.svg" and calls == [("sidecar", False)]
    del calls[:]
    reply = server.add_watermark(text="© Jane", position="bottom left")
    assert reply["ok"] and reply["result"]["position"] == "bottom left"
    assert calls == [("set_module_op", "watermark", True), ("sidecar", True)]
    del calls[:]
    assert server.add_watermark(position="upper")["error"] == "bad_setting" and calls == []


def test_tool_stops_when_darktable_refuses_the_module(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: {"error": "no image open in the darkroom"})
    monkeypatch.setattr(server, "_sidecar_edit", lambda *a, **k: pytest.fail("edited"))
    assert server.add_watermark(text="x")["ok"] is False


def test_settings_a_marker_file_does_not_use_are_named(_config):
    folder = _config / "watermarks"
    folder.mkdir()
    (folder / "logo.png").write_bytes(b"x")
    (folder / "plain.svg").write_text("<svg><rect/></svg>", encoding="utf-8")
    (folder / "words.svg").write_text('<svg><text fill="$(WATERMARK_COLOR)">$(WATERMARK_TEXT)</text></svg>', encoding="utf-8")
    assert watermark.unused("logo.png", {"text": "a", "color": (1, 1, 1), "opacity": 50}) == ["text", "color"]
    assert watermark.unused("logo.png", {"opacity": 50}) == []
    assert watermark.unused("plain.svg", {"text": "a", "font": "x"}) == ["text", "font"]
    assert watermark.unused("words.svg", {"text": "a", "color": (1, 1, 1), "font": "x"}) == ["font"]
    assert watermark.unused("darktable.svg", {"text": "a"}) == []              # not ours to look into
    result = watermark.write(_sidecar(), watermark.clean(file="logo.png", color="#ff0000", size_percent=20))
    assert result["file"] == "logo.png" and "does not use color" in result["note"] and ".png is drawn as it is" in result["note"]
    assert "note" not in watermark.write(_sidecar(), watermark.clean(file="logo.png", size_percent=20))
    assert "note" not in watermark.write(_sidecar(), watermark.clean(text="hello", color="#ff0000"))
    assert "WATERMARK_COLOR" in watermark.write(_sidecar(), watermark.clean(file="plain.svg", color="#ff0000"))["note"]


def test_separate_renders_get_the_users_own_marker_files(_config, tmp_path, monkeypatch):
    seen = {}

    class Done:
        returncode, stdout, stderr = 0, "", ""

    def run(cmd, **_kwargs):
        folder = headless.Path(cmd[cmd.index("--configdir") + 1]) / "watermarks"
        seen["files"] = sorted(p.name for p in folder.iterdir()) if folder.is_dir() else None
        return Done()

    photo = tmp_path / "p.jpg"
    photo.write_bytes(b"x")
    (tmp_path / "p.jpg.xmp").write_text("<x/>", encoding="utf-8")
    monkeypatch.setattr(headless, "find_cli", lambda: "darktable-cli")
    monkeypatch.setattr(headless.subprocess, "run", run)
    headless.render(photo, tmp_path / "out.jpg")
    assert seen["files"] is None                                   # no folder of own files: nothing to copy
    (_config / "watermarks").mkdir()
    (_config / "watermarks" / "logo.png").write_bytes(b"x")
    headless.render(photo, tmp_path / "out2.jpg")
    assert seen["files"] == ["logo.png"]
    headless.render(photo, tmp_path / "out3.jpg", apply_xmp=False)
    assert seen["files"] is None                                   # the unedited picture has no watermark
