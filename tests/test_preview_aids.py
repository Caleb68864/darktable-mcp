"""Offline tests for the get_preview aids: grid, region crop, mask outlines, describe_form."""

from __future__ import annotations

import io
import math
import struct
from pathlib import Path

import pytest
from PIL import Image, ImageChops

from darktable_mcp import masks, overlay, server

from .test_masks import _sidecar


def _solid(width: int, height: int, value: int) -> Image.Image:
    return Image.new("RGB", (width, height), (value, value, value))


def _differs(image: Image.Image, base: int, x: int, y: int, reach: int = 1, delta: int = 25) -> bool:
    """True when a pixel within `reach` of (x, y) differs from the flat background `base`."""
    for yy in range(y - reach, y + reach + 1):
        for xx in range(x - reach, x + reach + 1):
            if 0 <= xx < image.width and 0 <= yy < image.height:
                if max(abs(c - base) for c in image.getpixel((xx, yy))) >= delta:
                    return True
    return False


# ---- region helpers -------------------------------------------------------------------------

@pytest.mark.parametrize("region", [
    [0.1, 0.2, 0.5], [0.1, 0.2, 0.5, 0.6, 0.7], "0.1,0.2,0.5,0.6", None, 5,
    [0.1, 0.2, 0.5, "0.6"], [0.1, 0.2, True, 0.6], [0.1, 0.2, float("nan"), 0.6],
    [0.1, 0.2, float("inf"), 0.6], [-0.1, 0.2, 0.5, 0.6], [0.1, 0.2, 1.5, 0.6],
    [0.5, 0.2, 0.1, 0.6], [0.1, 0.6, 0.5, 0.2], [0.3, 0.2, 0.3, 0.6],
    [0.1, 0.1, 0.11, 0.5], [0.1, 0.1, 0.5, 0.115],
])
def test_bad_regions_are_refused_with_a_clear_message(region):
    with pytest.raises(ValueError, match="region must be"):
        overlay.validate_region(region)


def test_good_regions_pass():
    assert overlay.validate_region([0, 0, 1, 1]) == (0.0, 0.0, 1.0, 1.0)
    assert overlay.validate_region((0.1, 0.2, 0.12, 0.22)) == pytest.approx((0.1, 0.2, 0.12, 0.22))


def test_render_size_grows_for_small_regions_up_to_the_cap():
    assert overlay.render_size_for((0, 0, 1, 1), 1024) == 1024
    assert overlay.render_size_for((0.2, 0.2, 0.7, 0.7), 1024) == 2048
    assert overlay.render_size_for((0.2, 0.2, 0.25, 0.25), 1024) == 4096
    # with the real aspect known (3:2), a tall region needs more pixels than the bound assumed
    assert overlay.corrected_render_size((0.4, 0.0, 0.5, 0.5), 1000, 1500, 1000) == 3000


def test_crop_region_size_and_aspect():
    image = Image.new("RGB", (2000, 1000))
    cropped = overlay.crop_region(image, (0.25, 0.5, 0.75, 1.0))
    assert cropped.size == (1000, 500)
    cropped = overlay.crop_region(image, (0.25, 0.5, 0.75, 1.0), max_size=400)
    assert cropped.size == (400, 200)
    small = overlay.crop_region(image, (0.0, 0.0, 0.1, 0.1), max_size=1024)
    assert small.size == (200, 100)  # never enlarged: detail comes from the bigger render
    assert overlay.crop_region(image, (0, 0, 1, 1)).size == (2000, 1000)


def test_crop_region_picks_the_right_pixels():
    image = Image.new("RGB", (1000, 500), (0, 0, 0))
    image.paste((255, 0, 0), (300, 100, 320, 120))
    cropped = overlay.crop_region(image, (0.25, 0.1, 0.5, 0.5))
    assert cropped.getpixel((60, 60)) == (255, 0, 0)  # (310-250, 110-50)
    assert cropped.getpixel((10, 10)) == (0, 0, 0)


# ---- grid -----------------------------------------------------------------------------------

@pytest.mark.parametrize("base", [0, 255])
def test_grid_lines_sit_at_every_tenth_and_show_on_dark_and_bright_images(base):
    image = _solid(1000, 800, base)
    drawn = overlay.draw_grid(image)
    assert drawn.size == image.size
    for k in range(1, 10):
        # on a bright photo the light line vanishes into it; its dark outline one pixel away shows
        assert _differs(drawn, base, k * 100, 400, reach=1, delta=15), f"x line {k / 10}"
        assert _differs(drawn, base, 500, k * 80, reach=1, delta=15), f"y line {k / 10}"
    # between the lines the photo is untouched, and there is no line at the border
    assert not _differs(drawn, base, 150, 440, reach=2)
    assert not _differs(drawn, base, 0, 410, reach=0) and not _differs(drawn, base, 999, 410, reach=0)
    assert not _differs(drawn, base, 550, 440, reach=3)


def test_grid_is_light_enough_to_judge_the_photo():
    image = _solid(1000, 800, 128)
    drawn = overlay.draw_grid(image)
    changed = ImageChops.difference(image, drawn).convert("L").point(lambda v: 255 if v else 0)
    touched = changed.histogram()[255]
    assert touched / (1000 * 800) < 0.12


def test_grid_labels_are_drawn_on_the_top_and_left_edges():
    image = _solid(1000, 800, 128)
    drawn = overlay.draw_grid(image)
    # x labels: right of each vertical line along the top edge
    top = drawn.crop((105, 0, 175, 20))
    assert any(lo != hi for lo, hi in top.getextrema())
    # y labels: above each horizontal line along the left edge
    left = drawn.crop((0, 50, 45, 79))
    assert any(lo != hi for lo, hi in left.getextrema())
    # but the middle of a cell has nothing in it
    middle = drawn.crop((120, 100, 180, 140))
    assert middle.getextrema() == ((128, 128),) * 3
    # labels are readable: both light and dark text pixels appear
    lowest, highest = top.convert("L").getextrema()
    assert highest > 220 and lowest < 40


def test_grid_step_gets_finer_when_zoomed_in():
    image = _solid(1000, 1000, 100)
    assert overlay.grid_step(image) == 0.1
    assert overlay.grid_step(image, (0.0, 0.0, 0.4, 0.4)) == 0.05
    assert overlay.grid_step(image, (0.0, 0.0, 0.2, 0.2)) == 0.02
    assert overlay.grid_step(image, (0.3, 0.3, 0.35, 0.35)) == 0.01
    # tiny output images get coarser lines rather than a mush
    assert overlay.grid_step(_solid(200, 200, 100)) > 0.1


def test_grid_over_a_region_uses_full_photo_coordinates():
    region = (0.2, 0.3, 0.4, 0.5)
    image = _solid(400, 400, 100)            # 2000 px per unit
    assert overlay.grid_step(image, region) == 0.02
    drawn = overlay.draw_grid(image, region)
    for value in (0.22, 0.26, 0.3, 0.38):    # x lines at (value - 0.2) * 2000
        assert _differs(drawn, 100, round((value - 0.2) * 2000), 300, reach=0, delta=15), value
    assert not _differs(drawn, 100, round((0.23 - 0.2) * 2000), 300, reach=1)
    for value in (0.32, 0.4, 0.48):          # y lines at (value - 0.3) * 2000
        assert _differs(drawn, 100, 300, round((value - 0.3) * 2000), reach=0, delta=15), value
    # labels read in full-photo coordinates with two decimals once the step is below 0.1
    assert overlay._label(0.22, 0.02) == "0.22" and overlay._label(0.3, 0.1) == "0.3"


def test_grid_does_not_mutate_its_input():
    image = _solid(300, 300, 90)
    before = image.tobytes()
    overlay.draw_grid(image)
    assert image.tobytes() == before


# ---- mask outlines --------------------------------------------------------------------------

def _module(*shapes, name="exposure", **extra):
    return {"module": name, "instance": 0, "enabled": True, "inverted": False, "shapes": list(shapes), **extra}


def test_circle_outline_sits_on_the_circle_edge():
    image = _solid(800, 600, 128)
    circle = {"type": "circle", "x": 0.5, "y": 0.5, "radius": 0.1}   # 80 px
    drawn = overlay.draw_masks(image, [_module(circle)])
    for dx, dy in [(80, 0), (-80, 0), (0, 80), (0, -80)]:
        assert _differs(drawn, 128, 400 + dx, 300 + dy, reach=2), (dx, dy)
    d = round(80 / math.sqrt(2))
    assert _differs(drawn, 128, 400 + d, 300 + d, reach=2)
    assert not _differs(drawn, 128, 400, 300, reach=3)            # centre untouched
    assert not _differs(drawn, 128, 400 + 40, 300, reach=3)       # inside, away from the edge


def test_circle_outline_in_a_region_is_scaled_and_shifted():
    region = (0.4, 0.4, 0.6, 0.6)
    image = _solid(400, 400, 128)         # 2000 px per unit; circle r 0.05 -> 100 px at (200, 200)
    drawn = overlay.draw_masks(image, [_module({"type": "circle", "x": 0.5, "y": 0.5, "radius": 0.05})], region)
    assert _differs(drawn, 128, 300, 200, reach=2) and _differs(drawn, 128, 200, 100, reach=2)
    assert not _differs(drawn, 128, 200, 200, reach=3)
    # a shape outside the region leaves it untouched
    away = overlay.draw_masks(image, [_module({"type": "circle", "x": 0.1, "y": 0.1, "radius": 0.02})], region)
    assert away.tobytes() == image.tobytes()


def test_ellipse_outline_follows_axes_and_rotation():
    image = _solid(800, 600, 128)
    flat = {"type": "ellipse", "x": 0.5, "y": 0.5, "radius_x": 0.2, "radius_y": 0.05, "rotation": 0}
    drawn = overlay.draw_masks(image, [_module(flat)])
    assert _differs(drawn, 128, 400 + 160, 300, reach=2) and _differs(drawn, 128, 400, 300 - 40, reach=2)
    turned = overlay.draw_masks(image, [_module({**flat, "rotation": 90})])
    assert _differs(turned, 128, 400, 300 + 160, reach=2) and _differs(turned, 128, 400 + 40, 300, reach=2)
    assert not _differs(turned, 128, 400 + 160, 300, reach=3)


def test_polygon_outline_runs_along_its_edges():
    image = _solid(1000, 1000, 128)
    triangle = {"type": "polygon", "points": [[0.2, 0.2], [0.8, 0.2], [0.5, 0.8]]}
    drawn = overlay.draw_masks(image, [_module(triangle)])
    assert _differs(drawn, 128, 500, 200, reach=2)               # top edge midpoint
    assert _differs(drawn, 128, 350, 500, reach=2)               # left edge midpoint (0.35, 0.5)
    assert not _differs(drawn, 128, 500, 400, reach=3)           # interior


def test_gradient_draws_its_edge_line_and_a_fade_arrow():
    image = _solid(800, 600, 128)
    shape = {"type": "gradient", "x": 0.5, "y": 0.4, "rotation": 90}
    drawn = overlay.draw_masks(image, [_module(shape, name="exposure")])
    for x in (50, 700):
        assert _differs(drawn, 128, x, 240, reach=2)             # the horizontal edge line at y=0.4
    assert _differs(drawn, 128, 400, 240 + 40, reach=2)          # arrow towards the fade (down)
    assert not _differs(drawn, 128, 600, 400, reach=3)


def test_retouch_source_gets_a_marker_and_a_line_to_the_spot():
    image = _solid(800, 600, 128)
    spot = {"type": "circle", "x": 0.25, "y": 0.5, "radius": 0.03, "source_x": 0.75, "source_y": 0.5}
    drawn = overlay.draw_masks(image, [_module(spot, name="retouch")])
    assert _differs(drawn, 128, 600, 300, reach=2)               # source cross centre
    assert _differs(drawn, 128, 600 + 8, 300, reach=3)           # cross arm
    assert _differs(drawn, 128, 400, 300, reach=2)               # the connecting line
    assert _differs(drawn, 128, 200 + 24, 300, reach=2)          # the spot's own outline


def test_labels_name_the_module_and_stay_inside_the_image():
    image = _solid(800, 600, 128)
    circle = {"type": "circle", "x": 0.5, "y": 0.5, "radius": 0.1}
    drawn = overlay.draw_masks(image, [_module(circle, name="exposure")])
    above = drawn.crop((340, 300 - 80 - 40, 520, 300 - 80 - 4))
    assert any(lo != hi for lo, hi in above.getextrema())        # label text above the circle
    # a shape at the very top and right edge still gets its label inside the frame
    edge = {"type": "circle", "x": 0.99, "y": 0.02, "radius": 0.02}
    drawn = overlay.draw_masks(image, [_module(edge, name="colorbalancergb")])
    assert drawn.size == image.size
    assert any(lo != hi for lo, hi in drawn.crop((600, 0, 800, 60)).getextrema())


def test_shapes_without_geometry_are_skipped():
    image = _solid(200, 200, 128)
    modules = [_module({"id": 1, "name": "x", "type": "brush"}, {"type": "circle"}, {"type": "polygon"})]
    assert overlay.draw_masks(image, modules).tobytes() == image.tobytes()
    assert overlay.draw_masks(image, []).tobytes() == image.tobytes()


# ---- describe_form round trips --------------------------------------------------------------

def _geometries():
    for orientation in range(8):
        yield masks.Geometry(1200, 800, orientation)
        yield masks.Geometry(3516, 2328, orientation, (0.1, 0.2, 0.7, 0.9), (42, 14, 0, 0))
        # a straightened photo: rotated 5 degrees with the fit crop, plain and with crop and raw border too
        yield masks.Geometry(1200, 800, orientation, rotation=(5.0, 0.0467, 0.9533, 0.0467, 0.9533))
        yield masks.Geometry(3516, 2328, orientation, (0.1, 0.2, 0.7, 0.9), (42, 14, 0, 0),
                             rotation=(-7.5, 0.03, 0.97, 0.05, 0.95))


def _describe(spec, geometry):
    kind, points, count = masks.build_shape(spec, geometry)
    return masks.describe_form(masks.Form(1, kind, "shape", points, count), geometry)


def _angle_gap(a, b, period):
    return abs((a - b + period / 2) % period - period / 2)


@pytest.mark.parametrize("geometry", list(_geometries()))
def test_circle_round_trip(geometry):
    info = _describe({"type": "circle", "x": 0.3, "y": 0.62, "radius": 0.07}, geometry)
    assert info["type"] == "circle"
    assert (info["x"], info["y"], info["radius"]) == pytest.approx((0.3, 0.62, 0.07), abs=2e-4)


@pytest.mark.parametrize("geometry", list(_geometries()))
@pytest.mark.parametrize("rotation", [0, 30, -40, 90, 135, -170, 300])
def test_ellipse_round_trip(geometry, rotation):
    spec = {"type": "ellipse", "x": 0.4, "y": 0.35, "radius_x": 0.2, "radius_y": 0.05, "rotation": rotation}
    info = _describe(spec, geometry)
    assert info["type"] == "ellipse"
    assert (info["x"], info["y"], info["radius_x"], info["radius_y"]) == pytest.approx(
        (0.4, 0.35, 0.2, 0.05), abs=2e-4)
    assert -90 < info["rotation"] <= 90
    assert _angle_gap(info["rotation"], rotation, 180) < 0.05      # the same ellipse (symmetric)


@pytest.mark.parametrize("geometry", list(_geometries()))
def test_polygon_round_trip(geometry):
    points = [[0.1, 0.2], [0.6, 0.15], [0.7, 0.8], [0.25, 0.7]]
    info = _describe({"type": "polygon", "points": points}, geometry)
    assert info["type"] == "polygon"
    assert sum(info["points"], []) == pytest.approx(sum(points, []), abs=2e-4)


@pytest.mark.parametrize("geometry", list(_geometries()))
@pytest.mark.parametrize("rotation", [0, 45, 90, 180, 270, 333, -60])
def test_gradient_round_trip(geometry, rotation):
    info = _describe({"type": "gradient", "x": 0.5, "y": 0.4, "rotation": rotation, "softness": 0.3}, geometry)
    assert info["type"] == "gradient"
    assert (info["x"], info["y"], info["softness"]) == pytest.approx((0.5, 0.4, 0.3), abs=2e-4)
    assert 0 <= info["rotation"] < 360
    assert _angle_gap(info["rotation"], rotation, 360) < 0.05


@pytest.mark.parametrize("geometry", list(_geometries())[::3])
def test_clone_spots_report_their_source_for_every_shape(geometry):
    for spec in ({"type": "circle", "x": 0.3, "y": 0.4, "radius": 0.03},
                 {"type": "polygon", "points": [[0.2, 0.2], [0.3, 0.2], [0.3, 0.3]]}):
        kind, points, count = masks.build_shape(spec, geometry)
        source = struct.pack("<2f", *geometry.to_mask(0.6, 0.7))
        form = masks.Form(2, kind | masks.TYPE_CLONE, "spot", points, count, source)
        info = masks.describe_form(form, geometry)
        assert (info["source_x"], info["source_y"]) == pytest.approx((0.6, 0.7), abs=2e-4)


def test_describe_form_keeps_its_existing_keys():
    info = _describe({"type": "circle", "x": 0.25, "y": 0.375, "radius": 0.05}, masks.Geometry(1200, 800))
    assert set(info) == {"id", "name", "type", "x", "y", "radius", "feather"}
    info = _describe({"type": "gradient", "x": 0.5, "y": 0.4}, masks.Geometry(1200, 800))
    assert {"x", "y"} <= set(info)
    assert masks.describe_form(masks.Form(3, masks.TYPE_CIRCLE, "c", b"", 1), None)["type"] == "circle"


def test_list_masks_reports_the_new_fields():
    sidecar = _sidecar()
    geometry = masks.Geometry(1200, 800)
    masks.add_mask(sidecar, "exposure", [{"type": "ellipse", "x": 0.5, "y": 0.5, "radius_x": 0.2,
                                          "radius_y": 0.1, "rotation": 20},
                                         {"type": "polygon", "points": [[0.1, 0.1], [0.3, 0.1], [0.2, 0.3]]}],
                   geometry)
    shapes = masks.list_masks(masks.Sidecar.parse(sidecar.to_text()), geometry)["modules"][0]["shapes"]
    assert shapes[0]["rotation"] == pytest.approx(20, abs=0.05)
    assert shapes[0]["radius_x"] == pytest.approx(0.2, abs=1e-3)
    assert sum(shapes[1]["points"], []) == pytest.approx([0.1, 0.1, 0.3, 0.1, 0.2, 0.3], abs=1e-3)


# ---- get_preview ----------------------------------------------------------------------------

def _photo(width=1500, height=1000) -> Image.Image:
    photo = Image.new("RGB", (width, height), (40, 60, 90))
    # a red dot at (0.25, 0.375) of the photo
    cx, cy, r = round(0.25 * width), round(0.375 * height), round(0.01 * width)
    for y in range(cy - r, cy + r + 1):
        for x in range(cx - r, cx + r + 1):
            if (x - cx) ** 2 + (y - cy) ** 2 <= r * r:
                photo.putpixel((x, y), (255, 0, 0))
    return photo


class FakeBridge:
    """Renders the synthetic photo at the requested long edge, never above its own size."""

    def __init__(self, native=(1500, 1000)):
        self.photo, self.sizes = _photo(*native), []

    def call(self, func, *args, timeout=None):
        if func == "export_preview":
            path, size = args
            self.sizes.append(size)
            scale = min(1.0, size / max(self.photo.size))
            self.photo.resize((round(self.photo.width * scale), round(self.photo.height * scale))).save(
                path, format="JPEG", quality=95)
            return {"ok": True}
        raise AssertionError(f"unexpected bridge call {func}")


def _open(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data)).convert("RGB")


def _red_centre(image: Image.Image) -> tuple[float, float]:
    xs, ys = [], []
    for y in range(image.height):
        for x in range(image.width):
            r, g, b = image.getpixel((x, y))
            if r > 200 and g < 80 and b < 80:
                xs.append(x)
                ys.append(y)
    assert xs, "no red pixels"
    return sum(xs) / len(xs), sum(ys) / len(ys)


def test_default_preview_is_untouched(monkeypatch):
    fake = FakeBridge()
    monkeypatch.setattr(server.bridge, "call", fake.call)
    plain = server.get_preview(500)
    assert fake.sizes == [500]
    assert _open(plain.data).size == (500, 333)
    assert server.get_preview(500, grid=False, region=None, show_masks=False).data == plain.data


@pytest.mark.parametrize("kwargs", [{"region": [0.5, 0.5, 0.5, 0.9]}, {"region": [0, 0, 1]},
                                    {"region": [0, 0, 1, 2]}, {"grid": "yes"}, {"show_masks": 1}])
def test_bad_preview_arguments_raise_value_error_before_rendering(monkeypatch, kwargs):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: pytest.fail("must not render"))
    with pytest.raises(ValueError):
        server.get_preview(500, **kwargs)


def test_grid_preview_keeps_the_plain_preview_size(monkeypatch):
    fake = FakeBridge()
    monkeypatch.setattr(server.bridge, "call", fake.call)
    plain = _open(server.get_preview(600).data)
    shown = _open(server.get_preview(600, grid=True).data)
    assert shown.size == plain.size == (600, 400)
    assert shown.tobytes() != plain.tobytes()


def test_region_preview_is_enlarged_and_the_dot_lands_where_the_grid_says(monkeypatch):
    fake = FakeBridge(native=(6000, 4000))
    monkeypatch.setattr(server.bridge, "call", fake.call)
    region = [0.15, 0.30, 0.35, 0.45]                     # around the dot at (0.25, 0.375)
    image = _open(server.get_preview(800, region=region).data)
    assert max(image.size) == pytest.approx(800, abs=2)
    assert image.width / image.height == pytest.approx((0.2 * 6000) / (0.15 * 4000), rel=0.01)
    assert fake.sizes[0] >= 800 / 0.2 - 1
    cx, cy = _red_centre(image)
    # pixel -> full-photo fraction, exactly the mapping the grid labels use
    assert region[0] + cx / image.width * (region[2] - region[0]) == pytest.approx(0.25, abs=0.004)
    assert region[1] + cy / image.height * (region[3] - region[1]) == pytest.approx(0.375, abs=0.004)

    gridded = _open(server.get_preview(800, grid=True, region=region).data)
    assert gridded.size == image.size
    assert overlay.grid_step(gridded, tuple(region)) == 0.02
    column = round((0.26 - region[0]) / (region[2] - region[0]) * gridded.width)   # the 0.26 line
    assert _differs(gridded, 60, column, 20, reach=2, delta=15)


def test_region_preview_never_asks_for_more_than_the_cap(monkeypatch):
    fake = FakeBridge(native=(6000, 4000))
    monkeypatch.setattr(server.bridge, "call", fake.call)
    server.get_preview(1024, region=[0.2, 0.2, 0.25, 0.25])
    assert max(fake.sizes) == 4096


def test_region_preview_re_renders_when_the_photo_aspect_needs_more_pixels(monkeypatch):
    fake = FakeBridge(native=(3000, 2000))
    monkeypatch.setattr(server.bridge, "call", fake.call)
    # tall, narrow region of a landscape photo: its long edge is vertical, so 800/0.5 is not enough
    image = _open(server.get_preview(800, region=[0.4, 0.0, 0.45, 0.5]).data)
    assert len(fake.sizes) == 2 and fake.sizes[1] > fake.sizes[0]
    assert max(image.size) == pytest.approx(800, abs=2)


def test_show_masks_draws_the_listed_shapes_without_shifting_the_photo(monkeypatch):
    fake = FakeBridge()
    monkeypatch.setattr(server.bridge, "call", fake.call)
    modules = [_module({"type": "circle", "x": 0.6, "y": 0.5, "radius": 0.1}, name="exposure")]
    monkeypatch.setattr(server, "_sidecar_edit", lambda edit, write=True: {
        "ok": True, "result": {"modules": modules, "form_count": 2, "warnings": []}})
    plain = _open(server.get_preview(750).data)
    marked = _open(server.get_preview(750, show_masks=True).data)
    assert marked.size == plain.size == (750, 500)
    assert marked.getpixel((525, 250)) != plain.getpixel((525, 250))      # on the circle edge, x=0.7
    assert _red_centre(marked) == pytest.approx(_red_centre(plain), abs=1.0)


def test_show_masks_with_no_edit_history_still_returns_the_picture(monkeypatch):
    fake = FakeBridge()
    monkeypatch.setattr(server.bridge, "call", fake.call)
    monkeypatch.setattr(server, "_sidecar_edit", lambda edit, write=True: {
        "ok": False, "error": "bad_sidecar", "message": "the sidecar has no darktable edit history"})
    assert _open(server.get_preview(500, show_masks=True).data).size == (500, 333)


def test_show_masks_failure_is_reported(monkeypatch):
    fake = FakeBridge()
    monkeypatch.setattr(server.bridge, "call", fake.call)
    monkeypatch.setattr(server, "_sidecar_edit", lambda edit, write=True: {
        "ok": False, "error": "no_sidecar", "message": "no XMP sidecar found", "hint": "turn sidecars on"})
    with pytest.raises(RuntimeError, match="show_masks.*no XMP sidecar.*turn sidecars on"):
        server.get_preview(500, show_masks=True)
    assert fake.sizes == []  # failed before spending a render


def test_preview_docstring_documents_the_aids():
    doc = server.get_preview.__doc__
    for word in ("grid", "region", "show_masks", "FULL-photo"):
        assert word in doc
