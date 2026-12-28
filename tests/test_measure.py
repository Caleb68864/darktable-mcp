"""measure_photo: tone statistics and colour readings in parametric-mask units."""

from __future__ import annotations

import io

import pytest
from PIL import Image, ImageDraw

from darktable_mcp import masks, measure, server


def _picture():
    image = Image.new("RGB", (400, 200), (128, 128, 128))
    draw = ImageDraw.Draw(image)
    draw.rectangle([0, 0, 99, 199], fill=(0, 0, 0))
    draw.rectangle([300, 0, 399, 199], fill=(255, 255, 255))
    draw.rectangle([120, 50, 179, 149], fill=(60, 160, 60))
    return image


def test_colour_units_scale():
    assert measure.colour_units((0, 0, 0)) == {"luminance": 0.0, "hue": None, "chroma": 0.0}
    white = measure.colour_units((255, 255, 255))
    assert white["luminance"] == 100.0 and white["hue"] is None
    grey = measure.colour_units((117, 117, 117))
    assert grey["luminance"] == pytest.approx(45.9, abs=0.1) and grey["chroma"] < 1
    assert measure.colour_units((300, -5, 0)) == measure.colour_units((255, 0, 0))


@pytest.mark.parametrize("degrees", range(0, 360, 30))
def test_hue_matches_the_parametric_mask_scale(degrees):
    # A reading must come back as the wheel angle add_parametric_mask would be given for that colour.
    rgb = [255 * c for c in masks._wheel_rgb(float(degrees))]
    hue = measure.colour_units(rgb)["hue"]
    assert abs(((hue - degrees + 180) % 360) - 180) < 1.0


def test_luminance_matches_the_parametric_mask_scale():
    to_param = masks._luminance_param(masks.CS_RGB_SCENE)
    for level in (20, 90, 128, 200):
        reading = measure.colour_units((level, level, level))["luminance"]
        assert to_param(reading) == pytest.approx(masks._srgb_decode(level / 255), rel=0.01)


def test_overall_statistics():
    result = measure.measure(_picture(), [], [])
    overall = result["overall"]
    assert overall["clipped_highlights_pct"] == pytest.approx(25, abs=1.5)
    assert overall["clipped_shadows_pct"] == pytest.approx(25, abs=1.5)
    assert overall["luminance"]["p1"] == 0.0 and overall["luminance"]["p99"] == 100.0
    assert overall["luminance"]["p50"] == pytest.approx(50.2, abs=0.5)
    assert sum(overall["histogram_pct"]) == pytest.approx(100, abs=0.6)
    assert overall["histogram_pct"][0] == pytest.approx(25, abs=1.5)
    assert any("highlights are clipped" in note for note in result["assessment"])
    assert any("crushed" in note for note in result["assessment"])
    assert "points" not in result and "regions" not in result


def test_points_and_regions():
    result = measure.measure(_picture(), [(0.375, 0.5), (0.6, 0.5)], [(0.3, 0.25, 0.45, 0.75), (0.5, 0.1, 0.7, 0.9)])
    green, grey = result["points"]
    assert green["rgb"] == [60, 160, 60] and 110 < green["hue"] < 130 and green["chroma"] > 20
    assert grey["rgb"] == [128, 128, 128] and grey["hue"] is None
    patch, plain = result["regions"]
    assert patch["hue_range"]["centre"] == pytest.approx(green["hue"], abs=1)
    assert patch["luminance"]["p50"] == pytest.approx(green["luminance"], abs=0.5)
    assert "hue_range" not in plain and plain["clipped_highlights_pct"] == 0.0


def test_assessment_is_quiet_for_an_ordinary_picture():
    image = Image.new("RGB", (256, 64))
    image.putdata([(v, v, v) for _ in range(64) for v in (8 + x * 238 // 255 for x in range(256))])
    assert measure.measure(image, [], [])["assessment"] == []


def test_dark_flat_picture_is_described():
    notes = measure.measure(Image.new("RGB", (64, 64), (40, 40, 44)), [], [])["assessment"]
    assert any("dark overall" in n for n in notes) and any("no real highlights" in n for n in notes)


@pytest.mark.parametrize("points,regions", [
    ([[1.5, 0.5]], None), ([[0.5]], None), ("0.5,0.5", None), ([[True, 0.5]], None),
    ([[0.1, 0.1]] * 31, None), (None, [[0.5, 0.5, 0.4, 0.9]]), (None, [[0, 0, 1]]), (None, [[0, 0, 1, 1]] * 13),
])
def test_tool_refuses_bad_requests_before_rendering(monkeypatch, points, regions):
    monkeypatch.setattr(server, "_render_preview", lambda size: pytest.fail("rendered"))
    reply = server.measure_photo(points=points, regions=regions)
    assert reply["ok"] is False and reply["error"] == "bad_request"


def test_tool_measures_the_rendered_preview(monkeypatch):
    buffer = io.BytesIO()
    _picture().save(buffer, format="PNG")
    monkeypatch.setattr(server, "_render_preview", lambda size: buffer.getvalue())
    reply = server.measure_photo(points=[[0.375, 0.5]])
    assert reply["ok"] is True and reply["result"]["points"][0]["rgb"] == [60, 160, 60]
    assert reply["result"]["measured_at"] == {"width": 400, "height": 200}


def test_tool_reports_a_failed_render(monkeypatch):
    def boom(size):
        raise RuntimeError("could not render preview: no image open")
    monkeypatch.setattr(server, "_render_preview", boom)
    reply = server.measure_photo()
    assert reply["ok"] is False and "no image open" in reply["message"]


# ---- as_seen_by: the picture as a module receives it --------------------------------------------

def _raw_sidecar(extra: str = "", order_list: str | None = None) -> masks.Sidecar:
    from tests.test_masks import _entry

    names = ["temperature", "exposure", "channelmixerrgb", "crop", "colorbalancergb", "sigmoid", "colorout"]
    entries = "".join(_entry(number, name, b"\x00" * 4, 1) for number, name in enumerate(names)) + extra
    count = len(names) + extra.count("<rdf:li")
    text = f'''<?xml version="1.0" encoding="UTF-8"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="XMP Core 4.4.0-Exiv2">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/"
    xmlns:darktable="http://darktable.sf.net/" darktable:xmp_version="5"
    darktable:history_end="{count}" darktable:iop_order_version="4"
    {f'darktable:iop_order_list="{order_list}"' if order_list else ""}>
   <darktable:masks_history><rdf:Seq/></darktable:masks_history>
   <darktable:history><rdf:Seq>{entries}</rdf:Seq></darktable:history>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>'''
    return masks.Sidecar.parse(text)


def _on(sidecar: masks.Sidecar) -> set[str]:
    return {item.operation for item in sidecar.active_history() if item.enabled}


def test_input_view_of_exposure_on_a_raw_keeps_framing_and_colour_calibration():
    sidecar = _raw_sidecar()
    view = masks.input_view(sidecar, "exposure")
    assert view == {"switched_off": ["colorbalancergb", "exposure", "sigmoid"]}
    # exposure runs before the input profile on a raw: colour calibration stays, as do crop and output
    assert _on(sidecar) == {"temperature", "channelmixerrgb", "crop", "colorout"}
    assert _on(masks.Sidecar.parse(sidecar.to_text())) == _on(sidecar)       # survives being written out


def test_input_view_of_a_later_module_leaves_earlier_ones_alone():
    sidecar = _raw_sidecar()
    assert masks.input_view(sidecar, "colorbalancergb") == {"switched_off": ["colorbalancergb", "sigmoid"]}
    assert _on(sidecar) == {"temperature", "exposure", "channelmixerrgb", "crop", "colorout"}
    sidecar = _raw_sidecar()
    assert masks.input_view(sidecar, "sigmoid") == {"switched_off": ["sigmoid"]}


def test_input_view_works_for_a_module_that_is_not_in_the_edit_yet():
    sidecar = _raw_sidecar()
    assert masks.input_view(sidecar, "toneequal") == {"switched_off": ["colorbalancergb", "sigmoid"]}
    assert "exposure" in _on(sidecar)                    # exposure runs before the tone equalizer


@pytest.mark.parametrize("module, instance, code", [
    ("temperature", 0, "raw_module"), ("demosaic", 0, "raw_module"),
    ("exposure", 2, "unknown_instance"), ("nosuchmodule", 0, "unknown_module"),
])
def test_input_view_refusals(module, instance, code):
    with pytest.raises(masks.MaskError) as caught:
        masks.input_view(_raw_sidecar(), module, instance)
    assert caught.value.code == code


def test_input_view_of_a_second_instance_keeps_the_first():
    sidecar = _raw_sidecar()
    made = masks.add_instance(sidecar, "exposure")
    assert made["instance"] == 1
    masks.input_view(sidecar, "exposure", 1)
    state = {(item.operation, item.multi_priority): item.enabled for item in sidecar.active_history()}
    assert state[("exposure", 0)] is True and state[("exposure", 1)] is False and state[("sigmoid", 0)] is False


def _fake_view(monkeypatch, tmp_path, sidecar: masks.Sidecar):
    path = tmp_path / "photo.CR2.xmp"
    path.write_text(sidecar.to_text(), encoding="utf-8")
    original = path.read_text(encoding="utf-8")
    info = {"sidecar": str(path), "path": str(tmp_path), "filename": "photo.CR2", "id": 7}
    seen = {}

    def call(name, *args, **kwargs):
        assert name == "sidecar_info"
        return info

    def render(photo, size, xmp, what=""):
        seen["on"] = _on(masks.Sidecar.parse(xmp.read_text(encoding="utf-8")))
        seen["xmp"] = xmp
        return _picture()

    monkeypatch.setattr(server.bridge, "call", call)
    monkeypatch.setattr(server, "_render_headless_image", render)
    monkeypatch.setattr(server, "_render_preview", lambda size: pytest.fail("measured the finished picture"))
    return seen, path, original


def test_tool_measures_the_module_input(monkeypatch, tmp_path):
    seen, path, original = _fake_view(monkeypatch, tmp_path, _raw_sidecar())
    reply = server.measure_photo(points=[[0.375, 0.5]], as_seen_by="Exposure")
    assert reply["ok"] is True, reply
    result = reply["result"]
    assert result["as_seen_by"] == {"module": "exposure", "instance": 0,
                                    "switched_off": ["colorbalancergb", "exposure", "sigmoid"]}
    assert "assessment" not in result and result["points"][0]["rgb"] == [60, 160, 60]
    assert seen["on"] == {"temperature", "channelmixerrgb", "crop", "colorout"}
    assert path.read_text(encoding="utf-8") == original          # the photo's own sidecar is not touched
    assert not seen["xmp"].exists()                              # and the working copy is removed


@pytest.mark.parametrize("kwargs, code", [
    ({"as_seen_by": "temperature"}, "raw_module"), ({"as_seen_by": "exposure", "instance": 4}, "unknown_instance"),
    ({"as_seen_by": "exposure", "instance": -1}, None), ({"as_seen_by": 5}, "bad_request"),
    ({"as_seen_by": "not a module!"}, "unknown_module"),
])
def test_tool_refuses_a_bad_module_view(monkeypatch, tmp_path, kwargs, code):
    _fake_view(monkeypatch, tmp_path, _raw_sidecar())
    monkeypatch.setattr(server, "_render_headless_image", lambda *a, **k: pytest.fail("rendered"))
    reply = server.measure_photo(**kwargs)
    assert reply["ok"] is False and (code is None or reply["error"] == code), reply


def test_tool_reports_a_failed_module_render(monkeypatch, tmp_path):
    _fake_view(monkeypatch, tmp_path, _raw_sidecar())

    def boom(*args, **kwargs):
        raise RuntimeError("darktable-cli was not found")
    monkeypatch.setattr(server, "_render_headless_image", boom)
    reply = server.measure_photo(as_seen_by="exposure")
    assert reply["ok"] is False and "darktable-cli" in reply["message"]
