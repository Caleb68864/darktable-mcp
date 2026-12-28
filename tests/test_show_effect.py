"""Offline tests for show_effect: where a module changes the picture."""

from __future__ import annotations

import io
import json

import pytest
from PIL import Image, ImageDraw

from darktable_mcp import effect, masks, server
from tests.test_measure import _on, _raw_sidecar


def _pair(box=(100, 50, 200, 150), lift=60):
    without = Image.new("RGB", (400, 200), (80, 90, 100))
    with_module = without.copy()
    if box:
        ImageDraw.Draw(with_module).rectangle((box[0], box[1], box[2] - 1, box[3] - 1),
                                              fill=(80 + lift, 90 + lift, 100 + lift))
    return with_module, without


def test_numbers_describe_the_changed_rectangle():
    picture, stats = effect.effect_map(*_pair())
    assert stats["changed_pct"] == 12.5 and stats["strongly_changed_pct"] == 12.5
    assert stats["area"] == [0.25, 0.25, 0.5, 0.75]
    assert stats["largest_change"] == pytest.approx(100 * 60 / 255, abs=0.1)
    assert stats["brightness_shift"] == pytest.approx(100 * 60 / 255, abs=0.2)
    assert "finding" not in stats
    parts = {cell["part"]: cell["share_pct"] for cell in stats["where"]}
    assert set(parts) == {"top left", "top centre", "middle left", "centre", "bottom left", "bottom centre"}
    assert sum(parts.values()) == pytest.approx(100, abs=0.5)
    assert picture.size == (400, 200)


def test_picture_is_yellow_where_changed_and_grey_elsewhere():
    picture, _stats = effect.effect_map(*_pair())
    red, green, blue = picture.getpixel((150, 100))
    assert red > 240 and green > 190 and blue < 30
    red, green, blue = picture.getpixel((300, 100))
    assert red == green == blue


def test_tint_follows_the_strength_of_the_change():
    with_module, without = _pair()
    ImageDraw.Draw(with_module).rectangle((300, 50, 349, 149), fill=(100, 110, 120))    # a weaker change
    picture, stats = effect.effect_map(with_module, without)
    strong, weak = picture.getpixel((150, 100)), picture.getpixel((325, 100))
    plain = picture.getpixel((380, 20))
    assert strong[0] > weak[0] > plain[0] and weak[0] > weak[2] and plain[0] == plain[2]
    assert stats["changed_pct"] == pytest.approx(18.75, abs=0.1) and stats["strongly_changed_pct"] == 12.5


def test_darkening_is_a_negative_shift():
    _picture, stats = effect.effect_map(*_pair(lift=-50))
    assert stats["brightness_shift"] < -15


def test_no_change_and_whole_picture_are_named():
    _picture, stats = effect.effect_map(*_pair(box=None))
    assert stats["changed_pct"] == 0.0 and stats["area"] is None and "nothing" in stats["finding"]
    _picture, stats = effect.effect_map(*_pair(box=(0, 0, 400, 200)))
    assert stats["changed_pct"] == 100.0 and "whole picture" in stats["finding"]


def test_noise_below_the_threshold_is_ignored_and_sizes_are_matched():
    with_module, without = _pair(lift=2)
    _picture, stats = effect.effect_map(with_module, without.resize((401, 200)))
    assert stats["changed_pct"] == 0.0


def test_without_module_switches_only_that_instance_off():
    sidecar = _raw_sidecar()
    masks.add_instance(sidecar, "exposure")
    masks.without_module(sidecar, "exposure", 1)
    state = {(item.operation, item.multi_priority): item.enabled for item in sidecar.active_history()}
    assert state[("exposure", 1)] is False and all(on for key, on in state.items() if key != ("exposure", 1))
    with pytest.raises(masks.MaskError) as caught:
        masks.without_module(sidecar, "exposure", 1)
    assert caught.value.code == "module_off"
    with pytest.raises(masks.MaskError) as caught:
        masks.without_module(sidecar, "toneequal")
    assert caught.value.code == "not_in_edit"


def _fake(monkeypatch, tmp_path):
    sidecar = _raw_sidecar()
    path = tmp_path / "photo.CR2.xmp"
    path.write_text(sidecar.to_text(), encoding="utf-8")
    info = {"sidecar": str(path), "path": str(tmp_path), "filename": "photo.CR2", "id": 7}
    with_module, without = _pair()
    seen = []

    def render(photo, size, xmp, what=""):
        on = _on(masks.Sidecar.parse(xmp.read_text(encoding="utf-8")))
        seen.append((size, on))
        return with_module if "exposure" in on else without

    monkeypatch.setattr(server.bridge, "call", lambda name, *a, **k: info)
    monkeypatch.setattr(server, "_render_headless_image", render)
    return seen, path, path.read_text(encoding="utf-8")


def test_tool_returns_numbers_and_a_picture(monkeypatch, tmp_path):
    seen, path, original = _fake(monkeypatch, tmp_path)
    text, image = server.show_effect("Exposure", max_size=800)
    stats = json.loads(text)
    assert stats["module"] == "exposure" and stats["image"] == "photo.CR2" and stats["changed_pct"] == 12.5
    assert Image.open(io.BytesIO(image.data)).size == (400, 200)
    assert sorted(len(on) for _size, on in seen) == [6, 7] and {size for size, _on_ in seen} == {800}
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("args, message", [
    (("toneequal",), "not part"), (("exposure", 3), "not part"), (("no such!",), "not a module"),
    (("exposure", -1), "instance"), (("exposure", 0, "big"), "max_size"),
])
def test_tool_refuses_bad_requests(monkeypatch, tmp_path, args, message):
    _fake(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "_render_headless_image", lambda *a, **k: pytest.fail("rendered"))
    with pytest.raises(ValueError, match=message):
        server.show_effect(*args)
