"""The rgb levels module (`rgblevels`): black, grey and white points, through the sidecar (the three
points are drag handles in darktable, with no slider an action could reach).

Layout of dt_iop_rgblevels_params_t, version 1 (darktable 5.6.0, src/iop/rgblevels.c), 44 bytes:
mode (0 = the three channels linked, using the first set of points; 1 = independent), preserve
colors, then for red, green and blue the black, grey and white point (0 to 1, in the module's
working space). A value at or below black becomes 0, white becomes 1 (brighter values go above 1), and between them
((value - black) / (white - black)) ** gamma with gamma = 10 ** ((grey - middle) / half the
distance), so grey in the middle of black and white changes nothing and grey nearer to black
brightens the midtones.
"""

from __future__ import annotations

import struct
from typing import Any

from . import masks
from .masks import MaskError

OPERATION = "rgblevels"
MODVERSION = 1
_PARAMS = struct.Struct("<2i9f")
CHANNELS = ["all", "red", "green", "blue"]
PRESERVE = ["none", "luminance", "max RGB", "average RGB", "sum RGB", "norm RGB", "basic power"]
MIN_GAP = 0.01                  # smallest distance between neighbouring points


def _point(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or not 0 <= value <= 1:
        raise MaskError("bad_levels", f"{name} must be a number from 0 to 1")
    return float(value)


def _unpack(item: masks.HistoryItem) -> list[Any]:
    if item.modversion != MODVERSION or len(item.params) != _PARAMS.size:
        raise MaskError("unsupported_module_version",
                        f"this photo's rgb levels is stored as version {item.modversion} ({len(item.params)} "
                        f"bytes); only version {MODVERSION} of darktable 5.6 is understood")
    return list(_PARAMS.unpack(item.params))


def _points(values: list[Any], index: int) -> dict[str, float]:
    black, grey, white = (round(float(v), 4) for v in values[2 + 3 * index:5 + 3 * index])
    return {"black": black, "grey": grey, "white": white}


def _describe(values: list[Any], enabled: bool) -> dict[str, Any]:
    result: dict[str, Any] = {"module": OPERATION, "enabled": enabled}
    if values[0] == 0:
        result.update(mode="linked", all=_points(values, 0),
                      preserve_colors=PRESERVE[values[1]] if 0 <= values[1] < len(PRESERVE) else str(values[1]))
    else:
        result.update(mode="independent", red=_points(values, 0), green=_points(values, 1), blue=_points(values, 2))
    return result


def read(sidecar: masks.Sidecar) -> dict[str, Any]:
    item = sidecar.latest(OPERATION)
    if item is None:
        return {"module": OPERATION, "enabled": False, "mode": "linked",
                "all": {"black": 0.0, "grey": 0.5, "white": 1.0}, "note": "rgb levels has not been used on this photo"}
    return _describe(_unpack(item), item.enabled)


def place(current: tuple[float, float, float], black: float | None, grey: float | None, white: float | None
          ) -> tuple[float, float, float]:
    """The three points after a change. A point not given is kept, except that grey keeps its place
    BETWEEN black and white (as when dragging in darktable) when only they move. Raises MaskError."""
    old_black, old_grey, old_white = current
    share = (old_grey - old_black) / (old_white - old_black) if old_white > old_black else 0.5
    new_black = old_black if black is None else _point("black", black)
    new_white = old_white if white is None else _point("white", white)
    if new_white - new_black < 2 * MIN_GAP:
        raise MaskError("bad_levels", f"white ({new_white:g}) must be at least {2 * MIN_GAP:g} above black ({new_black:g})")
    new_grey = new_black + share * (new_white - new_black) if grey is None else _point("grey", grey)
    if not new_black + MIN_GAP <= new_grey <= new_white - MIN_GAP:
        if grey is None:
            new_grey = min(max(new_grey, new_black + MIN_GAP), new_white - MIN_GAP)
        else:
            raise MaskError("bad_levels", f"grey ({new_grey:g}) must lie between black ({new_black:g}) and white "
                                          f"({new_white:g}), at least {MIN_GAP:g} away from each")
    return new_black, new_grey, new_white


def write(sidecar: masks.Sidecar, channel: str = "all", black: float | None = None, grey: float | None = None,
          white: float | None = None, preserve_colors: str | None = None) -> dict[str, Any]:
    if channel not in CHANNELS:
        raise MaskError("bad_channel", f"channel must be one of {CHANNELS}")
    if preserve_colors is not None and preserve_colors not in PRESERVE:
        raise MaskError("bad_preserve_colors", f"preserve_colors must be one of {PRESERVE}")
    item = sidecar.latest(OPERATION)
    if item is None:
        raise MaskError("not_in_edit", "rgb levels is not part of this photo's edit yet")
    values = _unpack(item)
    note = None
    if channel == "all":
        if values[0] != 0:
            note = "the separate red, green and blue points were replaced by one set for all three"
        values[0] = 0
        values[2:5] = place(tuple(values[2:5]), black, grey, white)
        values[5:8] = values[8:11] = values[2:5]
    else:
        if values[0] == 0:
            values[5:8] = values[8:11] = values[2:5]         # start the other channels from the linked points
        values[0] = 1
        start = 2 + 3 * (CHANNELS.index(channel) - 1)
        values[start:start + 3] = place(tuple(values[start:start + 3]), black, grey, white)
        if preserve_colors is not None:
            note = "preserve_colors only applies with channel \"all\"; it was stored but has no effect now"
    if preserve_colors is not None:
        values[1] = PRESERVE.index(preserve_colors)
    attributes = masks._entry_attributes(item)
    attributes["params"] = masks.encode_blob(_PARAMS.pack(*values))
    attributes["enabled"] = "1"
    num = sidecar.append_history(attributes, sidecar.forms())
    result = {**_describe(values, True), "history_item": num}
    if note:
        result["note"] = note
    return result
