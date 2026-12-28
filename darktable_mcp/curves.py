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


# ---------------------------------------------------------------------------------------------
# The rgb curve module (`rgbcurve`): one curve per colour channel.
#
# Layout of dt_iop_rgbcurve_params_t, version 1 (darktable 5.6.0, src/iop/rgbcurve.c), 516 bytes:
# three curves (R, G, B) of 20 nodes each (x, y as floats, 0..1), the number of nodes used per curve,
# the interpolation per curve, the mode (linked / independent channels), "compensate middle grey"
# and the colour preservation norm (only used with linked channels).
# ---------------------------------------------------------------------------------------------

RGB_OPERATION = "rgbcurve"
RGB_MODVERSION = 1
_RGB_PARAMS = struct.Struct("<120f3i3i3i")
CHANNELS = ("red", "green", "blue")
RGB_INDEPENDENT = 1      # "RGB, independent channels": each channel follows its own curve
_STRAIGHT = [(0.0, 0.0), (100.0, 100.0)]


TONE_MAPPERS = ("basecurve", "filmic", "sigmoid", "agx", "filmicrgb")


def _rgb_position(sidecar: masks.Sidecar) -> str:
    try:
        order = sidecar.iop_order_list()
    except MaskError:
        return "unknown"
    if (RGB_OPERATION, 0) not in order:
        return "unknown"
    place = order.index((RGB_OPERATION, 0))
    mappers = [index for index, (op, _number) in enumerate(order) if op in TONE_MAPPERS]
    return "after the tone mapper" if not mappers or place > max(mappers) else "before the tone mapper"


def _move_after_tone_mapper(sidecar: masks.Sidecar) -> bool:
    """Put the rgb curve right after the last tone mapper in the pipeline, where the picture already
    has the brightness that is seen, so that the 0-100 scale means the same on a raw as on a JPEG.
    (In darktable's default order it sits before the tone mapper, where the same curve acted several
    times stronger on a raw in a live test.) Returns whether the order was changed."""
    if _rgb_position(sidecar) != "before the tone mapper":
        return False
    order = sidecar.iop_order_list()
    place = order.index((RGB_OPERATION, 0))
    last = max(index for index, (op, _number) in enumerate(order) if op in TONE_MAPPERS)
    order.insert(last, order.pop(place))          # after the pop, index `last` is the slot behind the mapper
    sidecar.set_iop_order_list(order)
    return True


def _rgb_unpack(item: masks.HistoryItem) -> list[Any]:
    params = item.params
    if item.modversion != RGB_MODVERSION or len(params) != _RGB_PARAMS.size:
        raise MaskError("unsupported_module_version",
                        f"this photo's rgb curve is stored as version {item.modversion} ({len(params)} bytes); "
                        f"only version {RGB_MODVERSION} of darktable 5.6 is understood")
    return list(_RGB_PARAMS.unpack(params))


def _channel_points(values: list[Any], channel: int) -> list[list[float]]:
    base = 2 * MAX_NODES * channel
    return [[round(100.0 * values[base + 2 * k], 2), round(100.0 * values[base + 2 * k + 1], 2)]
            for k in range(values[120 + channel])]


def _set_channel(values: list[Any], channel: int, points: list[tuple[float, float]], interpolation: int) -> None:
    base = 2 * MAX_NODES * channel
    for k in range(MAX_NODES):
        x, y = points[k] if k < len(points) else (0.0, 0.0)
        values[base + 2 * k], values[base + 2 * k + 1] = x / 100.0, y / 100.0
    values[120 + channel] = len(points)
    values[123 + channel] = interpolation


def _rgb_describe(values: list[Any], enabled: bool) -> dict[str, Any]:
    independent = values[126] == RGB_INDEPENDENT
    result: dict[str, Any] = {"module": RGB_OPERATION, "enabled": enabled}
    for channel, name in enumerate(CHANNELS):
        result[name] = _channel_points(values, channel)
    result["mode"] = "RGB, independent channels" if independent else "RGB, linked channels"
    result["middle_grey_at_50"] = bool(values[127])
    result["is_straight"] = all(abs(x - y) < 0.01
                                for name in (CHANNELS if independent else CHANNELS[:1]) for x, y in result[name])
    if not independent:
        result["note"] = ("the module is in linked mode: the red curve is applied to all three channels "
                          "and the green and blue curves are ignored")
    return result


def read_rgb_curve(sidecar: masks.Sidecar) -> dict[str, Any]:
    item = sidecar.latest(RGB_OPERATION)
    if item is None:
        straight = [[0.0, 0.0], [100.0, 100.0]]
        return {"module": RGB_OPERATION, "enabled": False, "red": straight, "green": straight, "blue": straight,
                "is_straight": True, "note": "the rgb curve has not been used on this photo"}
    return {**_rgb_describe(_rgb_unpack(item), item.enabled), "position": _rgb_position(sidecar)}


def write_rgb_curve(sidecar: masks.Sidecar, channels: dict[str, list[tuple[float, float]]],
                    interpolation: str = "smooth") -> dict[str, Any]:
    """Replace the curves of the channels given; the others are kept. The module is set to independent
    channels with middle grey at 50 and placed after the tone mapper. If it was set up differently before (linked channels, or middle
    grey not compensated) the kept curves would mean something else, so they are made straight."""
    if interpolation not in INTERPOLATIONS:
        raise MaskError("bad_interpolation", f"interpolation must be one of {sorted(INTERPOLATIONS)}")
    item = sidecar.latest(RGB_OPERATION)
    if item is None:
        raise MaskError("not_in_edit", "the rgb curve is not part of this photo's edit yet")
    values = _rgb_unpack(item)
    reset = []
    if values[126] != RGB_INDEPENDENT or not values[127]:
        for channel, name in enumerate(CHANNELS):
            if name not in channels:
                if any(abs(x - y) >= 0.01 for x, y in _channel_points(values, channel)):
                    reset.append(name)
                _set_channel(values, channel, _STRAIGHT, INTERPOLATIONS["smooth"])
    for channel, name in enumerate(CHANNELS):
        if name in channels:
            _set_channel(values, channel, channels[name], INTERPOLATIONS[interpolation])
    values[126] = RGB_INDEPENDENT
    values[127] = 1
    moved = _move_after_tone_mapper(sidecar)
    attributes = masks._entry_attributes(item)
    attributes["params"] = masks.encode_blob(_RGB_PARAMS.pack(*values))
    attributes["enabled"] = "1"
    num = sidecar.append_history(attributes, sidecar.forms())
    result = {**_rgb_describe(values, True), "changed": [name for name in CHANNELS if name in channels],
              "position": _rgb_position(sidecar), "history_item": num}
    if moved:
        result["moved"] = "the rgb curve module was placed after the tone mapper in the pipeline"
    if result["position"] != "after the tone mapper":
        result["position_note"] = ("this photo's module order could not be read, so the module was left where it "
                                   "is; if it runs before the tone mapper the curve acts much more strongly")
    if reset:
        result["note"] = (f"the module was set up differently before (linked channels or another scale), so the "
                          f"{' and '.join(reset)} curve was made straight")
    return result
