"""The demosaic module (`demosaic`): its method and the two settings that depend on it, through the
sidecar (darktable builds the method list per sensor type, and no action reaches it).

Layout of dt_iop_demosaic_params_t, version 6 (darktable 5.6.0, src/iop/demosaic.c), 48 bytes:
match greens, edge threshold, color smoothing, method, LMMSE refine, dual threshold, then the
capture sharpening settings (radius, contrast sensitivity, corner boost, iterations, sharp centre,
enabled). Method numbers carry a flag for X-Trans sensors (1024) and one for the dual methods (2048).
"""

from __future__ import annotations

import struct
from typing import Any

from . import masks
from .masks import MaskError

OPERATION = "demosaic"
MODVERSION = 6
_PARAMS = struct.Struct("<ifiiiffffifi")
XTRANS = 1024
DUAL = 2048
BAYER_METHODS = {"PPG": 0, "AMaZE": 1, "VNG4": 2, "RCD": 5, "LMMSE": 6, "RCD (dual)": DUAL | 5,
                 "AMaZE (dual)": DUAL | 1, "passthrough (monochrome)": 3}
XTRANS_METHODS = {"VNG": XTRANS, "Markesteijn 1-pass": XTRANS | 1, "Markesteijn 3-pass": XTRANS | 2,
                  "frequency domain chroma": XTRANS | 4, "Markesteijn 3-pass (dual)": DUAL | XTRANS | 2,
                  "passthrough (monochrome)": XTRANS | 3}
_OTHER = {4: "photosite color (debug)", XTRANS | 5: "photosite color (debug)", 7: "monochrome"}
LMMSE_REFINE = ["basic", "median", "3x median", "refine & medians", "2x refine + medians"]
LMMSE = 6
MONOCHROME = 7


def _methods(number: int) -> dict[str, int]:
    return XTRANS_METHODS if number & XTRANS else BAYER_METHODS


def _name(number: int) -> str:
    for name, value in _methods(number).items():
        if value == number:
            return name
    return _OTHER.get(number, str(number))


def _unpack(item: masks.HistoryItem) -> list[Any]:
    if item.modversion != MODVERSION or len(item.params) != _PARAMS.size:
        raise MaskError("unsupported_module_version",
                        f"this photo's demosaic is stored as version {item.modversion} ({len(item.params)} bytes); "
                        f"only version {MODVERSION} of darktable 5.6 is understood")
    return list(_PARAMS.unpack(item.params))


def _describe(values: list[Any]) -> dict[str, Any]:
    number = values[3]
    result: dict[str, Any] = {"module": OPERATION, "method": _name(number),
                              "sensor": "X-Trans" if number & XTRANS else "Bayer",
                              "methods": list(_methods(number))}
    if number == MONOCHROME:
        result["sensor"] = "monochrome"
        result["methods"] = []
    if number == LMMSE:
        refine = values[4]
        result["lmmse_refine"] = LMMSE_REFINE[refine] if 0 <= refine < len(LMMSE_REFINE) else str(refine)
    if number & DUAL:
        result["dual_threshold"] = round(float(values[5]), 4)
    return result


def read(sidecar: masks.Sidecar) -> dict[str, Any]:
    item = sidecar.latest(OPERATION)
    if item is None:
        return {"module": OPERATION, "method": "darktable's default for this sensor",
                "note": "demosaic has not been changed on this photo (the default is RCD on a Bayer sensor, "
                        "Markesteijn 1-pass on X-Trans)"}
    return _describe(_unpack(item))


def _match(name: Any, choices: Any, what: str, code: str) -> str:
    if isinstance(name, str):
        for choice in choices:
            if choice.lower() == name.strip().lower():
                return choice
    raise MaskError(code, f"{what} must be one of {list(choices)}")


def write(sidecar: masks.Sidecar, method: str | None = None, lmmse_refine: str | None = None,
          dual_threshold: float | None = None) -> dict[str, Any]:
    """Set the method and/or its two dependent settings; everything else in the module is kept."""
    item = sidecar.latest(OPERATION)
    if item is None:
        raise MaskError("not_in_edit", "demosaic is not part of this photo's edit yet")
    values = _unpack(item)
    if values[3] == MONOCHROME:
        raise MaskError("not_applicable", "this photo comes from a monochrome sensor: there is nothing to demosaic")
    if method is not None:
        methods = _methods(values[3])
        others = BAYER_METHODS if methods is XTRANS_METHODS else XTRANS_METHODS
        if isinstance(method, str) and method.strip().lower() in {name.lower() for name in others} - {
                name.lower() for name in methods}:
            sensor = "an X-Trans" if methods is XTRANS_METHODS else "a Bayer"
            raise MaskError("bad_method", f"'{method}' is for the other sensor type; this photo comes from {sensor} "
                            f"sensor, whose methods are {list(methods)}")
        values[3] = methods[_match(method, methods, "method", "bad_method")]
    if lmmse_refine is not None:
        if values[3] != LMMSE:
            raise MaskError("bad_arguments", "lmmse_refine only applies to the LMMSE method")
        values[4] = LMMSE_REFINE.index(_match(lmmse_refine, LMMSE_REFINE, "lmmse_refine", "bad_lmmse_refine"))
    if dual_threshold is not None:
        if (isinstance(dual_threshold, bool) or not isinstance(dual_threshold, (int, float))
                or dual_threshold != dual_threshold or not 0 <= dual_threshold <= 1):
            raise MaskError("bad_dual_threshold", "dual_threshold must be a number from 0 to 1")
        if not values[3] & DUAL:
            raise MaskError("bad_arguments", "dual_threshold only applies to the dual methods")
        values[5] = float(dual_threshold)
    attributes = masks._entry_attributes(item)
    attributes["params"] = masks.encode_blob(_PARAMS.pack(*values))
    attributes["enabled"] = "1"
    num = sidecar.append_history(attributes, sidecar.forms())
    return {**_describe(values), "history_item": num}
