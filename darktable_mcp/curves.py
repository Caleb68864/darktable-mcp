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


AB_LIMIT = 128.0   # the a and b axes run from -128 to 128
AB_MIN_GAP = 1.0
LAB_INDEPENDENT = 0  # "Lab, independent channels": the a and b curves are used
COLOR_AXES = ("a", "b")


def clean_points(points: Any, low: float = 0.0, high: float = 100.0, gap: float = MIN_GAP
                 ) -> list[tuple[float, float]]:
    """Validate [[input, output], ...] (lightness 0-100 unless another range is given) and anchor the
    ends on the diagonal. Raises ValueError."""
    if not isinstance(points, list) or not points:
        raise ValueError("points must be a list of [input, output] pairs, e.g. [[25, 20], [75, 82]]")
    cleaned = []
    for point in points:
        if (not isinstance(point, (list, tuple)) or len(point) != 2
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) or v != v for v in point)):
            raise ValueError(f"each point must be [input, output], two numbers from {low:g} to {high:g}")
        x, y = float(point[0]), float(point[1])
        if not (low <= x <= high and low <= y <= high):
            raise ValueError(f"point [{point[0]}, {point[1]}] is outside {low:g} to {high:g}")
        cleaned.append((x, y))
    cleaned.sort()
    if cleaned[0][0] > low:
        cleaned.insert(0, (low, low))          # the low end stays unless a point at that input says otherwise
    if cleaned[-1][0] < high:
        cleaned.append((high, high))           # and so does the high end
    for (x0, _y0), (x1, _y1) in zip(cleaned, cleaned[1:]):
        if x1 - x0 < gap:
            raise ValueError(f"two points have (nearly) the same input, {x0:g} and {x1:g}: keep inputs at least "
                             f"{gap:g} apart")
    if len(cleaned) > MAX_NODES:
        raise ValueError(f"too many points: at most {MAX_NODES} including the two ends")
    return cleaned


def clean_color_points(points: Any) -> list[tuple[float, float]]:
    """The same for an a or b curve: [[input, output], ...] from -128 to 128."""
    return clean_points(points, -AB_LIMIT, AB_LIMIT, AB_MIN_GAP)


def _color_points(values: list[Any], channel: int) -> list[list[float]]:
    base = 2 * MAX_NODES * channel
    return [[round(256.0 * values[base + 2 * k] - AB_LIMIT, 2), round(256.0 * values[base + 2 * k + 1] - AB_LIMIT, 2)]
            for k in range(values[120 + channel])]


def _straight(nodes: list[list[float]]) -> bool:
    return all(abs(x - y) < 0.01 for x, y in nodes)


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
    color = {name: _color_points(values, channel) for channel, name in enumerate(COLOR_AXES, start=1)}
    used = values[126] == LAB_INDEPENDENT
    result = {"module": OPERATION, "enabled": enabled, "points": nodes, **color,
              "interpolation": _INTERPOLATION_NAMES.get(values[123], str(values[123])),
              "color_space": _SPACES.get(values[126], str(values[126])),
              "is_straight": _straight(nodes) and (not used or all(_straight(color[name]) for name in COLOR_AXES))}
    if not used and not all(_straight(color[name]) for name in COLOR_AXES):
        result["color_note"] = ("the a and b curves are stored but not used: the module is not in "
                                "\"Lab, independent channels\"")
    return result


def _item(sidecar: masks.Sidecar) -> masks.HistoryItem:
    item = sidecar.latest(OPERATION)
    if item is None:
        raise MaskError("not_in_edit", "the tone curve is not part of this photo's edit yet")
    return item


def read_curve(sidecar: masks.Sidecar) -> dict[str, Any]:
    item = sidecar.latest(OPERATION)
    if item is None:
        ends = [[-AB_LIMIT, -AB_LIMIT], [AB_LIMIT, AB_LIMIT]]
        return {"module": OPERATION, "enabled": False, "points": [[0.0, 0.0], [100.0, 100.0]],
                "a": ends, "b": ends, "is_straight": True, "note": "the tone curve has not been used on this photo"}
    return _describe(_unpack(item), item.enabled)


def write_curve(sidecar: masks.Sidecar, points: list[tuple[float, float]] | None, interpolation: str = "smooth",
                a: list[tuple[float, float]] | None = None, b: list[tuple[float, float]] | None = None
                ) -> dict[str, Any]:
    """Replace the curves given (lightness `points`, colour axes `a` and `b`); the others are kept.

    While both colour curves are straight the colour space is "Lab, linked channels": the curve means
    lightness in, lightness out, and saturation follows. As soon as one of them bends the module has
    to be in "Lab, independent channels" (darktable ignores the a and b curves otherwise), where the
    lightness curve changes lightness alone."""
    if interpolation not in INTERPOLATIONS:
        raise MaskError("bad_interpolation", f"interpolation must be one of {sorted(INTERPOLATIONS)}")
    item = _item(sidecar)
    values = _unpack(item)
    was_used = values[126] == LAB_INDEPENDENT
    dropped = []
    if points is not None:
        for k in range(MAX_NODES):
            x, y = points[k] if k < len(points) else (0.0, 0.0)
            values[2 * k], values[2 * k + 1] = x / 100.0, y / 100.0
        values[120] = len(points)
        values[123] = INTERPOLATIONS[interpolation]
    for channel, (name, given) in enumerate(zip(COLOR_AXES, (a, b)), start=1):
        if given is None:
            if was_used or _straight(_color_points(values, channel)):
                continue
            given = [(-AB_LIMIT, -AB_LIMIT), (AB_LIMIT, AB_LIMIT)]     # stored but never in effect
            dropped.append(name)
        base = 2 * MAX_NODES * channel
        for k in range(MAX_NODES):
            x, y = given[k] if k < len(given) else (-AB_LIMIT, -AB_LIMIT)
            values[base + 2 * k], values[base + 2 * k + 1] = (x + AB_LIMIT) / 256.0, (y + AB_LIMIT) / 256.0
        values[120 + channel] = len(given)
        values[123 + channel] = INTERPOLATIONS[interpolation]
    bent = [name for channel, name in enumerate(COLOR_AXES, start=1) if not _straight(_color_points(values, channel))]
    values[126] = LAB_INDEPENDENT if bent else LAB_LINKED
    values[127] = 0            # no named preset: the curve is custom
    attributes = masks._entry_attributes(item)
    attributes["params"] = masks.encode_blob(_PARAMS.pack(*values))
    attributes["enabled"] = "1"
    num = sidecar.append_history(attributes, sidecar.forms())
    result = {**_describe(values, True), "history_item": num}
    if bent:
        result["note"] = ("a colour curve is in use, so the module works in \"Lab, independent channels\": the "
                          "lightness curve changes lightness alone, saturation no longer follows it")
    if dropped:
        result["dropped"] = (f"the {' and '.join(dropped)} curve stored before was not in use (the module was in "
                             f"another colour space) and was made straight")
    return result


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
RGB_LINKED = 0
PRESERVE = ["none", "luminance", "max RGB", "average RGB", "sum RGB", "norm RGB", "basic power"]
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
        result["all_channels"] = result["red"]
        result["preserve_colors"] = PRESERVE[values[128]] if 0 <= values[128] < len(PRESERVE) else str(values[128])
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


def write_rgb_linked(sidecar: masks.Sidecar, points: list[tuple[float, float]] | None,
                     interpolation: str = "smooth", preserve_colors: str | None = None) -> dict[str, Any]:
    """One curve for all three channels ("RGB, linked channels"), with middle grey at 50 and the module
    placed after the tone mapper. `points=None` keeps the linked curve and changes only how colours
    are preserved. Curves of the separate channels are replaced: darktable ignores them in this mode."""
    if interpolation not in INTERPOLATIONS:
        raise MaskError("bad_interpolation", f"interpolation must be one of {sorted(INTERPOLATIONS)}")
    if preserve_colors is not None and preserve_colors not in PRESERVE:
        raise MaskError("bad_preserve_colors", f"preserve_colors must be one of {PRESERVE}")
    item = sidecar.latest(RGB_OPERATION)
    if item is None:
        raise MaskError("not_in_edit", "the rgb curve is not part of this photo's edit yet")
    values = _rgb_unpack(item)
    same_setup = values[126] == RGB_LINKED and bool(values[127])
    if points is None:
        if not same_setup:
            raise MaskError("bad_arguments", "preserve_colors only applies to the one curve for all channels: "
                            "give all_channels as well")
        points = [tuple(point) for point in _channel_points(values, 0)]
        kind = values[123]
    else:
        kind = INTERPOLATIONS[interpolation]
    replaced = [name for channel, name in enumerate(CHANNELS)
                if (not same_setup or channel > 0)
                and any(abs(x - y) >= 0.01 for x, y in _channel_points(values, channel))]
    _set_channel(values, 0, points, kind)
    for channel in (1, 2):
        _set_channel(values, channel, _STRAIGHT, INTERPOLATIONS["smooth"])
    values[126] = RGB_LINKED
    values[127] = 1
    if preserve_colors is not None:
        values[128] = PRESERVE.index(preserve_colors)
    moved = _move_after_tone_mapper(sidecar)
    attributes = masks._entry_attributes(item)
    attributes["params"] = masks.encode_blob(_RGB_PARAMS.pack(*values))
    attributes["enabled"] = "1"
    num = sidecar.append_history(attributes, sidecar.forms())
    result = {**_rgb_describe(values, True), "position": _rgb_position(sidecar), "history_item": num}
    result["note"] = "one curve is applied to all three channels"
    if moved:
        result["moved"] = "the rgb curve module was placed after the tone mapper in the pipeline"
    if result["position"] != "after the tone mapper":
        result["position_note"] = ("this photo's module order could not be read, so the module was left where it "
                                   "is; if it runs before the tone mapper the curve acts much more strongly")
    if replaced:
        result["replaced"] = (f"the {' and '.join(replaced)} curve set before was replaced by the one curve for "
                              f"all channels")
    return result
