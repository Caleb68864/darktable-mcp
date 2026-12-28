"""The framing module (`borders`): a coloured border around the photo, through the sidecar. (Its
sliders did not answer through darktable's action system in the catalog probe; only "basis" did.)

Layout of dt_iop_borders_params_t, version 4 (darktable 5.6.0, src/iop/borders.c), 120 bytes:
border colour, aspect ratio of the outer frame (0 = as the image, -1 = constant border), an unused
text, orientation, border size (fraction of the basis side), horizontal and vertical position of
the picture inside the frame (each followed by an unused text), frame line size and offset, frame
line colour, the "size is the largest border" flag and the basis side.
"""

from __future__ import annotations

import struct
from typing import Any

from . import masks
from .masks import MaskError

OPERATION = "borders"
MODVERSION = 4
_PARAMS = struct.Struct("<3ff20sif f20sf20s ff3fii".replace(" ", ""))
(_COLOR, _ASPECT, _ORIENT, _SIZE, _POS_H, _POS_V, _LINE_SIZE, _LINE_OFFSET, _LINE_COLOR, _MAX_BORDER, _BASIS
 ) = (0, 3, 5, 6, 7, 9, 11, 12, 13, 16, 17)
ASPECT_IMAGE, ASPECT_CONSTANT = 0.0, -1.0
COLORS = {"white": (255, 255, 255), "black": (0, 0, 0), "grey": (128, 128, 128), "gray": (128, 128, 128),
          "light grey": (211, 211, 211), "dark grey": (64, 64, 64), "cream": (250, 244, 228)}


def clean_color(name: str, value: Any) -> tuple[float, float, float]:
    """A colour as a name, "#rrggbb" or [r, g, b] (0-255) -> three floats 0..1. Raises ValueError."""
    if isinstance(value, str):
        text = value.strip().lower()
        if text in COLORS:
            rgb = COLORS[text]
        elif len(text) == 7 and text[0] == "#" and all(c in "0123456789abcdef" for c in text[1:]):
            rgb = tuple(int(text[i:i + 2], 16) for i in (1, 3, 5))
        else:
            raise ValueError(f"{name}: use one of {sorted(COLORS)}, \"#rrggbb\" or [r, g, b] with 0-255")
    elif (isinstance(value, (list, tuple)) and len(value) == 3
          and all(not isinstance(v, bool) and isinstance(v, (int, float)) and 0 <= v <= 255 for v in value)):
        rgb = tuple(value)
    else:
        raise ValueError(f"{name}: use one of {sorted(COLORS)}, \"#rrggbb\" or [r, g, b] with 0-255")
    return tuple(v / 255.0 for v in rgb)       # type: ignore[return-value]


def clean_aspect(value: Any) -> float:
    """"border" (same border all round), "image" (outer frame shaped like the photo), "W:H" or a
    number: the shape of the OUTER frame, long side over short side, 1 to 3. Raises ValueError."""
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("border", "constant", "constant border", "even"):
            return ASPECT_CONSTANT
        if text in ("image", "photo"):
            return ASPECT_IMAGE
        try:
            if ":" in text:
                a, b = (float(part) for part in text.split(":", 1))
                ratio = max(a, b) / min(a, b)
            else:
                ratio = float(text)
        except (ValueError, ZeroDivisionError):
            raise ValueError('aspect: use "border", "image", a ratio like "3:2" or "1:1", or a number 1-3') from None
    elif not isinstance(value, bool) and isinstance(value, (int, float)):
        ratio = float(value)
    else:
        raise ValueError('aspect: use "border", "image", a ratio like "3:2" or "1:1", or a number 1-3')
    if ratio != ratio or ratio <= 0:
        raise ValueError("aspect: the ratio must be a positive number")
    if ratio < 1:
        ratio = 1 / ratio
    if ratio > 3:
        raise ValueError("aspect: the ratio can be at most 3:1")
    return ratio


def _fraction(name: str, value: Any, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or not low <= value <= high:
        raise ValueError(f"{name} must be a number from {low:g} to {high:g}")
    return float(value)


def clean(size_percent: Any = None, color: Any = None, aspect: Any = None, position: Any = None,
          line_percent: Any = None, line_color: Any = None, line_offset: Any = None) -> dict[str, Any]:
    """Validate the settings given (None = leave as it is). Raises ValueError."""
    settings: dict[str, Any] = {}
    if size_percent is not None:
        settings["size"] = _fraction("size_percent", size_percent, 0, 50) / 100.0
    if color is not None:
        settings["color"] = clean_color("color", color)
    if aspect is not None:
        settings["aspect"] = clean_aspect(aspect)
    if position is not None:
        if not isinstance(position, (list, tuple)) or len(position) != 2:
            raise ValueError("position must be [horizontal, vertical], each from 0 to 1 (0.5 = centred)")
        settings["position"] = (_fraction("position", position[0], 0, 1), _fraction("position", position[1], 0, 1))
    if line_percent is not None:
        settings["line_size"] = _fraction("line_percent", line_percent, 0, 100) / 100.0
    if line_color is not None:
        settings["line_color"] = clean_color("line_color", line_color)
    if line_offset is not None:
        settings["line_offset"] = _fraction("line_offset", line_offset, 0, 1)
    return settings


def _unpack(item: masks.HistoryItem) -> list[Any]:
    if item.modversion != MODVERSION or len(item.params) != _PARAMS.size:
        raise MaskError("unsupported_module_version",
                        f"this photo's framing is stored as version {item.modversion} ({len(item.params)} bytes); "
                        f"only version {MODVERSION} of darktable 5.6 is understood")
    return list(_PARAMS.unpack(item.params))


def photo_box(values: list[Any], width: float, height: float) -> tuple[float, float, float, float]:
    """Where the photo (width x height pixels) sits inside the framed picture: left, top, right,
    bottom as fractions of the framed picture. Follows modify_roi_out and distort_transform of
    darktable 5.6.0's borders.c."""
    in_w, in_h = max(1, round(width)), max(1, round(height))
    size, aspect, orient, basis = abs(values[_SIZE]), values[_ASPECT], values[_ORIENT], values[_BASIS]
    constant = aspect == ASPECT_CONSTANT
    if basis == 0:                                  # auto
        basis = 4 if constant else 1
    if basis == 4:                                  # longer side
        basis = 1 if in_w > in_h else 2
    elif basis == 3:                                # shorter side
        basis = 1 if in_w < in_h else 2
    by_width = basis == 1
    basis_in = in_w if by_width else in_h
    if constant:
        basis_out = round(basis_in / (1.0 - size))
        other_out = (in_h if by_width else in_w) + basis_out - basis_in
    else:
        image_aspect = in_w / in_h
        if aspect == ASPECT_IMAGE:
            aspect = image_aspect
        if orient == 0:
            if (image_aspect < 1 < aspect) or (image_aspect > 1 > aspect):
                aspect = 1 / aspect
        elif orient == 2:
            aspect = 1 / aspect if aspect < 1 else aspect
        elif orient == 1:
            aspect = 1 / aspect if aspect > 1 else aspect
        border_width = basis_in * (1.0 / (1.0 - size) - 1.0)
        if by_width and image_aspect < 1:
            by_width = False
        elif not by_width and image_aspect > 1:
            by_width = True
        if by_width and image_aspect < aspect:
            by_width = False
        elif not by_width and image_aspect > aspect:
            by_width = True
        if not by_width:
            aspect = 1 / aspect
        basis_out = round((in_w if by_width else in_h) + border_width)
        other_out = round(basis_out / aspect)
    out_w, out_h = (basis_out, other_out) if by_width else (other_out, basis_out)
    limit = 3 * max(in_w, in_h)
    out_w, out_h = min(max(out_w, 1), limit), min(max(out_h, 1), limit)
    left, top = int((out_w - in_w) * values[_POS_H]), int((out_h - in_h) * values[_POS_V])
    return left / out_w, top / out_h, (left + in_w) / out_w, (top + in_h) / out_h


def frame_of(sidecar: masks.Sidecar, width: float, height: float) -> tuple[float, float, float, float] | None:
    """`photo_box` for the frame this photo's edit has switched on; None without a frame. Raises
    MaskError for a version that is not understood."""
    item = sidecar.latest(OPERATION)
    if item is None or not item.enabled:
        return None
    return photo_box(_unpack(item), width, height)


def _rgb(values: list[Any], start: int) -> list[int]:
    return [round(255 * float(v)) for v in values[start:start + 3]]


def _describe(values: list[Any], enabled: bool) -> dict[str, Any]:
    aspect = values[_ASPECT]
    shape = "border" if aspect < 0 else "image" if aspect == 0 else round(aspect, 3)
    return {"module": OPERATION, "enabled": enabled, "size_percent": round(100 * values[_SIZE], 2),
            "color": _rgb(values, _COLOR), "aspect": shape,
            "position": [round(values[_POS_H], 3), round(values[_POS_V], 3)],
            "line_percent": round(100 * values[_LINE_SIZE], 2), "line_color": _rgb(values, _LINE_COLOR),
            "line_offset": round(values[_LINE_OFFSET], 3)}


def read(sidecar: masks.Sidecar) -> dict[str, Any]:
    item = sidecar.latest(OPERATION)
    if item is None:
        return {"module": OPERATION, "enabled": False, "note": "the photo has no frame"}
    return _describe(_unpack(item), item.enabled)


def write(sidecar: masks.Sidecar, settings: dict[str, Any]) -> dict[str, Any]:
    item = sidecar.latest(OPERATION)
    if item is None:
        raise MaskError("not_in_edit", "framing is not part of this photo's edit yet")
    values = _unpack(item)
    if "size" in settings:
        values[_SIZE] = settings["size"]
    if "color" in settings:
        values[_COLOR:_COLOR + 3] = settings["color"]
    if "aspect" in settings:
        values[_ASPECT] = settings["aspect"]
        values[_ORIENT] = 0                       # orientation follows the photo
    if "position" in settings:
        values[_POS_H], values[_POS_V] = settings["position"]
    if "line_size" in settings:
        values[_LINE_SIZE] = settings["line_size"]
    if "line_color" in settings:
        values[_LINE_COLOR:_LINE_COLOR + 3] = settings["line_color"]
    if "line_offset" in settings:
        values[_LINE_OFFSET] = settings["line_offset"]
    attributes = masks._entry_attributes(item)
    attributes["params"] = masks.encode_blob(_PARAMS.pack(*values))
    attributes["enabled"] = "1"
    num = sidecar.append_history(attributes, sidecar.forms())
    return {**_describe(values, True), "history_item": num}
