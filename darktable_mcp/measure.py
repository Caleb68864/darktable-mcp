"""Numbers read from a rendered preview: tones, clipping, and the colour at chosen places.

The units are the ones `add_parametric_mask` takes (masks.py): `luminance` 0-100 as an sRGB picture
shows a grey, `hue` in colour-wheel degrees, `chroma` 0-100. A value measured here can therefore be
given straight to a parametric mask, as long as the module being masked sees roughly the picture
that is displayed (true for most modules of a finished edit, approximate when a strong tone curve
or colour grade runs after the module).
"""

from __future__ import annotations

import math
from typing import Any, Sequence

from PIL import Image

from . import masks, overlay

_LINEAR = [masks._srgb_decode(v / 255.0) for v in range(256)]
_STATS_SIDE = 420          # pictures are reduced to this long edge for whole-picture statistics
_CLIP_HIGH, _CLIP_LOW = 250, 4
_NEUTRAL_CHROMA = 4.0      # below this a colour has no meaningful hue


def _jz_chroma_hue(r: float, g: float, b: float) -> tuple[float, float]:
    """(Cz, hue as a fraction of a turn) of a linear sRGB colour, as darktable's JzCzhz blending sees it."""
    x = 0.4124564 * r + 0.3575761 * g + 0.1804375 * b
    y = 0.2126729 * r + 0.7151522 * g + 0.0721750 * b
    z = 0.0193339 * r + 0.1191920 * g + 0.9503041 * b
    xp, yp = 1.15 * x - 0.15 * z, 0.66 * y - (0.66 - 1.0) * x
    lms = [0.41478972 * xp + 0.57999900 * yp + 0.01464800 * z,
           -0.2015100 * xp + 1.1206490 * yp + 0.0531008 * z,
           -0.0166008 * xp + 0.2648000 * yp + 0.6684799 * z]
    c1, c2, c3, n, p = 0.8359375, 18.8515625, 18.6875, 0.159301758, 134.034375
    lms = [((c1 + c2 * (max(v / 10000.0, 0.0) ** n)) / (1.0 + c3 * (max(v / 10000.0, 0.0) ** n))) ** p for v in lms]
    az = 3.524000 * lms[0] - 4.066708 * lms[1] + 0.542708 * lms[2]
    bz = 0.199076 * lms[0] + 1.096799 * lms[1] - 1.295875 * lms[2]
    return math.hypot(az, bz), (math.atan2(bz, az) / (2.0 * math.pi)) % 1.0


def colour_units(rgb: Sequence[float]) -> dict[str, Any]:
    """luminance / hue / chroma of an 8-bit sRGB colour in `add_parametric_mask` units."""
    r, g, b = (masks._srgb_decode(min(max(c, 0.0), 255.0) / 255.0) for c in rgb)
    luminance = 100.0 * masks._srgb_encode(0.2126729 * r + 0.7151522 * g + 0.0721750 * b)
    cz, turn = _jz_chroma_hue(r, g, b)
    chroma = min(100.0 * cz / masks._CZ_FULL, 100.0)
    hue = round(masks._scene_hue_degrees(turn), 1) if chroma >= _NEUTRAL_CHROMA else None
    return {"luminance": round(luminance, 1), "hue": hue, "chroma": round(chroma, 1)}


def _pixels(image: Image.Image) -> list[tuple[int, int, int]]:
    data = image.tobytes()   # RGB, 3 bytes per pixel (getdata() is deprecated in newer Pillow)
    return list(zip(data[0::3], data[1::3], data[2::3]))


def _luminance(pixel: tuple[int, int, int]) -> float:
    return 0.2126729 * _LINEAR[pixel[0]] + 0.7151522 * _LINEAR[pixel[1]] + 0.0721750 * _LINEAR[pixel[2]]


def _percentile(ordered: list[float], percent: float) -> float:
    return ordered[min(int(len(ordered) * percent / 100.0), len(ordered) - 1)]


def _tone_stats(pixels: list[tuple[int, int, int]], detailed: bool) -> dict[str, Any]:
    count = len(pixels)
    tones = sorted(100.0 * masks._srgb_encode(_luminance(p)) for p in pixels)
    high = sum(1 for p in pixels if max(p) >= _CLIP_HIGH)
    low = sum(1 for p in pixels if max(p) <= _CLIP_LOW)
    marks = (1, 5, 25, 50, 75, 95, 99) if detailed else (5, 50, 95)
    stats: dict[str, Any] = {
        "luminance": {"mean": round(sum(tones) / count, 1),
                      **{f"p{m}": round(_percentile(tones, m), 1) for m in marks}},
        "clipped_highlights_pct": round(100.0 * high / count, 2),
        "clipped_shadows_pct": round(100.0 * low / count, 2),
    }
    if detailed:
        bins = [0] * 10
        for tone in tones:
            bins[min(int(tone // 10), 9)] += 1
        stats["histogram_pct"] = [round(100.0 * b / count, 1) for b in bins]
    return stats


def _mean_colour(pixels: list[tuple[int, int, int]]) -> dict[str, Any]:
    """The average colour (averaged in linear light) and its units."""
    count = len(pixels)
    linear = [sum(_LINEAR[p[i]] for p in pixels) / count for i in range(3)]
    rgb = [round(255.0 * masks._srgb_encode(v)) for v in linear]
    return {"rgb": rgb, **colour_units(rgb)}


def _hue_spread(pixels: list[tuple[int, int, int]]) -> dict[str, Any] | None:
    """Where the coloured pixels of an area sit on the colour wheel: [low, high] holding ~90% of them."""
    step = max(len(pixels) // 4000, 1)
    hues = [u["hue"] for u in (colour_units(p) for p in pixels[::step]) if u["hue"] is not None]
    if len(hues) < 8:
        return None
    sx = sum(math.cos(math.radians(h)) for h in hues)
    sy = sum(math.sin(math.radians(h)) for h in hues)
    centre = math.degrees(math.atan2(sy, sx)) % 360.0
    offsets = sorted(((h - centre + 180.0) % 360.0) - 180.0 for h in hues)
    return {"centre": round(centre, 1), "low": round((centre + _percentile(offsets, 5)) % 360.0, 1),
            "high": round((centre + _percentile(offsets, 95)) % 360.0, 1),
            "coloured_pct": round(100.0 * len(hues) / len(pixels[::step]), 1)}


def validate_points(points: Any) -> list[tuple[float, float]]:
    if points is None:
        return []
    if not isinstance(points, list) or len(points) > 30:
        raise ValueError("points must be a list of up to 30 [x, y] pairs")
    out = []
    for point in points:
        if (not isinstance(point, (list, tuple)) or len(point) != 2
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not 0.0 <= v <= 1.0 for v in point)):
            raise ValueError("each point must be [x, y] with values from 0 to 1 (fractions of the preview)")
        out.append((float(point[0]), float(point[1])))
    return out


def validate_regions(regions: Any) -> list[overlay.Region]:
    if regions is None:
        return []
    if not isinstance(regions, list) or len(regions) > 12:
        raise ValueError("regions must be a list of up to 12 [x0, y0, x1, y1] boxes")
    return [overlay.validate_region(region) for region in regions]


def _assessment(stats: dict[str, Any], colour: dict[str, Any]) -> list[str]:
    tone, notes = stats["luminance"], []
    if stats["clipped_highlights_pct"] >= 1.0:
        notes.append(f"highlights are clipped in {stats['clipped_highlights_pct']}% of the picture")
    if stats["clipped_shadows_pct"] >= 2.0:
        notes.append(f"shadows are crushed to black in {stats['clipped_shadows_pct']}% of the picture")
    if tone["p50"] < 25:
        notes.append(f"dark overall (median {tone['p50']}; a typical photo sits around 40-55)")
    elif tone["p50"] > 70:
        notes.append(f"bright overall (median {tone['p50']}; a typical photo sits around 40-55)")
    if tone["p99"] < 75:
        notes.append(f"no real highlights (brightest tones reach only {tone['p99']}): flat or underexposed")
    if tone["p1"] > 20:
        notes.append(f"no real blacks (darkest tones are {tone['p1']}): hazy or low contrast")
    if tone["p95"] - tone["p5"] < 35:
        notes.append("narrow tonal range: low contrast")
    if colour["chroma"] >= 12 and colour["hue"] is not None:
        notes.append(f"the average colour is not neutral (hue {colour['hue']}, chroma {colour['chroma']}): "
                     "a colour cast, or a scene dominated by one colour")
    return notes


def measure(image: Image.Image, points: list[tuple[float, float]], regions: list[overlay.Region]
            ) -> dict[str, Any]:
    """Whole-picture tone statistics plus the colour at each point and inside each region."""
    image = image.convert("RGB")
    small = image.copy()
    small.thumbnail((_STATS_SIDE, _STATS_SIDE))
    pixels = _pixels(small)
    overall = _tone_stats(pixels, detailed=True)
    overall["average_colour"] = _mean_colour(pixels)
    result: dict[str, Any] = {"overall": overall, "assessment": _assessment(overall, overall["average_colour"])}

    width, height = image.size
    reach = max(round(0.004 * width), 1)       # a point is the average of a small patch around it
    if points:
        result["points"] = []
        for x, y in points:
            px, py = min(int(x * width), width - 1), min(int(y * height), height - 1)
            box = (max(px - reach, 0), max(py - reach, 0), min(px + reach + 1, width), min(py + reach + 1, height))
            result["points"].append({"x": x, "y": y, **_mean_colour(_pixels(image.crop(box)))})
    if regions:
        result["regions"] = []
        for x0, y0, x1, y1 in regions:
            box = (int(x0 * width), int(y0 * height), max(int(x1 * width), int(x0 * width) + 1),
                   max(int(y1 * height), int(y0 * height) + 1))
            area = image.crop(box)
            area.thumbnail((_STATS_SIDE, _STATS_SIDE))
            area_pixels = _pixels(area)
            entry = {"region": [x0, y0, x1, y1], **_tone_stats(area_pixels, detailed=False),
                     "average_colour": _mean_colour(area_pixels)}
            spread = _hue_spread(area_pixels)
            if spread:
                entry["hue_range"] = spread
            result["regions"].append(entry)
    return result
