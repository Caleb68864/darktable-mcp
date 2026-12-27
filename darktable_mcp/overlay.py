"""Drawing aids for `get_preview`: a coordinate grid, region crops and mask outlines.

Pure Pillow, no darktable bridge. Every function works on an image that shows `region`, the
rectangle `(x0, y0, x1, y1)` of the full photo in 0..1 fractions of the displayed photo, so labels
and shapes are always positioned in FULL-photo coordinates (the ones `add_mask` and `retouch`
take), whether the image is the whole photo or an enlarged crop of it.
"""

from __future__ import annotations

import math
from typing import Any, Sequence

from PIL import Image, ImageDraw, ImageFont

Region = tuple[float, float, float, float]
FULL: Region = (0.0, 0.0, 1.0, 1.0)
MIN_REGION = 0.02
MAX_RENDER = 4096

_GRID_STEPS = (0.01, 0.02, 0.05, 0.1, 0.2, 0.5)
_MIN_LINE_GAP = 30          # pixels between neighbouring grid lines, at least
_PALETTE = ((255, 214, 10), (0, 224, 255), (255, 64, 200), (140, 255, 60), (255, 130, 40))
_DARK = (0, 0, 0)


# ---- region handling ------------------------------------------------------------------------

def validate_region(region: Any) -> Region:
    """Return `region` as four floats or raise ValueError saying what is wrong."""
    message = ("region must be [x0, y0, x1, y1]: four numbers from 0 to 1 with x0 < x1 and y0 < y1, "
               f"each side at least {MIN_REGION:g}")
    if isinstance(region, (str, bytes)) or not isinstance(region, Sequence) or len(region) != 4:
        raise ValueError(message)
    values = []
    for item in region:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(item):
            raise ValueError(message)
        if not 0.0 <= item <= 1.0:
            raise ValueError(f"{message} (got {item:g})")
        values.append(float(item))
    x0, y0, x1, y1 = values
    if x1 - x0 < MIN_REGION - 1e-9 or y1 - y0 < MIN_REGION - 1e-9:
        raise ValueError(message + f" (got width {x1 - x0:g}, height {y1 - y0:g})")
    return x0, y0, x1, y1


def render_size_for(region: Region, max_size: int) -> int:
    """Long edge to render the whole photo at so that the region comes out near `max_size`.

    The photo's aspect is not known yet, so this assumes the region's larger side spans the
    photo's long edge, which never asks for more pixels than needed.
    """
    span = max(region[2] - region[0], region[3] - region[1])
    return int(min(MAX_RENDER, max(max_size, math.ceil(round(max_size / span, 6)))))


def corrected_render_size(region: Region, max_size: int, width: int, height: int) -> int:
    """Like `render_size_for` once the rendered photo's real size is known."""
    long_edge = max((region[2] - region[0]) * width, (region[3] - region[1]) * height)
    if long_edge <= 0:
        return max_size
    return int(min(MAX_RENDER, max(max_size, math.ceil(round(max_size * max(width, height) / long_edge, 6)))))


def crop_region(image: Image.Image, region: Region, max_size: int | None = None) -> Image.Image:
    """Crop `region` out of an image of the whole photo; shrink it if its long edge exceeds
    `max_size` (it is never enlarged: the extra detail comes from rendering at a larger size)."""
    width, height = image.size
    left = min(max(int(round(region[0] * width)), 0), width - 1)
    top = min(max(int(round(region[1] * height)), 0), height - 1)
    right = min(max(int(round(region[2] * width)), left + 1), width)
    bottom = min(max(int(round(region[3] * height)), top + 1), height)
    cropped = image.crop((left, top, right, bottom))
    if max_size and max(cropped.size) > max_size:
        scale = max_size / max(cropped.size)
        cropped = cropped.resize((max(1, round(cropped.width * scale)),
                                  max(1, round(cropped.height * scale))), Image.LANCZOS)
    return cropped


# ---- helpers --------------------------------------------------------------------------------

def _font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    try:
        return ImageFont.load_default(size=size)
    except (TypeError, OSError):  # Pillow < 10.1 or no FreeType: the fixed-size bitmap font
        return ImageFont.load_default()


def _font_size(image: Image.Image) -> int:
    return max(10, round(max(image.size) / 70))


class _Mapper:
    """Full-photo fractions <-> pixels of an image that shows `region`."""

    def __init__(self, image: Image.Image, region: Region) -> None:
        self.width, self.height = image.size
        self.x0, self.y0, self.x1, self.y1 = region
        self.sx = self.width / (self.x1 - self.x0)    # pixels per unit of x (fraction of width)
        self.sy = self.height / (self.y1 - self.y0)

    def point(self, x: float, y: float) -> tuple[float, float]:
        return (x - self.x0) * self.sx, (y - self.y0) * self.sy

    def visible(self, x: float, y: float, margin: float = 0.0) -> bool:
        px, py = self.point(x, y)
        return -margin <= px <= self.width + margin and -margin <= py <= self.height + margin


def _text_size(draw: ImageDraw.ImageDraw, text: str, font: Any) -> tuple[int, int]:
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    return right - left, bottom - top


def _text(draw: ImageDraw.ImageDraw, xy: tuple[float, float], text: str, font: Any,
          fill: tuple[int, ...] = (255, 255, 255), halo: int = 1) -> None:
    """Text with a dark outline so it reads on both dark and bright pixels."""
    x, y = int(round(xy[0])), int(round(xy[1]))
    for dx in range(-halo, halo + 1):
        for dy in range(-halo, halo + 1):
            if dx or dy:
                draw.text((x + dx, y + dy), text, font=font, fill=(*_DARK, 255))
    draw.text((x, y), text, font=font, fill=(*fill[:3], 255))


def _composite(base: Image.Image, layer: Image.Image) -> Image.Image:
    return Image.alpha_composite(base.convert("RGBA"), layer).convert("RGB")


# ---- grid -----------------------------------------------------------------------------------

def grid_step(image: Image.Image, region: Region = FULL) -> float:
    """The grid spacing (in full-photo fractions): 0.1 over the whole photo, finer when zoomed
    in, coarser if the lines would otherwise sit closer than ~30 pixels."""
    mapper = _Mapper(image, region)
    span = max(region[2] - region[0], region[3] - region[1])
    wanted = 0.1 if span > 0.5 else 0.05 if span > 0.25 else 0.02 if span > 0.1 else 0.01
    for step in _GRID_STEPS:
        if step >= wanted and min(step * mapper.sx, step * mapper.sy) >= _MIN_LINE_GAP:
            return step
    return _GRID_STEPS[-1]


def _label(value: float, step: float) -> str:
    decimals = 2 if step < 0.1 - 1e-9 else 1
    return f"{value:.{decimals}f}"


def _grid_values(low: float, high: float, step: float) -> list[float]:
    first = math.floor(low / step + 1e-9) + 1
    last = math.ceil(high / step - 1e-9) - 1
    return [round(k * step, 4) for k in range(first, last + 1)]


def draw_grid(image: Image.Image, region: Region = FULL, step: float | None = None) -> Image.Image:
    """Draw lines at every `step` in x and y, labelled along the top and left edges with their
    FULL-photo coordinates. Lines are a thin translucent light stroke on a darker, wider one."""
    image = image.convert("RGB")
    step = step or grid_step(image, region)
    mapper = _Mapper(image, region)
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    font = _font(_font_size(image))
    columns = [(value, round(mapper.point(value, 0)[0])) for value in _grid_values(region[0], region[2], step)]
    rows = [(value, round(mapper.point(0, value)[1])) for value in _grid_values(region[1], region[3], step)]
    for _value, col in columns:
        draw.line([(col, 0), (col, image.height)], fill=(*_DARK, 85), width=3)
    for _value, row in rows:
        draw.line([(0, row), (image.width, row)], fill=(*_DARK, 85), width=3)
    for _value, col in columns:
        draw.line([(col, 0), (col, image.height)], fill=(255, 255, 255, 150), width=1)
    for _value, row in rows:
        draw.line([(0, row), (image.width, row)], fill=(255, 255, 255, 150), width=1)
    for value, col in columns:  # x labels: top edge, just right of the line
        text = _label(value, step)
        text_w, _text_h = _text_size(draw, text, font)
        _text(draw, (min(col + 3, image.width - text_w - 2), 1), text, font)
    for value, row in rows:  # y labels: left edge, just above the line
        text = _label(value, step)
        _text_w, text_h = _text_size(draw, text, font)
        _text(draw, (3, max(row - text_h - 4, 1)), text, font)
    return _composite(image, layer)


# ---- mask outlines --------------------------------------------------------------------------

def _ellipse_points(cx: float, cy: float, rx: float, ry: float, degrees: float,
                    segments: int = 96) -> list[tuple[float, float]]:
    cos, sin = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    points = []
    for i in range(segments):
        t = 2 * math.pi * i / segments
        ex, ey = rx * math.cos(t), ry * math.sin(t)
        points.append((cx + ex * cos - ey * sin, cy + ex * sin + ey * cos))
    return points


def _stroke(draw: ImageDraw.ImageDraw, points: list[tuple[float, float]], color: tuple[int, int, int],
            closed: bool = False, width: int = 2) -> None:
    """A coloured line with a dark halo, so it shows on any background."""
    if closed:
        points = points + [points[0]]
    draw.line(points, fill=(*_DARK, 255), width=width + 2, joint="curve")
    draw.line(points, fill=(*color, 255), width=width, joint="curve")


def _number(shape: dict[str, Any], key: str) -> float | None:
    value = shape.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _smooth_outline(corners: list[tuple[float, float]], steps: int = 16) -> list[tuple[float, float]]:
    """Sample the closed curve darktable draws through a smooth polygon's points.

    Each node's control points are those of darktable's path tool (`_path_init_ctrl_points`): the
    Bezier form of a Catmull-Rom spline, so the curve passes through every point.
    """
    count = len(corners)
    sampled: list[tuple[float, float]] = []
    for k in range(count):
        p0, p1 = corners[k], corners[(k + 1) % count]
        before, after = corners[k - 1], corners[(k + 2) % count]
        c1 = tuple(p0[i] + (p1[i] - before[i]) / 6 for i in (0, 1))   # ctrl2 of node k
        c2 = tuple(p1[i] + (p0[i] - after[i]) / 6 for i in (0, 1))    # ctrl1 of node k+1
        for step in range(steps):
            t = step / steps
            a, b, c, d = (1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t ** 3
            sampled.append((a * p0[0] + b * c1[0] + c * c2[0] + d * p1[0],
                            a * p0[1] + b * c1[1] + c * c2[1] + d * p1[1]))
    return sampled


def _shape_outline(shape: dict[str, Any], mapper: _Mapper, image: Image.Image
                   ) -> tuple[list[tuple[float, float]], bool, tuple[float, float] | None] | None:
    """(pixel points, closed, centre) for a shape description, or None if it lacks the keys."""
    kind = shape.get("type")
    x, y = _number(shape, "x"), _number(shape, "y")
    if kind == "circle":
        radius = _number(shape, "radius")
        if None in (x, y, radius):
            return None
        cx, cy = mapper.point(x, y)
        r = radius * mapper.sx
        return _ellipse_points(cx, cy, r, r, 0), True, (cx, cy)
    if kind == "ellipse":
        rx, ry = _number(shape, "radius_x"), _number(shape, "radius_y")
        if None in (x, y, rx, ry):
            return None
        cx, cy = mapper.point(x, y)
        return (_ellipse_points(cx, cy, rx * mapper.sx, ry * mapper.sx, _number(shape, "rotation") or 0.0),
                True, (cx, cy))
    if kind == "polygon":
        raw = shape.get("points")
        if not isinstance(raw, list) or len(raw) < 3:
            return None
        points = [mapper.point(float(px), float(py)) for px, py in raw]
        centre = (sum(p[0] for p in points) / len(points), sum(p[1] for p in points) / len(points))
        if shape.get("smooth") is True:
            points = _smooth_outline(points)
        return points, True, centre
    if kind == "brush":
        raw = shape.get("points")
        if not isinstance(raw, list) or len(raw) < 2:
            return None
        points = [mapper.point(float(px), float(py)) for px, py in raw]
        middle = points[len(points) // 2]
        if shape.get("smooth") is True and len(points) > 2:
            # the open Catmull-Rom line through the nodes, ends mirrored (as darktable's brush does)
            padded = [(2 * points[0][0] - points[1][0], 2 * points[0][1] - points[1][1]), *points,
                      (2 * points[-1][0] - points[-2][0], 2 * points[-1][1] - points[-2][1])]
            sampled = []
            for k in range(1, len(padded) - 2):
                before, p0, p1, after = padded[k - 1], padded[k], padded[k + 1], padded[k + 2]
                c1 = (p0[0] + (p1[0] - before[0]) / 6, p0[1] + (p1[1] - before[1]) / 6)
                c2 = (p1[0] + (p0[0] - after[0]) / 6, p1[1] + (p0[1] - after[1]) / 6)
                for step in range(12):
                    t = step / 12
                    a, b, c, d = (1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t ** 3
                    sampled.append((a * p0[0] + b * c1[0] + c * c2[0] + d * p1[0],
                                    a * p0[1] + b * c1[1] + c * c2[1] + d * p1[1]))
            points = sampled + [points[-1]]
        # Outline the stroke: the centre line offset by half the width on both sides.
        half = (_number(shape, "width") or 0.0) * mapper.sx / 2
        if half >= 1.5:
            left, right = [], []
            for i, (px, py) in enumerate(points):
                ax, ay = points[max(i - 1, 0)]
                bx, by = points[min(i + 1, len(points) - 1)]
                length = math.hypot(bx - ax, by - ay) or 1.0
                nx, ny = -(by - ay) / length, (bx - ax) / length
                left.append((px + nx * half, py + ny * half))
                right.append((px - nx * half, py - ny * half))
            return left + right[::-1], True, middle
        return points, False, middle
    if kind == "gradient":
        rotation = _number(shape, "rotation")
        if None in (x, y, rotation):
            return None
        cx, cy = mapper.point(x, y)
        reach = 2.0 * (image.width + image.height)
        # The mask edge is perpendicular to the direction in which the mask fades out.
        ex, ey = -math.sin(math.radians(rotation)), math.cos(math.radians(rotation))
        return [(cx - ex * reach, cy - ey * reach), (cx + ex * reach, cy + ey * reach)], False, (cx, cy)
    return None


def _intersects(points: list[tuple[float, float]], image: Image.Image) -> bool:
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return max(xs) >= 0 and min(xs) <= image.width and max(ys) >= 0 and min(ys) <= image.height


def draw_masks(image: Image.Image, modules: Sequence[dict[str, Any]], region: Region = FULL
               ) -> Image.Image:
    """Outline the drawn masks and retouch spots from `masks.list_masks()["modules"]`.

    Each shape is labelled with its module name (numbered when a module has several shapes, in
    the order `list_masks` reports them). Heal/clone spots get a small cross at their source and
    a line to the spot; gradients get an arrow pointing the way the mask fades out.
    """
    image = image.convert("RGB")
    mapper = _Mapper(image, region)
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    font = _font(_font_size(image))
    gap = max(2, round(max(image.size) / 400))
    for index, module in enumerate(modules):
        color = _PALETTE[index % len(_PALETTE)]
        shapes = module.get("shapes") or []
        for number, shape in enumerate(shapes, start=1):
            outline = _shape_outline(shape, mapper, image)
            if outline is None:
                continue
            points, closed, centre = outline
            if closed and not _intersects(points, image):
                continue  # entirely outside the part of the photo this image shows
            _stroke(draw, points, color, closed, width=gap)
            name = str(module.get("module", "mask"))
            if isinstance(module.get("instance"), int) and module["instance"] > 0:
                name += f"[{module['instance']}]"  # an extra instance: "exposure[1]"
            if len(shapes) > 1:
                name += f" {number}"
            if module.get("inverted"):
                name += " (inverted)"
            if module.get("enabled") is False:
                name += " (off)"
            if shape.get("type") == "gradient" and centre is not None:
                angle = math.radians(_number(shape, "rotation") or 0.0)
                tip = (centre[0] + math.cos(angle) * 60, centre[1] + math.sin(angle) * 60)
                _stroke(draw, [centre, tip], color, width=gap)
                for side in (-0.5, 0.5):
                    back = angle + math.pi + side
                    _stroke(draw, [tip, (tip[0] + math.cos(back) * 14, tip[1] + math.sin(back) * 14)],
                            color, width=gap)
            source_x, source_y = _number(shape, "source_x"), _number(shape, "source_y")
            if source_x is not None and source_y is not None and centre is not None:
                sx, sy = mapper.point(source_x, source_y)
                arm = max(5, round(max(image.size) / 150))
                _stroke(draw, [centre, (sx, sy)], color, width=max(1, gap - 1))
                _stroke(draw, [(sx - arm, sy), (sx + arm, sy)], color, width=gap)
                _stroke(draw, [(sx, sy - arm), (sx, sy + arm)], color, width=gap)
                _stroke(draw, _ellipse_points(sx, sy, arm, arm, 0, 24), color, True, width=gap)
            text_w, text_h = _text_size(draw, name, font)
            top = min(p[1] for p in points) if closed else (centre[1] if centre else 0)
            anchor_x = (min(p[0] for p in points) if closed else (centre[0] if centre else 0))
            label_x = min(max(anchor_x, 2), max(2, image.width - text_w - 4))
            label_y = top - text_h - 6
            if label_y < 1:  # no room above the shape: put the label below it instead
                label_y = (max(p[1] for p in points) + 3) if closed else (centre[1] + 6 if centre else 1)
            label_y = min(max(label_y, 1), max(1, image.height - text_h - 4))
            _text(draw, (label_x, label_y), name, font, fill=color)
    return _composite(image, layer)
