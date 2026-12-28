"""Where a module changes the picture: the difference between a render with it and one without."""

from __future__ import annotations

from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageOps, ImageStat

NOTICEABLE = 4          # 8-bit levels: below this a difference is JPEG noise or invisible
_TINT = (255, 214, 0)   # the yellow darktable uses to display a mask
_ROWS = ("top", "middle", "bottom")
_COLUMNS = ("left", "centre", "right")


def _difference(with_module: Image.Image, without: Image.Image) -> Image.Image:
    """Per pixel, the largest change in any of the three channels (mode L)."""
    red, green, blue = ImageChops.difference(with_module, without).split()
    return ImageChops.lighter(ImageChops.lighter(red, green), blue)


def _share(histogram: list[int], least: int) -> float:
    total = sum(histogram)
    return 100.0 * sum(histogram[least:]) / total if total else 0.0


def effect_map(with_module: Image.Image, without: Image.Image, label: str = "") -> tuple[Image.Image, dict[str, Any]]:
    """Compare two renders of the same frame. Returns a picture (the photo in grey, tinted yellow
    where it changed, strongest change fully yellow) and the change in numbers."""
    with_module = with_module.convert("RGB")
    without = without.convert("RGB")
    if without.size != with_module.size:
        without = without.resize(with_module.size)
    width, height = with_module.size
    diff = _difference(with_module, without)
    histogram = diff.histogram()
    largest = max((level for level, count in enumerate(histogram) if count), default=0)
    changed = diff.point(lambda level: 255 if level >= NOTICEABLE else 0)
    box = changed.getbbox()
    stats: dict[str, Any] = {
        "changed_pct": round(_share(histogram, NOTICEABLE), 1),
        "largest_change": round(100.0 * largest / 255.0, 1),
        "average_change": round(100.0 * ImageStat.Stat(diff).mean[0] / 255.0, 2),
    }
    if box is None:
        stats.update({"changed_pct": 0.0, "area": None, "where": [],
                      "finding": "this module changes nothing visible in the picture"})
    else:
        strong = max(int(round(largest / 2)), NOTICEABLE)
        stats["strongly_changed_pct"] = round(_share(histogram, strong), 1)
        stats["area"] = [round(box[0] / width, 3), round(box[1] / height, 3),
                         round(box[2] / width, 3), round(box[3] / height, 3)]
        grey_with, grey_without = with_module.convert("L"), without.convert("L")
        shift = ImageStat.Stat(grey_with, changed).mean[0] - ImageStat.Stat(grey_without, changed).mean[0]
        stats["brightness_shift"] = round(100.0 * shift / 255.0, 1)
        total = ImageStat.Stat(diff).sum[0] or 1.0
        cells = []
        for row, row_name in enumerate(_ROWS):
            for column, column_name in enumerate(_COLUMNS):
                cell = diff.crop((column * width // 3, row * height // 3,
                                  (column + 1) * width // 3, (row + 1) * height // 3))
                share = 100.0 * ImageStat.Stat(cell).sum[0] / total
                if share >= 1.0:
                    name = "centre" if (row, column) == (1, 1) else f"{row_name} {column_name}"
                    cells.append({"part": name, "share_pct": round(share, 1)})
        stats["where"] = sorted(cells, key=lambda cell: -cell["share_pct"])
        if stats["changed_pct"] >= 97.0:
            stats["finding"] = "the whole picture is changed (no mask limits this module, or the mask covers everything)"
        elif stats["changed_pct"] < 0.5:
            stats["finding"] = "only a very small part of the picture is changed"

    base = ImageOps.autocontrast(with_module.convert("L"), cutoff=1).point(lambda level: 40 + level * 150 // 255)
    picture = Image.merge("RGB", (base, base, base))
    if largest >= NOTICEABLE:
        strength = diff.point(lambda level: 0 if level < NOTICEABLE else min(255, level * 255 // largest))
        picture = Image.composite(Image.new("RGB", picture.size, _TINT), picture, strength)
    if label:
        draw = ImageDraw.Draw(picture)
        text_box = draw.textbbox((8, 6), label)
        draw.rectangle((text_box[0] - 4, text_box[1] - 3, text_box[2] + 4, text_box[3] + 3), fill=(0, 0, 0))
        draw.text((8, 6), label, fill=(255, 255, 255))
    return picture, stats
