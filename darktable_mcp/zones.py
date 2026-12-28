"""The color zones module (`colorzones`): its three curves, read and written in a sidecar.

Layout of dt_iop_colorzones_params_t, version 5 (darktable 5.6.0, src/iop/colorzones.c), 520 bytes:
what the curves select by (0 lightness, 1 chroma, 2 hue), three curves (lightness, chroma, hue) of
20 nodes each (x, y as floats, 0..1), the number of nodes used per curve, the interpolation per
curve, the "mix" strength, the process mode (0 smooth, 1 strong) and the spline version.

A curve's x is the selecting value (lightness / 100, chroma / 128 (/ 181 in strong mode), or the Lab
hue as a fraction of a turn); its y is the change, 0.5 meaning none: lightness is multiplied by 2^(4 (y - 0.5)), chroma by
2 y, and the hue turns by y - 0.5 of a full turn.
"""

from __future__ import annotations

import math
import struct
from typing import Any

from . import masks
from .masks import MaskError

OPERATION = "colorzones"
MODVERSION = 5
MAX_NODES = 20
MAX_POINTS = 6                       # each point takes up to three nodes
_PARAMS = struct.Struct("<i120f3i3if2i")
SELECT_BY = {"lightness": 0, "chroma": 1, "hue": 2}
_SELECT_NAMES = {number: name for name, number in SELECT_BY.items()}
CURVES = {"lightness": 0, "saturation": 1, "hue_shift": 2}
MONOTONE = 2                         # monotone hermite: the curve never overshoots its points
SPLINES_V2 = 1
_NODES, _COUNTS, _TYPES, _STRENGTH, _MODE, _SPLINES = 1, 121, 124, 127, 128, 129
DEFAULT_WIDTH = {"hue": 30.0, "lightness": 15.0, "chroma": 15.0}
WIDTH_LIMITS = {"hue": (5.0, 120.0), "lightness": (2.0, 50.0), "chroma": (2.0, 50.0)}
AMOUNT_LIMIT = {"lightness": 2.0, "saturation": 100.0, "hue_shift": 180.0}
MIN_GAP = 0.004                      # darktable keeps nodes at least 0.0025 apart
HUES = {"red": 0, "orange": 30, "skin": 25, "yellow": 60, "lime": 90, "green": 120, "foliage": 110, "grass": 110,
        "teal": 165, "cyan": 180, "sky": 215, "blue": 240, "purple": 275, "violet": 275, "magenta": 300, "pink": 330}


def _lab_hue(rgb: tuple[float, float, float]) -> float:
    """Hue (fraction of a turn) of an sRGB colour in CIE Lab (D50), as darktable's Lab modules see it."""
    r, g, b = (masks._srgb_decode(c) for c in rgb)
    x = (0.4360747 * r + 0.3850649 * g + 0.1430804 * b) / 0.9642
    y = 0.2225045 * r + 0.7168786 * g + 0.0606169 * b
    z = (0.0139322 * r + 0.0971045 * g + 0.7141733 * b) / 0.8249

    def f(t: float) -> float:
        return t ** (1 / 3) if t > 216 / 24389 else (24389 / 27 * t + 16) / 116

    return (math.atan2(200.0 * (f(y) - f(z)), 500.0 * (f(x) - f(y))) / (2.0 * math.pi)) % 1.0


_HUE_TABLE: list[float] = []


def _hue_table() -> list[float]:
    """Lab hue (unwrapped, increasing) for each whole degree of the colour wheel, plus a closing entry."""
    if not _HUE_TABLE:
        values = [_lab_hue(masks._wheel_rgb(float(degree))) for degree in range(360)]
        unwrapped = [values[0]]
        for value in values[1:]:
            unwrapped.append(unwrapped[-1] + ((value - unwrapped[-1]) % 1.0))
        unwrapped.append(unwrapped[0] + 1.0)
        _HUE_TABLE.extend(unwrapped)
    return _HUE_TABLE


def hue_param(degrees: float) -> float:
    """Colour wheel degrees (0 red, 120 green, 240 blue) -> the module's hue position, 0..1."""
    table = _hue_table()
    degrees %= 360.0
    index = min(int(degrees), 359)
    return (table[index] + (table[index + 1] - table[index]) * (degrees - index)) % 1.0


def hue_degrees(param: float) -> float:
    table = _hue_table()
    value = param if param >= table[0] else param + 1.0
    lo, hi = 0, 360
    while hi - lo > 1:
        mid = (lo + hi) // 2
        lo, hi = (mid, hi) if table[mid] <= value else (lo, mid)
    span = table[lo + 1] - table[lo]
    return (lo + ((value - table[lo]) / span if span else 0.0)) % 360.0


def _to_y(curve: str, amount: float) -> float:
    if curve == "lightness":
        return 0.5 + amount / 4.0
    if curve == "saturation":
        return 0.5 * (1.0 + amount / 100.0)
    return 0.5 + amount / 360.0


def _from_y(curve: str, y: float) -> float:
    if curve == "lightness":
        return (y - 0.5) * 4.0
    if curve == "saturation":
        return (2.0 * y - 1.0) * 100.0
    return (y - 0.5) * 360.0


def _scale(select_by: str, strong: bool) -> float:
    """What x = 1 stands for: lightness 100, or Lab chroma 128 (128 * sqrt(2) in strong mode)."""
    if select_by == "lightness":
        return 100.0
    return 128.0 * math.sqrt(2.0) if strong else 128.0


def _to_x(select_by: str, at: float, strong: bool = False) -> float:
    return hue_param(at) if select_by == "hue" else at / _scale(select_by, strong)


def _from_x(select_by: str, x: float, strong: bool = False) -> float:
    return hue_degrees(x) if select_by == "hue" else x * _scale(select_by, strong)


def clean_points(curve: str, select_by: str, points: Any) -> list[tuple[float, float]]:
    """Validate [[at, amount], ...] for one curve. `at` may be a colour name when selecting by hue.
    Returns (at, amount) pairs; an empty list means a flat curve. Raises ValueError."""
    unit = {"lightness": "EV", "saturation": "percent", "hue_shift": "degrees"}[curve]
    limit = AMOUNT_LIMIT[curve]
    if not isinstance(points, list):
        raise ValueError(f"{curve} must be a list of [at, amount] pairs, or [] for no change")
    if len(points) > MAX_POINTS:
        raise ValueError(f"{curve}: at most {MAX_POINTS} points")
    cleaned = []
    for point in points:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ValueError(f"{curve}: each point must be [at, amount]")
        at, amount = point
        if isinstance(at, str):
            name = at.strip().lower()
            if select_by != "hue" or name not in HUES:
                raise ValueError(f"{curve}: '{at}' is not a position; " + (
                    f"colour names are {sorted(HUES)}" if select_by == "hue" else "give a number from 0 to 100"))
            at = float(HUES[name])
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or v != v for v in (at, amount)):
            raise ValueError(f"{curve}: each point must be [at, amount] with numbers")
        top = 360.0 if select_by == "hue" else 100.0
        if not 0.0 <= at <= top:
            raise ValueError(f"{curve}: position {at:g} is outside 0-{top:g}")
        if abs(amount) > limit:
            raise ValueError(f"{curve}: amount {amount:g} is outside -{limit:g} to {limit:g} {unit}")
        cleaned.append((float(at) % 360.0 if select_by == "hue" else float(at), float(amount)))
    return cleaned


def clean_width(select_by: str, width: Any) -> float:
    if width is None:
        return DEFAULT_WIDTH[select_by]
    low, high = WIDTH_LIMITS[select_by]
    if isinstance(width, bool) or not isinstance(width, (int, float)) or not low <= width <= high:
        raise ValueError(f"width must be a number from {low:g} to {high:g} when selecting by {select_by}")
    return float(width)


def _distance(a: float, b: float, around: bool) -> float:
    d = abs(a - b)
    return min(d, 1.0 - d) if around else d


def build_nodes(curve: str, select_by: str, points: list[tuple[float, float]], width: float,
                strong: bool = False) -> list[tuple[float, float]]:
    """Curve nodes (x, y in 0..1) for the points: each point is a node, with a "no change" node
    `width` away on each side unless another point is nearer than that. Raises ValueError."""
    around = select_by == "hue"
    if not points:
        return [(0.25, 0.5), (0.75, 0.5)] if around else [(0.0, 0.5), (1.0, 0.5)]
    # (x, y, reach to the left, reach to the right); the module's hue scale is not the colour wheel's,
    # so the width is measured on the wheel and comes out uneven on the module's scale
    if around:
        peaks = [(hue_param(at), _to_y(curve, amount), (hue_param(at) - hue_param(at - width)) % 1.0,
                  (hue_param(at + width) - hue_param(at)) % 1.0) for at, amount in points]
    else:
        span = width / _scale(select_by, strong)
        peaks = [(min(1.0, _to_x(select_by, at, strong)), _to_y(curve, amount), span, span) for at, amount in points]
    for i, peak in enumerate(peaks):
        for other in peaks[i + 1:]:
            if _distance(peak[0], other[0], around) < 2 * MIN_GAP:
                raise ValueError(f"{curve}: two points are at (nearly) the same position")
    nodes = [(peak[0], peak[1]) for peak in peaks]

    def free(position: float) -> bool:
        """No point claims this position, and no node sits on it already."""
        for x, _y, left, right in peaks:
            offset = (position - x + 0.5) % 1.0 - 0.5 if around else position - x
            if -left * 0.999 < offset < right * 0.999:
                return False
        return all(_distance(position, nx, around) >= 2 * MIN_GAP for nx, _ny in nodes)

    for x, _y, left, right in peaks:
        for anchor in (x - left, x + right):
            if around:
                anchor %= 1.0
            elif not 0.0 <= anchor <= 1.0:
                continue
            if free(anchor):
                nodes.append((anchor, 0.5))
    if not around:
        for end in (0.0, 1.0):                     # outside the points the curve returns to "no change"
            if free(end):
                nodes.append((end, 0.5))
    nodes.sort()
    if len(nodes) < 2:
        nodes.append(((nodes[0][0] + 0.5) % 1.0, 0.5))
        nodes.sort()
    if len(nodes) > MAX_NODES:
        raise ValueError(f"{curve}: too many points for one curve")
    return nodes


def _unpack(item: masks.HistoryItem) -> list[Any]:
    if item.modversion != MODVERSION or len(item.params) != _PARAMS.size:
        raise MaskError("unsupported_module_version",
                        f"this photo's color zones is stored as version {item.modversion} "
                        f"({len(item.params)} bytes); only version {MODVERSION} of darktable 5.6 is understood")
    return list(_PARAMS.unpack(item.params))


def _curve_nodes(values: list[Any], index: int) -> list[tuple[float, float]]:
    count = max(0, min(MAX_NODES, values[_COUNTS + index]))
    start = _NODES + index * MAX_NODES * 2
    return [(values[start + 2 * k], values[start + 2 * k + 1]) for k in range(count)]


def _set_curve(values: list[Any], index: int, nodes: list[tuple[float, float]]) -> None:
    start = _NODES + index * MAX_NODES * 2
    flat = [0.0] * (MAX_NODES * 2)
    for k, (x, y) in enumerate(nodes):
        flat[2 * k], flat[2 * k + 1] = x, min(1.0, max(0.0, y))
    values[start:start + MAX_NODES * 2] = flat
    values[_COUNTS + index] = len(nodes)
    values[_TYPES + index] = MONOTONE


def _describe(values: list[Any], enabled: bool) -> dict[str, Any]:
    select_by = _SELECT_NAMES.get(values[0], "hue")
    strong = values[_MODE] == 1
    result: dict[str, Any] = {"module": OPERATION, "enabled": enabled, "select_by": select_by}
    mix = 1.0 + values[_STRENGTH] / 100.0
    for curve, index in CURVES.items():
        points = []
        for x, y in _curve_nodes(values, index):
            y = 0.5 + (y - 0.5) * mix                       # as darktable applies it with its "mix" slider
            if abs(y - 0.5) > 1e-4:
                points.append([round(_from_x(select_by, x, strong), 1), round(_from_y(curve, y), 2)])
        result[curve] = points
    result["strong"] = strong
    if abs(values[_STRENGTH]) > 1e-6:
        result["mix"] = round(values[_STRENGTH], 1)
    return result


def read(sidecar: masks.Sidecar) -> dict[str, Any]:
    item = sidecar.latest(OPERATION)
    if item is None:
        return {"module": OPERATION, "enabled": False, "select_by": "hue", "lightness": [], "saturation": [],
                "hue_shift": [], "strong": False, "note": "color zones has not been used on this photo"}
    return _describe(_unpack(item), item.enabled)


def write(sidecar: masks.Sidecar, select_by: str, curves: dict[str, list[tuple[float, float]]], width: float,
          strong: bool | None = None) -> dict[str, Any]:
    """Replace the curves given; the others are kept, unless they selected by something else or were
    drawn with darktable's older splines, in which case they are made flat."""
    item = sidecar.latest(OPERATION)
    if item is None:
        raise MaskError("not_in_edit", "color zones is not part of this photo's edit yet")
    values = _unpack(item)
    was_strong = values[_MODE] == 1
    if strong is not None:
        values[_MODE] = 1 if strong else 0
    now_strong = values[_MODE] == 1
    built = {curve: build_nodes(curve, select_by, points, width, now_strong) for curve, points in curves.items()}
    reset = []
    incompatible = (values[0] != SELECT_BY[select_by] or values[_SPLINES] != SPLINES_V2 or abs(values[_STRENGTH]) > 1e-6
                    or (select_by == "chroma" and was_strong != now_strong))
    for curve, index in CURVES.items():
        if curve in built:
            _set_curve(values, index, built[curve])
        elif incompatible:
            if any(abs(y - 0.5) > 1e-4 for _x, y in _curve_nodes(values, index)):
                reset.append(curve)
            _set_curve(values, index, build_nodes(curve, select_by, [], width))
    values[0] = SELECT_BY[select_by]
    values[_STRENGTH] = 0.0
    values[_SPLINES] = SPLINES_V2
    attributes = masks._entry_attributes(item)
    attributes["params"] = masks.encode_blob(_PARAMS.pack(*values))
    attributes["enabled"] = "1"
    num = sidecar.append_history(attributes, sidecar.forms())
    result = {**_describe(values, True), "changed": list(curves), "history_item": num}
    if reset:
        result["note"] = (f"the {' and '.join(reset)} curve was made flat: it was drawn for a different selection "
                          f"or with settings this tool does not keep")
    return result
