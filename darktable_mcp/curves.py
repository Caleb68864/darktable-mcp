"""The tone curve module (`tonecurve`): reading and writing its lightness curve in a sidecar.

Layout of dt_iop_tonecurve_params_t, version 5 (darktable 5.6.0, src/iop/tonecurve.c), 520 bytes:
three curves (L, a, b) of 20 nodes each (x, y as floats, 0..1), the number of nodes used per curve,
the interpolation per curve, the colour space mode, a preset number, an "unbound a/b" flag and the
colour preservation norm.
"""

from __future__ import annotations

import struct
from typing import Any

from . import masks
from .masks import MaskError

OPERATION = "tonecurve"
MODVERSION = 5
MAX_NODES = 20
_PARAMS = struct.Struct("<120f3i3i4i")
# darktable's curve types (common/curve_tools.h)
INTERPOLATIONS = {"smooth": 2, "cubic": 0, "catmull-rom": 1}   # 2 = monotone hermite: no overshoot
_INTERPOLATION_NAMES = {number: name for name, number in INTERPOLATIONS.items()}
LAB_LINKED = 1     # "Lab, linked channels": the curve acts on lightness, saturation follows
_SPACES = {1: "Lab, linked channels", 0: "Lab, independent channels", 2: "XYZ, linked channels",
           3: "RGB, linked channels"}
MIN_GAP = 0.5      # lightness units between two points


def clean_points(points: Any) -> list[tuple[float, float]]:
    """Validate [[input, output], ...] (lightness 0-100) and anchor the ends. Raises ValueError."""
    if not isinstance(points, list) or not points:
        raise ValueError("points must be a list of [input, output] pairs, e.g. [[25, 20], [75, 82]]")
    cleaned = []
    for point in points:
        if (not isinstance(point, (list, tuple)) or len(point) != 2
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) or v != v for v in point)):
            raise ValueError("each point must be [input, output], two numbers from 0 to 100")
        x, y = float(point[0]), float(point[1])
        if not (0.0 <= x <= 100.0 and 0.0 <= y <= 100.0):
            raise ValueError(f"point [{point[0]}, {point[1]}] is outside 0-100")
        cleaned.append((x, y))
    cleaned.sort()
    if cleaned[0][0] > 0.0:
        cleaned.insert(0, (0.0, 0.0))          # black stays black unless a point at input 0 says otherwise
    if cleaned[-1][0] < 100.0:
        cleaned.append((100.0, 100.0))         # white stays white unless a point at input 100 says otherwise
    for (x0, _y0), (x1, _y1) in zip(cleaned, cleaned[1:]):
        if x1 - x0 < MIN_GAP:
            raise ValueError(f"two points have (nearly) the same input, {x0:g} and {x1:g}: keep inputs at least "
                             f"{MIN_GAP:g} apart")
    if len(cleaned) > MAX_NODES:
        raise ValueError(f"too many points: at most {MAX_NODES} including the two ends")
    return cleaned


def _unpack(item: masks.HistoryItem) -> list[Any]:
    params = item.params
    if item.modversion != MODVERSION or len(params) != _PARAMS.size:
        raise MaskError("unsupported_module_version",
                        f"this photo's tone curve is stored as version {item.modversion} ({len(params)} bytes); "
                        f"only version {MODVERSION} of darktable 5.6 is understood")
    return list(_PARAMS.unpack(params))


def _describe(values: list[Any], enabled: bool) -> dict[str, Any]:
    count = values[120]
    nodes = [[round(100.0 * values[2 * k], 2), round(100.0 * values[2 * k + 1], 2)] for k in range(count)]
    return {"module": OPERATION, "enabled": enabled, "points": nodes,
            "interpolation": _INTERPOLATION_NAMES.get(values[123], str(values[123])),
            "color_space": _SPACES.get(values[126], str(values[126])),
            "is_straight": all(abs(x - y) < 0.01 for x, y in nodes)}


def _item(sidecar: masks.Sidecar) -> masks.HistoryItem:
    item = sidecar.latest(OPERATION)
    if item is None:
        raise MaskError("not_in_edit", "the tone curve is not part of this photo's edit yet")
    return item


def read_curve(sidecar: masks.Sidecar) -> dict[str, Any]:
    item = sidecar.latest(OPERATION)
    if item is None:
        return {"module": OPERATION, "enabled": False, "points": [[0.0, 0.0], [100.0, 100.0]],
                "is_straight": True, "note": "the tone curve has not been used on this photo"}
    return _describe(_unpack(item), item.enabled)


def write_curve(sidecar: masks.Sidecar, points: list[tuple[float, float]], interpolation: str = "smooth"
                ) -> dict[str, Any]:
    """Replace the lightness curve; the a and b curves and the other settings are kept, the colour
    space is set to "Lab, linked channels" so that the curve means lightness in, lightness out."""
    if interpolation not in INTERPOLATIONS:
        raise MaskError("bad_interpolation", f"interpolation must be one of {sorted(INTERPOLATIONS)}")
    item = _item(sidecar)
    values = _unpack(item)
    for k in range(MAX_NODES):
        x, y = points[k] if k < len(points) else (0.0, 0.0)
        values[2 * k], values[2 * k + 1] = x / 100.0, y / 100.0
    values[120] = len(points)
    values[123] = INTERPOLATIONS[interpolation]
    values[126] = LAB_LINKED
    values[127] = 0            # no named preset: the curve is custom
    attributes = masks._entry_attributes(item)
    attributes["params"] = masks.encode_blob(_PARAMS.pack(*values))
    attributes["enabled"] = "1"
    num = sidecar.append_history(attributes, sidecar.forms())
    return {**_describe(values, True), "history_item": num}
