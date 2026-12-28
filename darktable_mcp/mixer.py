"""The channel mixer of the color calibration module (`channelmixerrgb`): its R, G, B, colorfulness,
brightness and gray tabs, read and written in a sidecar. (Their sliders only answer in darktable's interface while
their tab is showing, so they are not driven through it.)

Layout of dt_iop_channelmixer_rgb_params_t, version 3 (darktable 5.6.0, src/iop/channelmixerrgb.c),
160 bytes: six rows of four floats (red, green, blue, colorfulness, brightness, grey; the fourth
float of each is unused), six "normalize" flags, then the white balance part (illuminant, sources,
adaptation, x, y, temperature), gamut compression, clipping and the algorithm version.
"""

from __future__ import annotations

import struct
from typing import Any

from . import masks
from .masks import MaskError

OPERATION = "channelmixerrgb"
MODVERSION = 3
_PARAMS = struct.Struct("<24f6i4i4f2i")
ROWS = {"red": 0, "green": 4, "blue": 8}
TUNING = {"colorfulness": 12, "brightness": 16}     # darktable's names: saturation, lightness
_GREY = 20
_NORMALIZE = {"red": 24, "green": 25, "blue": 26, "colorfulness": 27, "brightness": 28, "grey": 29}
IDENTITY = {"red": [1.0, 0.0, 0.0], "green": [0.0, 1.0, 0.0], "blue": [0.0, 0.0, 1.0]}
LIMIT = 2.0


def clean_weights(name: str, weights: Any) -> list[float]:
    """Validate [from_red, from_green, from_blue]. Raises ValueError."""
    if (not isinstance(weights, (list, tuple)) or len(weights) != 3
            or any(isinstance(w, bool) or not isinstance(w, (int, float)) or w != w for w in weights)):
        raise ValueError(f"{name} must be three numbers: [from red, from green, from blue]")
    if any(abs(w) > LIMIT for w in weights):
        raise ValueError(f"{name}: each number must be between {-LIMIT:g} and {LIMIT:g}")
    cleaned = [float(w) for w in weights]
    if name == "grey" and any(cleaned) and sum(cleaned) < 0.05:
        raise ValueError("grey: the three numbers must add up to more than zero (they are scaled to add up to 1)")
    return cleaned


def _unpack(item: masks.HistoryItem) -> list[Any]:
    if item.modversion != MODVERSION or len(item.params) != _PARAMS.size:
        raise MaskError("unsupported_module_version",
                        f"this photo's color calibration is stored as version {item.modversion} "
                        f"({len(item.params)} bytes); only version {MODVERSION} of darktable 5.6 is understood")
    return list(_PARAMS.unpack(item.params))


def _row(values: list[Any], start: int, normalized: bool) -> list[float]:
    row = [float(v) for v in values[start:start + 3]]
    total = sum(row)
    if normalized and total:
        row = [v / total for v in row]
    return [round(v, 4) for v in row]


def _describe(values: list[Any], enabled: bool) -> dict[str, Any]:
    result: dict[str, Any] = {"module": OPERATION, "enabled": enabled}
    for name, start in ROWS.items():
        result[name] = _row(values, start, bool(values[_NORMALIZE[name]]))
    raw_grey = [float(v) for v in values[_GREY:_GREY + 3]]
    result["black_and_white"] = any(raw_grey)
    result["grey"] = _row(values, _GREY, bool(values[_NORMALIZE["grey"]])) if any(raw_grey) else None
    for name, start in TUNING.items():
        row = [float(v) for v in values[start:start + 3]]
        if values[_NORMALIZE[name]]:                      # darktable takes the average off each number
            row = [v - sum(row) / 3 for v in row]
        result[name] = [round(v, 4) for v in row]
    result["colours_mixed"] = any(abs(result[name][k] - IDENTITY[name][k]) > 1e-4 for name in ROWS for k in range(3))
    return result


def read(sidecar: masks.Sidecar) -> dict[str, Any]:
    item = sidecar.latest(OPERATION)
    if item is None:
        return {"module": OPERATION, "enabled": False, **IDENTITY, "colorfulness": [0.0, 0.0, 0.0], "brightness": [0.0, 0.0, 0.0],
                "black_and_white": False, "grey": None,
                "colours_mixed": False, "note": "color calibration has not been used on this photo"}
    return _describe(_unpack(item), item.enabled)


def write(sidecar: masks.Sidecar, rows: dict[str, list[float]]) -> dict[str, Any]:
    """Replace the rows given ("red", "green", "blue", "colorfulness", "brightness", "grey"); the
    others and the module's white balance part are kept. grey [0, 0, 0] turns black-and-white off."""
    item = sidecar.latest(OPERATION)
    if item is None:
        raise MaskError("not_in_edit", "color calibration is not part of this photo's edit yet")
    values = _unpack(item)
    for name, weights in rows.items():
        start = _GREY if name == "grey" else TUNING[name] if name in TUNING else ROWS[name]
        values[start:start + 3] = weights
        values[_NORMALIZE[name]] = 1 if name == "grey" else 0     # grey is scaled to add up to 1; rows are taken as given
    attributes = masks._entry_attributes(item)
    attributes["params"] = masks.encode_blob(_PARAMS.pack(*values))
    attributes["enabled"] = "1"
    num = sidecar.append_history(attributes, sidecar.forms())
    result = {**_describe(values, True), "changed": list(rows), "history_item": num}
    off_balance = [name for name in ROWS if name in rows and abs(sum(rows[name]) - 1.0) > 0.05]
    if off_balance and not result["black_and_white"]:
        result["warning"] = (f"the {' and '.join(off_balance)} row does not add up to 1, so greys and whites take on "
                             f"a colour cast")
    return result
