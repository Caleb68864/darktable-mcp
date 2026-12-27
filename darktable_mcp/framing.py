"""Crop and straighten, written as history entries into the photo's XMP sidecar.

Why not darktable's action system (``iop/crop/left`` ...)? It was tried live: the sliders take the
raw parameter values, but the four edges are set one at a time, so any order that passes through
left >= right produces a degenerate frame (a 4x4 image was seen), the readback is not usable and
darktable's own size report lags behind. Writing one complete ``crop`` entry and loading it with
``apply_sidecar`` is atomic, validated here, and exactly as undoable. The same route is used for
``ashift`` (straighten) so that the blank corners can be cropped away deterministically.
"""

from __future__ import annotations

import math
import re
import struct
from dataclasses import replace
from typing import Any

from . import masks
from .masks import Geometry, MaskError, Sidecar

CROP_VERSION = 3                 # dt_iop_crop_params_t
_CROP_FORMAT = "<4f2i"           # cx, cy, cw, ch (cw/ch are the RIGHT and BOTTOM edge), ratio_n, ratio_d
ASHIFT_VERSION = 5               # dt_iop_ashift_params_t
_ASHIFT_SIZE = 892
_ASHIFT_HEAD = "<8f2i4f"         # rotation, lensshift v/h, shear, f_length, crop_factor, orthocorr, aspect,
                                 # mode, cropmode, then the crop box cl, cr, ct, cb
_ASHIFT_DEFAULTS = (0.0, 0.0, 0.0, 0.0, 28.0, 1.0, 100.0, 1.0, 0, 1, 0.0, 1.0, 0.0, 1.0)
_ASHIFT_CROP_ASPECT = 2          # "original format": the box in cl..cb keeps the photo's aspect ratio

MIN_CROP_SPAN = 0.02             # smallest accepted crop, as a fraction of the frame
MAX_STRAIGHTEN = 10.0            # degrees; the range darktable's own rotation slider offers


def _blend_off() -> bytes:
    """Blend settings for a module without blending support (colorspace 'none')."""
    blend = bytearray(masks._default_blend())
    blend[4:8] = b"\0\0\0\0"
    return bytes(blend)


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise MaskError("bad_value", f"{name} must be a finite number")
    return float(value)


def _write_entry(sidecar: Sidecar, operation: str, version: int, params: bytes, enabled: bool,
                 size: int | None = None) -> int:
    """Append one history entry for `operation` (keeping the existing masks), return its number."""
    item = sidecar.latest(operation)
    if item is not None:
        if item.modversion != version or (size is not None and len(item.params) != size):
            raise MaskError("unsupported_version", f"this photo's '{operation}' settings are version "
                            f"{item.modversion}; only version {version} is supported")
        attributes = masks._entry_attributes(item)
    else:
        attributes = {"operation": operation, "modversion": str(version), "multi_name": "",
                      "multi_name_hand_edited": "0", "multi_priority": "0",
                      "blendop_version": str(masks.BLENDOP_VERSION),
                      "blendop_params": masks.encode_blob(_blend_off())}
    attributes.update(enabled="1" if enabled else "0", params=masks.encode_blob(params))
    return sidecar.append_history(attributes, sidecar.forms())


# ---- frame size (needed for aspect ratios) --------------------------------------------------

def _ashift_params(sidecar: Sidecar) -> tuple | None:
    """The active rotate/perspective settings as (rotation, shift_v, shift_h, shear, ..., cl, cr, ct, cb)."""
    item = sidecar.latest("ashift")
    if item is None or not item.enabled:
        return None
    if item.modversion != ASHIFT_VERSION or len(item.params) != _ASHIFT_SIZE:
        raise MaskError("unsupported_version", "this photo has rotate/perspective settings in an "
                        "unsupported version")
    return struct.unpack_from(_ASHIFT_HEAD, item.params)


def frame_size(sidecar: Sidecar, geometry: Geometry) -> tuple[float, float]:
    """Pixel size of the frame the crop module cuts from (displayed orientation, before the crop)."""
    width, height = replace(geometry, crop=(0.0, 0.0, 1.0, 1.0)).display_size
    if geometry.rotation is not None:
        return width, height             # a plain rotation is already part of the geometry
    state = _ashift_params(sidecar)
    if state is None:
        return width, height
    rotation, shift_v, shift_h, shear = state[:4]
    if any(abs(v) > 1e-6 for v in (shift_v, shift_h, shear)):
        raise MaskError("aspect_unavailable", "the photo has perspective correction, so the frame's "
                        "proportions are not known here", hint="Give crop() explicit fractions instead.")
    cl, cr, ct, cb = state[10:14]
    # ashift works on the sensor orientation; the box fractions apply to its bounding box.
    inner_w, inner_h = geometry._inner
    angle = math.radians(abs(rotation))
    out_w = inner_w * math.cos(angle) + inner_h * math.sin(angle)
    out_h = inner_w * math.sin(angle) + inner_h * math.cos(angle)
    out_w, out_h = out_w * (cr - cl), out_h * (cb - ct)
    return (out_h, out_w) if geometry.orientation & 4 else (out_w, out_h)


_ASPECT = re.compile(r"\s*(\d+(?:\.\d+)?)\s*[:/x]\s*(\d+(?:\.\d+)?)\s*")


def parse_aspect(text: Any) -> float:
    """'3:2' -> 1.5 (width / height as displayed). Also '3/2', '16x9', or the word 'original'."""
    if not isinstance(text, str):
        raise MaskError("bad_aspect", "aspect must be text such as '3:2', '1:1', '16:9' or 'original'")
    if text.strip().lower() == "original":
        return 0.0
    match = _ASPECT.fullmatch(text)
    if not match:
        raise MaskError("bad_aspect", f"'{text}' is not an aspect ratio; use e.g. '3:2', '4:5', '1:1', "
                        "'16:9' (width:height as displayed) or 'original'")
    first, second = float(match.group(1)), float(match.group(2))
    if not 0.05 <= first <= 100 or not 0.05 <= second <= 100 or not 0.1 <= first / second <= 10:
        raise MaskError("bad_aspect", "aspect must be between 1:10 and 10:1")
    return first / second


# ---- crop -----------------------------------------------------------------------------------

def set_crop(sidecar: Sidecar, geometry: Geometry, left: Any, top: Any, right: Any, bottom: Any,
             aspect: Any = None) -> dict[str, Any]:
    """Crop to the box (fractions of the uncropped photo as displayed); optionally the largest
    box of the given aspect ratio, centred inside it."""
    box = [_number(left, "left"), _number(top, "top"), _number(right, "right"), _number(bottom, "bottom")]
    if any(not 0.0 <= v <= 1.0 for v in box):
        raise MaskError("bad_crop", "left, top, right and bottom must be fractions from 0 to 1")
    left, top, right, bottom = box
    if right - left < MIN_CROP_SPAN or bottom - top < MIN_CROP_SPAN:
        raise MaskError("bad_crop", f"the crop needs left < right and top < bottom, at least "
                        f"{MIN_CROP_SPAN:.0%} apart (crop(0, 0, 1, 1) removes the crop)")
    ratio = None
    if aspect is not None:
        ratio = parse_aspect(aspect)
        frame_w, frame_h = frame_size(sidecar, geometry)
        if ratio == 0.0:
            ratio = frame_w / frame_h
        box_w, box_h = (right - left) * frame_w, (bottom - top) * frame_h
        if box_w / box_h > ratio:
            box_w = box_h * ratio
        else:
            box_h = box_w / ratio
        centre_x, centre_y = (left + right) / 2, (top + bottom) / 2
        half_w, half_h = box_w / frame_w / 2, box_h / frame_h / 2
        left, right = max(0.0, centre_x - half_w), min(1.0, centre_x + half_w)
        top, bottom = max(0.0, centre_y - half_h), min(1.0, centre_y + half_h)
    left, top, right, bottom = (0.0 if v < 1e-6 else 1.0 if v > 1 - 1e-6 else v for v in (left, top, right, bottom))
    full = (left, top, right, bottom) == (0.0, 0.0, 1.0, 1.0)
    # float32 is what darktable stores; round the same way so the reported box is what is applied
    left, top, right, bottom = (struct.unpack("<f", struct.pack("<f", v))[0] for v in (left, top, right, bottom))
    num = _write_entry(sidecar, "crop", CROP_VERSION,
                       struct.pack(_CROP_FORMAT, left, top, right, bottom, -1, -1),
                       enabled=not full, size=struct.calcsize(_CROP_FORMAT))
    result: dict[str, Any] = {"module": "crop", "history_item": num, "removed": full,
                              "crop": {"left": round(left, 4), "top": round(top, 4),
                                       "right": round(right, 4), "bottom": round(bottom, 4)},
                              "warnings": _warnings(geometry)}
    if not full:
        frame_w, frame_h = _safe_frame(sidecar, geometry)
        if frame_w:
            result["size_px"] = [round(frame_w * (right - left)), round(frame_h * (bottom - top))]
            result["aspect"] = round((right - left) * frame_w / ((bottom - top) * frame_h), 4)
    return result


def _warnings(geometry: Geometry, drop: tuple[str, ...] = ()) -> list[str]:
    """The geometry's warnings, minus the ones that do not matter here. "Orientation could not be
    read" is what every EXIF-less file reports once a crop exists; crop and straighten work in
    displayed fractions, so it changes nothing for them."""
    ignore = ("orientation could not be read", *drop)
    return [w for w in geometry.warnings if not w.startswith(ignore)]


def _safe_frame(sidecar: Sidecar, geometry: Geometry) -> tuple[float, float]:
    try:
        return frame_size(sidecar, geometry)
    except MaskError:
        return 0.0, 0.0


# ---- straighten -----------------------------------------------------------------------------

def inscribed_box(width: float, height: float, degrees: float) -> tuple[float, float, float, float]:
    """The crop box (cl, cr, ct, cb as fractions of the rotated bounding box) of the largest
    centred rectangle with the original aspect ratio that fits inside the rotated photo."""
    angle = math.radians(abs(degrees))
    cos, sin = math.cos(angle), math.sin(angle)
    scale = min(width / (width * cos + height * sin), height / (width * sin + height * cos))
    out_w, out_h = width * cos + height * sin, width * sin + height * cos
    margin_x, margin_y = (1.0 - scale * width / out_w) / 2, (1.0 - scale * height / out_h) / 2
    return margin_x, 1.0 - margin_x, margin_y, 1.0 - margin_y


def set_straighten(sidecar: Sidecar, geometry: Geometry, degrees: Any, crop_to_fit: bool = True) -> dict[str, Any]:
    """Rotate the photo by `degrees` (positive = counter-clockwise on screen) with module ashift."""
    value = _number(degrees, "degrees")
    if abs(value) > MAX_STRAIGHTEN:
        raise MaskError("bad_degrees", f"degrees must be between -{MAX_STRAIGHTEN:g} and {MAX_STRAIGHTEN:g}")
    if geometry.mirrored:
        raise MaskError("mirrored_photo", "this photo is stored mirrored, which flips the direction of "
                        "the rotation; straighten it in darktable's rotate and perspective module")
    item = sidecar.latest("ashift")
    base = list(_ASHIFT_DEFAULTS)
    tail = bytes(_ASHIFT_SIZE - struct.calcsize(_ASHIFT_HEAD))
    if item is not None and item.enabled:
        if item.modversion != ASHIFT_VERSION or len(item.params) != _ASHIFT_SIZE:
            raise MaskError("unsupported_version", "this photo's rotate and perspective settings are in an "
                            "unsupported version")
        existing = struct.unpack_from(_ASHIFT_HEAD, item.params)
        if any(abs(existing[i]) > 1e-6 for i in (1, 2, 3)):
            raise MaskError("perspective_active", "this photo already has perspective correction "
                            "(lens shift or shear); straighten only handles a plain rotation",
                            hint="Adjust the rotation in darktable's rotate and perspective module.")
        base = list(existing)
        tail = item.params[struct.calcsize(_ASHIFT_HEAD):]
    inner_w, inner_h = geometry._inner
    value = struct.unpack("<f", struct.pack("<f", value))[0]
    off = abs(value) < 1e-6
    if off:
        base[0], base[10:14] = 0.0, [0.0, 1.0, 0.0, 1.0]
    else:
        base[0] = value
        base[8], base[9] = 0, _ASHIFT_CROP_ASPECT if crop_to_fit else 0
        base[10:14] = inscribed_box(inner_w, inner_h, value) if crop_to_fit else [0.0, 1.0, 0.0, 1.0]
    params = struct.pack(_ASHIFT_HEAD, *base) + tail
    num = _write_entry(sidecar, "ashift", ASHIFT_VERSION, params, enabled=not off, size=_ASHIFT_SIZE)
    warnings = _warnings(geometry, drop=("rotate and perspective",))   # this call is what changes it
    crop_item = sidecar.latest("crop")
    if crop_item is not None and crop_item.enabled:
        warnings.append("an existing crop was set against the previous frame; call crop() again")
    if not off:
        # A plain rotation is modelled exactly (Geometry.rotation), unless the photo's module order is unusual.
        _rotation, problem = sidecar._plain_rotation(sidecar.latest("ashift"), (inner_w, inner_h))
        if problem is not None:
            warnings.append(f"the photo was rotated, but its module order is unusual ({problem}): positions "
                            "given to add_mask/retouch may be approximate; check with get_preview")
    return {"module": "ashift", "history_item": num, "degrees": 0.0 if off else round(value, 4),
            "removed": off, "cropped_to_fit": bool(crop_to_fit and not off), "warnings": warnings}
