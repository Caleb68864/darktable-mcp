"""Blitz 2026-12-21 hardening: size/count limits, unpaired surrogates, gdbus hint."""

from __future__ import annotations

import pytest
from PIL import Image

from darktable_mcp import bridge, config, headless


def test_render_proofs_rejects_bad_size(tmp_path):
    for size in (0, -5, headless.MAX_EDGE + 1):
        with pytest.raises(ValueError, match="size"):
            headless.render_proofs(tmp_path, tmp_path / "out", size=size)


def test_render_rejects_oversized_max_size(tmp_path):
    raw = tmp_path / "a.raw"
    raw.write_bytes(b"x")
    with pytest.raises(ValueError, match="max_size"):
        headless.render(raw, tmp_path / "o.jpg", max_size=headless.MAX_EDGE + 1)


def test_contact_sheet_caps_image_count(tmp_path):
    paths = [tmp_path / f"{i}.jpg" for i in range(headless.MAX_SHEET_IMAGES + 1)]
    with pytest.raises(ValueError, match="too many images"):
        headless.contact_sheet(paths)


def test_contact_sheet_clamps_columns(tmp_path):
    p = tmp_path / "a.jpg"
    Image.new("RGB", (10, 10), "red").save(p)
    assert headless.contact_sheet([p], columns=10**6)[:2] == b"\xff\xd8"


def test_lua_literal_rejects_lone_surrogate():
    with pytest.raises(ValueError, match="surrogate"):
        bridge._lua_literal("a\ud800b")


def test_missing_gdbus_hint_is_platform_specific(monkeypatch):
    monkeypatch.setattr(config, "_is_windows", lambda: False)
    b = bridge.Bridge(gdbus="/nonexistent/gdbus")
    with pytest.raises(bridge.DarktableError) as info:
        b.raw_lua("return 1")
    assert "libglib2.0-bin" in info.value.hint


def test_render_proofs_and_contact_sheet_expand_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (tmp_path / "raws").mkdir()
    result = headless.render_proofs("~/raws", "~/proofs")
    assert result["total"] == 0 and (tmp_path / "proofs").is_dir()
    Image.new("RGB", (8, 8), "blue").save(tmp_path / "a.jpg")
    assert headless.contact_sheet(["~/a.jpg"])[:2] == b"\xff\xd8"
