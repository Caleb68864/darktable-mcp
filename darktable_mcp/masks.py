"""Drawn masks and retouch spots, written into a darktable XMP sidecar.

darktable's Lua API cannot draw mask shapes, so this module edits a copy of the photo's sidecar:
it adds shapes to `darktable:masks_history`, points a module's blend settings at them (or fills in
the retouch module's own shape table) and appends one history entry. The live session then loads
the result with `image:apply_sidecar`, and `darktable-cli` can render it headlessly.

Binary layouts follow darktable 5.6.0 (mask version 6, blend version 14, retouch version 3) and
were checked against real renders. Other versions are refused rather than guessed at.

Coordinates given by callers are fractions (0..1) of the photo *as displayed* (after orientation
and crop). darktable stores shapes in the space of the unprocessed input image, so `Geometry`
undoes crop, orientation and the raw sensor border.
"""

from __future__ import annotations

import base64
import binascii
import math
import struct
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field, replace
from io import StringIO
from pathlib import Path
from typing import Any

MASKS_VERSION = 6
BLENDOP_VERSION = 14
RETOUCH_VERSION = 3

DT_NS = "http://darktable.sf.net/"
RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
_DT = "{%s}" % DT_NS
_RDF = "{%s}" % RDF_NS

# dt_masks_type_t
TYPE_CIRCLE, TYPE_PATH, TYPE_GROUP, TYPE_CLONE = 1, 2, 4, 8
TYPE_GRADIENT, TYPE_ELLIPSE, TYPE_BRUSH, TYPE_NON_CLONE = 16, 32, 64, 128
_SHAPE_NAMES = {TYPE_CIRCLE: "circle", TYPE_PATH: "polygon", TYPE_GRADIENT: "gradient",
                TYPE_ELLIPSE: "ellipse", TYPE_BRUSH: "brush", TYPE_GROUP: "group"}

# dt_masks_points_states_t: a path node whose control points darktable computes (smooth) or keeps as stored
STATE_NORMAL, STATE_USER = 1, 2

# dt_masks_state_t (how a shape combines inside its group)
STATE_USE, STATE_SHOW = 1, 2
COMBINE_STATES = {"union": 8, "intersection": 16, "difference": 32, "exclusion": 64}

# dt_develop_blend_params_t: field offsets used when patching an existing blob
_BLEND_SIZE = 420
_OFF_MASK_MODE, _OFF_MASK_COMBINE, _OFF_MASK_ID = 0, 20, 24
MASK_ENABLED, MASK_DRAWN = 1, 2
COMBINE_INVERT_DRAWN = 0x04  # DEVELOP_COMBINE_MASKS_POS
MASK_PARAMETRIC, MASK_RASTER = 4, 8
COMBINE_INVERT_ALL, COMBINE_INCLUSIVE = 0x01, 0x02

# retouch
RETOUCH_ALGORITHMS = {"clone": 1, "heal": 2, "blur": 3, "fill": 4}
_RETOUCH_FORMS = 300
_RETOUCH_FORM = struct.Struct("<iiiifi3ffi")       # dt_iop_retouch_form_data_t (44 bytes)
_RETOUCH_TAIL = struct.Struct("<4i3fifi3ffi")      # the fields after rt_forms[]
_RETOUCH_SIZE = _RETOUCH_FORMS * _RETOUCH_FORM.size + _RETOUCH_TAIL.size  # 13260

# Modules that move pixels in ways this module does not model; positions become approximate.
_UNMODELLED_GEOMETRY = {"ashift": "rotate and perspective", "clipping": "crop and rotate (legacy)",
                        "lens": "lens correction", "liquify": "liquify",
                        "rotatepixels": "rotate pixels", "scalepixels": "scale pixels",
                        "enlargecanvas": "enlarge canvas", "borders": "framing"}
_ASHIFT_VERSION = 5              # dt_iop_ashift_params_t, as framing.py writes it
_ASHIFT_SIZE = 892
_ASHIFT_HEAD = "<8f2i4f"         # rotation, shift v/h, shear, f_length, crop_factor, orthocorr, aspect, mode,
                                 # cropmode, then the kept box cl, cr, ct, cb
_MAX_MODELLED_ROTATION = 45.0    # degrees; straighten itself stops at 10
# Only these matter for a mask on any module; the rest sit late in the pipeline.
_EARLY_GEOMETRY = ("ashift", "clipping", "lens", "liquify", "rotatepixels", "scalepixels")


class MaskError(ValueError):
    """A request that cannot be carried out; `code` becomes the tool's error code."""

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.hint = hint


# ---- blob encoding (dt_exif_xmp_encode / dt_exif_xmp_decode) -------------------------------

def encode_blob(data: bytes) -> str:
    """Encode binary params the way darktable does: hex when short, else `gzNN` + base64(zlib)."""
    if len(data) <= 100:
        return data.hex()
    packed = zlib.compress(data)
    factor = min(len(data) // len(packed) + 1, 99)
    return "gz%02d%s" % (factor, base64.b64encode(packed).decode("ascii"))


def decode_blob(text: str) -> bytes:
    try:
        if text.startswith("gz"):
            return zlib.decompress(base64.b64decode(text[4:]))
        return bytes.fromhex(text)
    except (ValueError, zlib.error, binascii.Error) as exc:
        raise MaskError("bad_sidecar", f"unreadable binary value in the sidecar: {exc}") from exc


# ---- geometry: displayed photo <-> darktable mask space -------------------------------------

EXIF_TO_ORIENTATION = {1: 0, 2: 2, 3: 3, 4: 1, 5: 4, 6: 5, 7: 7, 8: 6}
_FLIP_Y, _FLIP_X, _SWAP_XY = 1, 2, 4


@dataclass(frozen=True)
class Geometry:
    """Maps fractions of the displayed photo to darktable's normalized mask coordinates."""

    width: int                      # full input width in pixels (raw: including sensor border)
    height: int
    orientation: int = 0            # dt_image_orientation_t bits
    crop: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)   # left, top, right, bottom
    border: tuple[int, int, int, int] = (0, 0, 0, 0)                 # raw left, top, right, bottom
    warnings: tuple[str, ...] = ()
    # A plain rotation by the `ashift` module, as (degrees, cl, cr, ct, cb): the angle (positive =
    # counter-clockwise on screen) and the box that module keeps of the rotated frame, as fractions.
    # It runs first (before orientation and crop), on the sensor image without its raw border.
    rotation: tuple[float, float, float, float, float] | None = None
    # The framing module's border, which runs last: the box the photo fills inside the framed
    # picture (left, top, right, bottom as fractions of the framed picture). Positions are given
    # and reported as fractions of what the preview shows, which is the framed picture.
    frame: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)

    @property
    def _inner(self) -> tuple[float, float]:
        left, top, right, bottom = self.border
        return float(self.width - left - right), float(self.height - top - bottom)

    @property
    def _short_side(self) -> float:
        return float(min(self.width, self.height))

    @property
    def _rotated(self) -> tuple[float, float, float, float, float, float, float, float, float, float]:
        """The rotation module's frame, worked out the way ashift.c does it for a pure rotation:
        (cos, sin, umin, vmin, out_w, out_h, offset_x, offset_y, in_w, in_h). The input is turned about
        its centre; the output is the bounding box of the four turned corner pixels (+1), narrowed to
        the kept box, and its origin sits at that box's top-left corner."""
        degrees, cl, cr, ct, cb = self.rotation or (0.0, 0.0, 1.0, 0.0, 1.0)
        u, v = self._inner
        cos, sin = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
        turned = [(cos * (x - u / 2) + sin * (y - v / 2) + u / 2, -sin * (x - u / 2) + cos * (y - v / 2) + v / 2)
                  for x in (0.0, u - 1) for y in (0.0, v - 1)]
        umin, vmin = min(t[0] for t in turned), min(t[1] for t in turned)
        out_w = math.floor((max(t[0] for t in turned) - umin + 1.0) * (cr - cl))
        out_h = math.floor((max(t[1] for t in turned) - vmin + 1.0) * (cb - ct))
        return cos, sin, umin, vmin, out_w, out_h, out_w / (cr - cl) * cl, out_h / (cb - ct) * ct, u, v

    def _to_rotated(self, x: float, y: float) -> tuple[float, float]:
        """Fractions of the sensor image -> fractions of the rotation module's output."""
        cos, sin, umin, vmin, out_w, out_h, off_x, off_y, u, v = self._rotated
        dx, dy = x * u - u / 2, y * v - v / 2
        return ((cos * dx + sin * dy + u / 2 - umin - off_x) / out_w,
                (-sin * dx + cos * dy + v / 2 - vmin - off_y) / out_h)

    def _from_rotated(self, x: float, y: float) -> tuple[float, float]:
        """Fractions of the rotation module's output -> fractions of the sensor image."""
        cos, sin, umin, vmin, out_w, out_h, off_x, off_y, u, v = self._rotated
        dx, dy = x * out_w + off_x + umin - u / 2, y * out_h + off_y + vmin - v / 2
        return (cos * dx - sin * dy + u / 2) / u, (sin * dx + cos * dy + v / 2) / v

    @property
    def display_size(self) -> tuple[float, float]:
        """Pixel size of the displayed photo (after rotation, orientation and crop)."""
        inner_w, inner_h = self._inner
        if self.rotation is not None:
            inner_w, inner_h = self._rotated[4:6]
        if self.orientation & _SWAP_XY:
            inner_w, inner_h = inner_h, inner_w
        left, top, right, bottom = self.crop
        return inner_w * (right - left), inner_h * (bottom - top)

    def to_mask(self, x: float, y: float) -> tuple[float, float]:
        left, top, right, bottom = self.frame
        x, y = (x - left) / (right - left), (y - top) / (bottom - top)
        left, top, right, bottom = self.crop
        x = left + x * (right - left)
        y = top + y * (bottom - top)
        if self.orientation & _SWAP_XY:
            x, y = y, x
        if self.orientation & _FLIP_X:
            x = 1.0 - x
        if self.orientation & _FLIP_Y:
            y = 1.0 - y
        if self.rotation is not None:
            x, y = self._from_rotated(x, y)
        inner_w, inner_h = self._inner
        return ((self.border[0] + x * inner_w) / self.width,
                (self.border[1] + y * inner_h) / self.height)

    def to_display(self, x: float, y: float) -> tuple[float, float]:
        inner_w, inner_h = self._inner
        x = (x * self.width - self.border[0]) / inner_w
        y = (y * self.height - self.border[1]) / inner_h
        if self.rotation is not None:
            x, y = self._to_rotated(x, y)
        if self.orientation & _FLIP_X:
            x = 1.0 - x
        if self.orientation & _FLIP_Y:
            y = 1.0 - y
        if self.orientation & _SWAP_XY:
            x, y = y, x
        left, top, right, bottom = self.crop
        x, y = (x - left) / (right - left), (y - top) / (bottom - top)
        left, top, right, bottom = self.frame
        return left + x * (right - left), top + y * (bottom - top)

    @property
    def _view_width(self) -> float:
        """Pixel width of what the preview shows: the photo plus its frame."""
        return self.display_size[0] / (self.frame[2] - self.frame[0])

    def length_to_mask(self, fraction_of_width: float) -> float:
        """A length given as a fraction of the displayed width, in mask units (short input side)."""
        return fraction_of_width * self._view_width / self._short_side

    def length_to_display(self, mask_length: float) -> float:
        return mask_length * self._short_side / self._view_width

    def angle_to_mask(self, degrees: float) -> float:
        """Turn an on-screen angle (clockwise from the x axis, y down) into input-image space."""
        a = math.radians(degrees)
        dx, dy = math.cos(a), math.sin(a)
        if self.orientation & _SWAP_XY:
            dx, dy = dy, dx
        if self.orientation & _FLIP_X:
            dx = -dx
        if self.orientation & _FLIP_Y:
            dy = -dy
        # a rotation by +r (counter-clockwise on screen) turns a stored direction by -r in the image
        turn = self.rotation[0] if self.rotation is not None else 0.0
        return math.degrees(math.atan2(dy, dx)) + turn

    @property
    def mirrored(self) -> bool:
        """True when the orientation is a reflection rather than a rotation."""
        flips = bin(self.orientation & (_FLIP_X | _FLIP_Y)).count("1")
        return (flips + (1 if self.orientation & _SWAP_XY else 0)) % 2 == 1


def read_exif_orientation(path: str | Path) -> int | None:
    """Return the EXIF orientation (1..8) of a JPEG, TIFF-based raw or CR3, else None."""
    try:
        with open(path, "rb") as handle:
            head = handle.read(1 << 20)
    except OSError:
        return None
    if head[:2] == b"\xff\xd8":
        return _jpeg_orientation(head)
    if head[:2] in (b"II", b"MM"):
        return _tiff_orientation(head, 0)
    marker = head.find(b"CMT1")  # Canon CR3: an ISO-BMFF box holding a TIFF with IFD0
    if marker != -1:
        return _tiff_orientation(head, marker + 4)
    return None


def _jpeg_orientation(data: bytes) -> int | None:
    pos = 2
    while pos + 4 <= len(data) and data[pos] == 0xFF:
        kind, size = data[pos + 1], struct.unpack(">H", data[pos + 2:pos + 4])[0]
        if kind == 0xE1 and data[pos + 4:pos + 10] == b"Exif\0\0":
            return _tiff_orientation(data, pos + 10)
        if kind == 0xDA:
            break
        pos += 2 + size
    return None


def _tiff_orientation(data: bytes, base: int) -> int | None:
    order = {b"II": "<", b"MM": ">"}.get(data[base:base + 2])
    if order is None or len(data) < base + 8:
        return None
    try:
        ifd = base + struct.unpack(order + "I", data[base + 4:base + 8])[0]
        count = struct.unpack(order + "H", data[ifd:ifd + 2])[0]
        for index in range(count):
            entry = data[ifd + 2 + 12 * index: ifd + 14 + 12 * index]
            tag, _kind, _n, value = struct.unpack(order + "HHIH", entry[:10])
            if tag == 0x0112:
                return value if 1 <= value <= 8 else None
    except struct.error:
        return None
    return None


# ---- shapes ---------------------------------------------------------------------------------

@dataclass
class Form:
    """One row of `darktable:masks_history`: a shape, or a group that lists shapes."""

    id: int
    type: int
    name: str
    points: bytes
    count: int
    source: bytes = b"\0" * 8
    version: int = MASKS_VERSION

    @property
    def is_group(self) -> bool:
        return bool(self.type & TYPE_GROUP)

    @property
    def kind(self) -> str:
        for bit, name in _SHAPE_NAMES.items():
            if self.type & bit:
                return name
        return "unknown"

    def members(self) -> list[tuple[int, int, int, float]]:
        """Group entries as (shape id, parent id, state, opacity)."""
        return [struct.unpack_from("<iiif", self.points, 16 * i) for i in range(self.count)]


def _number(spec: dict[str, Any], key: str, default: float | None = None,
            low: float = 0.0, high: float = 1.0) -> float:
    value = spec.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise MaskError("bad_shape", f"'{key}' must be a number from {low:g} to {high:g}")
    if not low <= value <= high:
        raise MaskError("bad_shape", f"'{key}' must be from {low:g} to {high:g} (got {value:g})")
    return float(value)


SHAPE_TYPES = ("circle", "ellipse", "polygon", "gradient", "brush")
_SHAPE_KEYS = {
    "circle": {"x", "y", "radius"},
    "ellipse": {"x", "y", "radius_x", "radius_y", "rotation"},
    "polygon": {"points", "smooth"},
    "gradient": {"x", "y", "rotation", "softness"},
    "brush": {"points", "width", "hardness", "smooth"},
}
_COMMON_KEYS = {"type", "feather", "opacity", "combine"}
_BRUSH_POINT = struct.Struct("<10fi")   # dt_masks_point_brush_t: corner, ctrl1, ctrl2, border[2], density, hardness, state
_PATH_POINT = struct.Struct("<8fi")     # dt_masks_point_path_t: corner, ctrl1, ctrl2, border[2], state


def _display_points(spec: dict[str, Any], kind: str, least: int) -> list[tuple[float, float]]:
    points = spec.get("points")
    if not isinstance(points, list) or not least <= len(points) <= 200:
        raise MaskError("bad_shape", f"a {kind} needs 'points': a list of {least} to 200 [x, y] pairs")
    out = []
    for point in points:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise MaskError("bad_shape", f"each {kind} point must be an [x, y] pair")
        out.append((_number({"x": point[0]}, "x"), _number({"y": point[1]}, "y")))
    return out


def build_shape(spec: Any, geometry: Geometry, extra_keys: frozenset[str] = frozenset()
                ) -> tuple[int, bytes, int]:
    """Validate one shape description and return (mask type, packed points, point count)."""
    if not isinstance(spec, dict):
        raise MaskError("bad_shape", "each shape must be an object such as "
                        '{"type": "circle", "x": 0.5, "y": 0.5, "radius": 0.1}')
    kind = spec.get("type", "circle")
    if kind not in SHAPE_TYPES:
        raise MaskError("bad_shape", f"shape type must be one of {list(SHAPE_TYPES)}")
    allowed = _SHAPE_KEYS[kind] | (_COMMON_KEYS - ({"feather"} if kind == "brush" else set()))
    unknown = set(spec) - allowed - extra_keys
    if unknown:
        raise MaskError("bad_shape", f"unknown keys for a {kind}: {sorted(unknown)}",
                        hint=f"A {kind} takes {sorted(allowed)}."
                        + (" Its soft edge is set with 'hardness', not 'feather'." if kind == "brush" else ""))
    if kind == "brush":
        # A stroke: an open line through the points, `width` wide. darktable stores half the width
        # per node (a fraction of the photo's short side, like a radius) and the share of it that
        # is fully covered (`hardness`); the rest fades out.
        corners = [geometry.to_mask(x, y) for x, y in _display_points(spec, "brush", 2)]
        half = geometry.length_to_mask(_number(spec, "width", 0.04, 0.002, 1.0)) / 2
        hardness = _number(spec, "hardness", 0.6, 0.05, 1.0)
        smooth = spec.get("smooth", True)
        if not isinstance(smooth, bool):
            raise MaskError("bad_shape", "'smooth' must be true or false")
        packed = b""
        last = len(corners) - 1
        for index, (px, py) in enumerate(corners):
            if smooth:
                # _brush_init_ctrl_points: Catmull-Rom as Bezier, the ends mirrored about the end node.
                ax, ay = corners[index - 1] if index else (2 * px - corners[1][0], 2 * py - corners[1][1])
                bx, by = corners[index + 1] if index < last else (2 * px - corners[last - 1][0],
                                                                  2 * py - corners[last - 1][1])
                packed += _BRUSH_POINT.pack(px, py, px + (ax - bx) / 6, py + (ay - by) / 6,
                                            px + (bx - ax) / 6, py + (by - ay) / 6,
                                            half, half, 1.0, hardness, STATE_NORMAL)
            else:
                packed += _BRUSH_POINT.pack(px, py, px, py, px, py, half, half, 1.0, hardness, STATE_USER)
        return TYPE_BRUSH, packed, len(corners)
    feather = geometry.length_to_mask(_number(spec, "feather", 0.02, 0.0, 1.0))

    if kind == "polygon":
        points = _display_points(spec, "polygon", 3)
        smooth = spec.get("smooth", False)
        if not isinstance(smooth, bool):
            raise MaskError("bad_shape", "'smooth' must be true or false")
        corners = [geometry.to_mask(x, y) for x, y in points]
        packed = b""
        for index, (px, py) in enumerate(corners):
            if smooth:
                # What darktable's path tool stores for a node in state NORMAL (_path_init_ctrl_points):
                # the Bezier form of a Catmull-Rom spline through the corners, closed around the ends.
                (ax, ay), (bx, by) = corners[index - 1], corners[(index + 1) % len(corners)]
                packed += struct.pack("<8fi", px, py, px + (ax - bx) / 6, py + (ay - by) / 6,
                                      px + (bx - ax) / 6, py + (by - ay) / 6, feather, feather, STATE_NORMAL)
            else:
                # Control points on the corner give straight edges; state 2 keeps them as given.
                packed += struct.pack("<8fi", px, py, px, py, px, py, feather, feather, STATE_USER)
        return TYPE_PATH, packed, len(points)

    x, y = geometry.to_mask(_number(spec, "x"), _number(spec, "y"))
    if kind == "circle":
        radius = geometry.length_to_mask(_number(spec, "radius", None, 0.0005, 2.0))
        return TYPE_CIRCLE, struct.pack("<4f", x, y, radius, feather), 1
    if kind == "ellipse":
        radius_x = geometry.length_to_mask(_number(spec, "radius_x", None, 0.0005, 2.0))
        radius_y = geometry.length_to_mask(_number(spec, "radius_y", None, 0.0005, 2.0))
        rotation = geometry.angle_to_mask(_number(spec, "rotation", 0.0, -360.0, 360.0))
        # flags 0: the feather is a fixed distance around the ellipse.
        return TYPE_ELLIPSE, struct.pack("<6fi", x, y, radius_x, radius_y, rotation, feather, 0), 1
    # gradient: `rotation` is the on-screen direction in which the mask fades out.
    rotation = _gradient_rotation(_number(spec, "rotation", 90.0, -360.0, 360.0), geometry)
    softness = _number(spec, "softness", 0.5, 0.0, 1.0)
    return TYPE_GRADIENT, struct.pack("<6fi", x, y, rotation, softness, 0.0, 0.0, 2), 1


def _gradient_rotation(display_degrees: float, geometry: Geometry) -> float:
    """darktable's gradient angle for a mask that fades out towards `display_degrees`.

    On screen 0 is right and 90 is down, so the default (90) covers the top of the photo: a sky.
    Measured against real renders: darktable's own angle runs the other way round, and its
    rotation r fades towards the direction (90 - r).
    """
    return _wrap_degrees(90.0 - geometry.angle_to_mask(display_degrees))


def _wrap_degrees(value: float) -> float:
    value = math.fmod(value, 360.0)
    if value > 180.0:
        value -= 360.0
    if value <= -180.0:
        value += 360.0
    return value


def _angle_to_display(mask_degrees: float, geometry: Geometry) -> float:
    """The inverse of `Geometry.angle_to_mask`: a stored angle as an on-screen angle."""
    a = math.radians(mask_degrees - (geometry.rotation[0] if geometry.rotation is not None else 0.0))
    dx, dy = math.cos(a), math.sin(a)
    if geometry.orientation & _FLIP_Y:
        dy = -dy
    if geometry.orientation & _FLIP_X:
        dx = -dx
    if geometry.orientation & _SWAP_XY:
        dx, dy = dy, dx
    return math.degrees(math.atan2(dy, dx))


def describe_form(form: Form, geometry: Geometry | None, digits: int = 4) -> dict[str, Any]:
    """A readable summary of a stored shape, in displayed-photo fractions when possible.

    Everything reported is the exact inverse of what `build_shape` accepts, so
    `describe_form(build_shape(spec))` gives back `spec`: circles report x, y, radius; ellipses
    x, y, radius_x, radius_y and rotation (degrees, equivalent modulo 180, reported in -90..90);
    polygons their `points`; gradients x, y and the on-screen `rotation` (0..360) plus
    `softness`. Clone/heal spots add `source_x` / `source_y`.
    """
    info: dict[str, Any] = {"id": form.id, "name": form.name, "type": form.kind}
    if geometry is None or form.is_group:
        return info

    def size(mask_length: float) -> float:
        return round(geometry.length_to_display(mask_length), digits)

    def place(px: float, py: float) -> list[float]:
        return [round(v, digits) for v in geometry.to_display(px, py)]

    try:
        if form.type & TYPE_CIRCLE:
            cx, cy, radius, border = struct.unpack_from("<4f", form.points)
            info["radius"], info["feather"] = size(radius), size(border)
        elif form.type & TYPE_ELLIPSE:
            cx, cy, radius_x, radius_y, rotation, border = struct.unpack_from("<6f", form.points)
            info["radius_x"], info["radius_y"], info["feather"] = size(radius_x), size(radius_y), size(border)
            turn = round(math.fmod(_angle_to_display(rotation, geometry), 180.0), max(digits - 2, 2))
            info["rotation"] = turn - 180.0 if turn > 90.0 else turn + 180.0 if turn <= -90.0 else turn
        elif form.type & TYPE_GRADIENT:
            cx, cy, rotation, softness = struct.unpack_from("<4f", form.points)
            info["rotation"] = round(_angle_to_display(90.0 - rotation, geometry), max(digits - 2, 2)) % 360.0
            info["softness"] = round(softness, digits)
        elif form.type & TYPE_PATH:
            nodes = [_PATH_POINT.unpack_from(form.points, _PATH_POINT.size * i) for i in range(form.count)]
            info["points"] = [place(node[0], node[1]) for node in nodes]
            info["smooth"] = all(node[8] & STATE_NORMAL for node in nodes)
            info["feather"] = size(nodes[0][6])
            cx = cy = None
        elif form.type & TYPE_BRUSH:
            nodes = [_BRUSH_POINT.unpack_from(form.points, _BRUSH_POINT.size * i) for i in range(form.count)]
            info["points"] = [place(node[0], node[1]) for node in nodes]
            info["width"] = size(2 * nodes[0][6])
            info["hardness"] = round(nodes[0][9], digits)
            info["smooth"] = all(node[10] & STATE_NORMAL for node in nodes)
            cx = cy = None
        else:
            return info
        if cx is not None:
            info["x"], info["y"] = place(cx, cy)
        if form.type & TYPE_CLONE:
            info["source_x"], info["source_y"] = place(*struct.unpack("<2f", form.source[:8]))
    except (struct.error, IndexError):
        pass
    return info


# ---- the sidecar ----------------------------------------------------------------------------

def _register_namespaces(text: str) -> None:
    for _event, (prefix, uri) in ET.iterparse(StringIO(text), events=["start-ns"]):
        if prefix:
            ET.register_namespace(prefix, uri)


@dataclass
class HistoryItem:
    element: ET.Element

    def _get(self, key: str, default: str = "") -> str:
        return self.element.get(_DT + key, default)

    @property
    def num(self) -> int:
        return int(self._get("num", "0"))

    @property
    def operation(self) -> str:
        return self._get("operation")

    @property
    def enabled(self) -> bool:
        return self._get("enabled", "1") != "0"

    @property
    def multi_priority(self) -> int:
        return int(self._get("multi_priority", "0"))

    @property
    def multi_name(self) -> str:
        return self._get("multi_name")

    @property
    def modversion(self) -> int:
        return int(self._get("modversion", "0"))

    @property
    def blendop_version(self) -> int:
        return int(self._get("blendop_version", "0"))

    @property
    def params(self) -> bytes:
        return decode_blob(self._get("params"))

    @property
    def blendop(self) -> bytes:
        return decode_blob(self._get("blendop_params"))


@dataclass
class Sidecar:
    """A parsed darktable XMP sidecar that can gain masks and history entries."""

    tree: ET.ElementTree
    description: ET.Element
    history_seq: ET.Element
    masks_seq: ET.Element
    _next_id: int = field(default=0, repr=False)

    @classmethod
    def parse(cls, text: str) -> "Sidecar":
        try:
            _register_namespaces(text)
            root = ET.fromstring(text)
        except ET.ParseError as exc:
            raise MaskError("bad_sidecar", f"the sidecar is not valid XML: {exc}") from exc
        description = next((el for el in root.iter(_RDF + "Description")
                            if el.get(_DT + "history_end") is not None), None)
        if description is None:
            raise MaskError("bad_sidecar", "the sidecar has no darktable edit history",
                            hint="Make at least one edit to the photo in darktable first.")
        version = description.get(_DT + "xmp_version", "")
        if version != "5":
            raise MaskError("unsupported_version", f"sidecar format version {version or '?'} is not supported "
                            "(expected 5, darktable 4.x-5.x)")
        history_seq = cls._sequence(description, "history")
        masks_seq = cls._sequence(description, "masks_history")
        return cls(ET.ElementTree(root), description, history_seq, masks_seq)

    @staticmethod
    def _sequence(description: ET.Element, name: str) -> ET.Element:
        holder = description.find(_DT + name)
        if holder is None:
            holder = ET.SubElement(description, _DT + name)
        seq = holder.find(_RDF + "Seq")
        if seq is None:
            seq = ET.SubElement(holder, _RDF + "Seq")
        return seq

    def to_text(self) -> str:
        return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(
            self.tree.getroot(), encoding="unicode") + "\n"

    # -- history --

    @property
    def history_end(self) -> int:
        return int(self.description.get(_DT + "history_end", "0"))

    def active_history(self) -> list[HistoryItem]:
        items = [HistoryItem(el) for el in self.history_seq.findall(_RDF + "li")]
        return sorted((item for item in items if item.num < self.history_end), key=lambda item: item.num)

    def latest(self, operation: str, instance: int = 0) -> HistoryItem | None:
        """The entry that currently defines `operation` (the last one below history_end)."""
        found = None
        for item in self.active_history():
            if item.operation == operation and item.multi_priority == instance:
                found = item
        return found

    def operations(self) -> list[str]:
        return sorted({item.operation for item in self.active_history()})

    def _truncate_redo(self) -> None:
        """Drop entries above history_end (undone steps), as darktable does on a new edit."""
        end = self.history_end
        for el in list(self.history_seq.findall(_RDF + "li")):
            if int(el.get(_DT + "num", "0")) >= end:
                self.history_seq.remove(el)
        for el in list(self.masks_seq.findall(_RDF + "li")):
            if int(el.get(_DT + "mask_num", "0")) >= end:
                self.masks_seq.remove(el)

    def append_history(self, attributes: dict[str, str], forms: list[Form]) -> int:
        """Add one history entry carrying the complete list of mask forms; return its number."""
        self._truncate_redo()
        num = self.history_end
        entry = ET.SubElement(self.history_seq, _RDF + "li")
        entry.set(_DT + "num", str(num))
        for key, value in attributes.items():
            if key != "num":
                entry.set(_DT + key, value)
        for form in forms:
            row = ET.SubElement(self.masks_seq, _RDF + "li")
            for key, value in (("mask_num", num), ("mask_id", form.id), ("mask_type", form.type),
                               ("mask_name", form.name), ("mask_version", form.version),
                               ("mask_points", encode_blob(form.points)), ("mask_nb", form.count),
                               ("mask_src", encode_blob(form.source))):
                row.set(_DT + key, str(value))
        self.description.set(_DT + "history_end", str(num + 1))
        # The stored hashes describe the old history; darktable recomputes them when absent.
        for key in ("history_current_hash", "history_auto_hash", "history_basic_hash"):
            self.description.attrib.pop(_DT + key, None)
        return num

    # -- pipeline order (needed for extra instances of a module) --

    @property
    def iop_order_version(self) -> int:
        try:
            return int(self.description.get(_DT + "iop_order_version", "0"))
        except ValueError:
            return 0

    def iop_order_list(self) -> list[tuple[str, int]]:
        """The pipeline as (module, instance) pairs: the explicit list darktable writes when a module
        has several instances (or a custom order), else the built-in order named by the version."""
        text = self.description.get(_DT + "iop_order_list")
        if text:
            parts = text.split(",")
            try:
                if len(parts) % 2:
                    raise ValueError("odd number of fields")
                return [(parts[i], int(parts[i + 1])) for i in range(0, len(parts), 2)]
            except ValueError as exc:
                raise MaskError("bad_sidecar", f"unreadable iop_order_list in the sidecar: {exc}") from exc
        names = BUILTIN_ORDERS.get(self.iop_order_version)
        if names is None:
            raise MaskError("unsupported_order", f"this photo uses module order version {self.iop_order_version}; "
                            "only darktable 5.x's built-in orders (v5.0 RAW and JPEG) are supported for extra "
                            "instances", hint="Reset the module order in darktable (module order: v5.0) first.")
        return [(name, 0) for name in names]

    def set_iop_order_list(self, entries: list[tuple[str, int]]) -> None:
        self.description.set(_DT + "iop_order_list", ",".join(f"{name},{number}" for name, number in entries))

    # -- masks --

    def forms(self) -> list[Form]:
        """The mask forms in effect: the newest complete snapshot below history_end."""
        rows = [el for el in self.masks_seq.findall(_RDF + "li")
                if int(el.get(_DT + "mask_num", "0")) < self.history_end]
        if not rows:
            return []
        newest = max(int(el.get(_DT + "mask_num", "0")) for el in rows)
        forms = []
        for el in rows:
            if int(el.get(_DT + "mask_num", "0")) != newest:
                continue
            forms.append(Form(id=int(el.get(_DT + "mask_id", "0")), type=int(el.get(_DT + "mask_type", "0")),
                              name=el.get(_DT + "mask_name", "form"),
                              points=decode_blob(el.get(_DT + "mask_points", "")),
                              count=int(el.get(_DT + "mask_nb", "0")),
                              source=decode_blob(el.get(_DT + "mask_src", "")),
                              version=int(el.get(_DT + "mask_version", "0"))))
        stale = [form.version for form in forms if form.version != MASKS_VERSION]
        if stale:
            raise MaskError("unsupported_version", f"this photo has masks in format version {stale[0]}; "
                            f"only version {MASKS_VERSION} (darktable 5.x) is supported",
                            hint="Open the photo in darktable and touch a mask so it is upgraded.")
        return forms

    def new_form_id(self, forms: list[Form]) -> int:
        """A positive id not used by any form (darktable uses timestamps; any unique int works)."""
        used = {form.id for form in forms}
        candidate = max([self._next_id, 1_700_000_000, *used]) + 1
        self._next_id = candidate
        return candidate

    # -- geometry --

    def geometry(self, width: int, height: int, exif_orientation: int | None,
                 swapped: bool | None = None) -> Geometry:
        """Work out how the displayed photo relates to mask space from the active history.

        `swapped` is whether darktable reports the final image with width and height exchanged;
        it is used to sanity-check (or stand in for) the EXIF orientation.
        """
        warnings: list[str] = []
        crop_entry = self.latest("crop")
        if crop_entry is not None and crop_entry.enabled:
            swapped = None  # a crop can change the aspect on its own; the size check says nothing
        orientation = 0
        flip = self.latest("flip")
        if flip is not None and flip.enabled and len(flip.params) >= 4:
            orientation = struct.unpack_from("<i", flip.params)[0]
        elif flip is None or flip.enabled:
            orientation = -1  # no entry: the module's default is automatic
        if orientation == -1:
            if exif_orientation in EXIF_TO_ORIENTATION:
                orientation = EXIF_TO_ORIENTATION[exif_orientation]
            elif swapped:
                raise MaskError("orientation_unknown", "could not read this file's orientation, and the photo "
                                "is displayed rotated", hint="Rotate the photo explicitly in darktable's "
                                "orientation module (so the rotation is stored in the edit), then retry.")
            else:
                orientation = 0
                if exif_orientation is None and swapped is None:
                    warnings.append("orientation could not be read; assumed unrotated")
        if swapped is not None and bool(orientation & _SWAP_XY) != swapped:
            warnings.append("the stored orientation disagrees with darktable's reported image size; "
                            "check mask positions with get_preview")

        crop = (0.0, 0.0, 1.0, 1.0)
        entry = self.latest("crop")
        if entry is not None and entry.enabled and len(entry.params) >= 16:
            left, top, right, bottom = struct.unpack_from("<4f", entry.params)
            if 0.0 <= left < right <= 1.0 and 0.0 <= top < bottom <= 1.0:
                crop = (left, top, right, bottom)

        border = (0, 0, 0, 0)
        entry = self.latest("rawprepare")
        if entry is not None and entry.enabled and len(entry.params) >= 16:
            candidate = struct.unpack_from("<4i", entry.params)
            if all(v >= 0 for v in candidate) and candidate[0] + candidate[2] < width \
                    and candidate[1] + candidate[3] < height:
                border = candidate

        rotation = None
        for operation in _EARLY_GEOMETRY:
            entry = self.latest(operation)
            if entry is not None and entry.enabled:
                if operation == "ashift":
                    inner = (float(width - border[0] - border[2]), float(height - border[1] - border[3]))
                    rotation, problem = self._plain_rotation(entry, inner)
                    if problem is not None:
                        warnings.append(f"rotate and perspective is active ({problem}); mask positions are "
                                        "approximate — check with get_preview")
                    continue
                warnings.append(f"{_UNMODELLED_GEOMETRY[operation]} is active; mask positions are approximate "
                                "— check with get_preview")
        geometry = Geometry(width, height, orientation, crop, border, tuple(warnings), rotation)
        from . import borders                      # (imports this module)
        try:
            frame = borders.frame_of(self, *geometry.display_size)
        except MaskError:
            frame = None
            warnings.append("a frame of a version this server does not know is active; mask positions are "
                            "approximate — check with get_preview")
            geometry = replace(geometry, warnings=tuple(warnings))
        return geometry if frame is None else replace(geometry, frame=frame)

    def _plain_rotation(self, entry: HistoryItem, inner: tuple[float, float]
                        ) -> tuple[tuple[float, float, float, float, float] | None, str | None]:
        """Read the `ashift` entry as a plain rotation: (rotation, None) when it is exactly that (or
        does nothing: then rotation is None), else (None, why it is not modelled). Anything that is
        not provably a plain rotation, in a module order this was checked for, stays unmodelled."""
        params = entry.params
        if entry.modversion != _ASHIFT_VERSION or len(params) != _ASHIFT_SIZE:
            return None, "settings in an unsupported version"
        (degrees, shift_v, shift_h, shear, _f, _c, _o, aspect, mode, _crop,
         cl, cr, ct, cb) = struct.unpack_from(_ASHIFT_HEAD, params)
        if any(not math.isfinite(v) for v in (degrees, shift_v, shift_h, shear, aspect)):
            return None, "unreadable settings"
        if any(abs(v) > 1e-6 for v in (shift_v, shift_h, shear)):
            return None, "lens shift or shear"
        if mode == 1 and abs(aspect - 1.0) > 1e-4:
            return None, "aspect adjustment"
        if any(not math.isfinite(v) for v in (cl, cr, ct, cb)):
            cl, cr, ct, cb = 0.0, 1.0, 0.0, 1.0           # darktable treats a NaN box as "not cropped"
        if not (0.0 <= cl < cr <= 1.0 and 0.0 <= ct < cb <= 1.0):
            return None, "an unreadable crop box"
        if abs(degrees) > _MAX_MODELLED_ROTATION:
            return None, f"rotation beyond {_MAX_MODELLED_ROTATION:g} degrees"
        if abs(degrees) < 1e-4 and (cl, cr, ct, cb) == (0.0, 1.0, 0.0, 1.0):
            return None, None                              # ashift's own "neutral": it does nothing
        if len({i.multi_priority for i in self.active_history() if i.operation == "ashift"}) > 1:
            return None, "several instances"
        try:
            names = [name for name, _number in self.iop_order_list()]
            if not names.index("ashift") < names.index("flip") < names.index("crop"):
                return None, "a custom module order"
        except (MaskError, ValueError):
            return None, "a module order that is not darktable 5.x's built-in one"
        rotation = (float(degrees), float(cl), float(cr), float(ct), float(cb))
        if min(Geometry(int(inner[0]), int(inner[1]), rotation=rotation)._rotated[4:6]) < 4:
            return None, "a crop box that leaves almost nothing"
        return rotation, None

    def runs_before_rotation(self, operation: str) -> bool:
        """True when `operation` sits before `ashift` in this photo's pipeline order: its shapes are
        then placed on the photo before it is rotated."""
        try:
            names = [name for name, _number in self.iop_order_list()]
            return names.index(operation) < names.index("ashift")
        except (MaskError, ValueError):
            return False


# ---- attaching masks to a module ------------------------------------------------------------

def _entry_attributes(item: HistoryItem) -> dict[str, str]:
    return {key[len(_DT):]: value for key, value in item.element.attrib.items() if key.startswith(_DT)}


def _require_blend(item: HistoryItem) -> bytearray:
    if item.blendop_version != BLENDOP_VERSION:
        raise MaskError("unsupported_version", f"'{item.operation}' stores blend settings in version "
                        f"{item.blendop_version}; only version {BLENDOP_VERSION} (darktable 5.6) is supported")
    blend = bytearray(item.blendop)
    if len(blend) != _BLEND_SIZE:
        raise MaskError("unsupported_version", f"unexpected blend settings size {len(blend)} for "
                        f"'{item.operation}' (expected {_BLEND_SIZE})")
    return blend


def _group_entry(shape_id: int, group_id: int, state: int, opacity: float) -> bytes:
    return struct.pack("<iiif", shape_id, group_id, state, opacity)


def _find(forms: list[Form], form_id: int) -> Form | None:
    return next((form for form in forms if form.id == form_id), None)


def _combine_state(spec: dict[str, Any], first: bool) -> int:
    combine = spec.get("combine", "union")
    if combine not in COMBINE_STATES:
        raise MaskError("bad_shape", f"'combine' must be one of {sorted(COMBINE_STATES)}")
    state = STATE_USE | STATE_SHOW
    # darktable ignores the operator on a group's first shape; it starts the mask.
    return state if first else state | COMBINE_STATES[combine]


def _combine_name(state: int, first: bool) -> str:
    if not first:
        for name, bit in COMBINE_STATES.items():
            if state & bit:
                return name
    return "union"


_EDIT_KEYS = {"circle": ("x", "y", "radius"), "ellipse": ("x", "y", "radius_x", "radius_y", "rotation"),
              "polygon": ("points", "smooth"), "gradient": ("x", "y", "rotation", "softness"),
              "brush": ("points", "width", "hardness", "smooth")}
_SIZE_KEYS = ("radius", "radius_x", "radius_y", "width")


def _pair(value: Any, name: str, low: float, high: float) -> tuple[float, float]:
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                   or not low <= v <= high for v in value)):
        raise MaskError("bad_change", f"'{name}' must be [x, y] with values from {low:g} to {high:g}")
    return float(value[0]), float(value[1])


def edit_mask(sidecar: Sidecar, operation: str, shape_id: Any, geometry: Geometry, changes: Any = None,
              move: Any = None, scale: Any = None, remove: bool = False, instance: int = 0) -> dict[str, Any]:
    """Change or remove ONE shape of a module's drawn mask (or one retouch spot), keeping the rest.

    The shape is read back as `list_masks` reports it, `move` ([dx, dy], display fractions) and
    `scale` (a factor on its size, about its centre) are applied, then the keys in `changes`
    replace the corresponding values, and the shape is rebuilt in place under the same id.
    """
    if isinstance(shape_id, bool) or not isinstance(shape_id, int):
        raise MaskError("bad_shape_id", "shape_id must be an integer id from list_masks")
    item = sidecar.latest(operation, instance)
    if item is None:
        raise MaskError("module_not_in_history", f"'{operation}' has no entry in this photo's edit history")
    blend = _require_blend(item)
    forms = sidecar.forms()
    group = _find(forms, struct.unpack_from("<i", blend, _OFF_MASK_ID)[0])
    if group is None or not group.is_group:
        raise MaskError("no_mask", f"'{operation}' has no drawn mask" if operation != "retouch"
                        else "this photo has no retouch spots")
    members = group.members()
    index = next((i for i, member in enumerate(members) if member[0] == shape_id), None)
    form = _find(forms, shape_id)
    if index is None or form is None:
        raise MaskError("unknown_shape", f"'{operation}' has no shape with id {shape_id}",
                        hint=f"Its shapes: {[member[0] for member in members]} (see list_masks).")
    retouch = operation == "retouch"
    attributes = _entry_attributes(item)
    shared = any(other.is_group and other.id != group.id and shape_id in {m[0] for m in other.members()}
                 for other in forms)

    if remove:
        if changes or move is not None or scale is not None:
            raise MaskError("bad_change", "remove=true takes no changes, move or scale")
        del members[index]
        if not shared:
            forms = [f for f in forms if f.id != shape_id]
        if retouch:
            rows, tail = _retouch_unpack(item)
            attributes["params"] = encode_blob(_retouch_pack([row for row in rows if row[0] != shape_id], tail))
        if members:
            if not retouch and index == 0:   # the new first shape starts the mask: no operator
                first = members[0]
                members[0] = (first[0], first[1], STATE_USE | STATE_SHOW, first[3])
            group.points = b"".join(_group_entry(*member) for member in members)
            group.count = len(members)
        else:
            forms = [f for f in forms if f.id != group.id]
            struct.pack_into("<i", blend, _OFF_MASK_ID, 0)
            if not retouch:
                mode = struct.unpack_from("<I", blend, _OFF_MASK_MODE)[0] & ~MASK_DRAWN
                struct.pack_into("<I", blend, _OFF_MASK_MODE, mode)
                _collapse_uniform(blend)
        attributes["blendop_params"] = encode_blob(bytes(blend))
        num = sidecar.append_history(attributes, forms)
        return {"module": operation, "history_item": num, "removed": shape_id, "shapes_in_mask": len(members),
                "warnings": []}

    if geometry.rotation is not None and sidecar.runs_before_rotation(operation):
        raise MaskError("mask_before_rotation", f"'{operation}' runs before the photo is rotated, so its "
                        "shapes cannot be placed exactly",
                        hint="Remove the rotation (straighten(0)), edit the mask, then straighten again.")
    kind = form.kind
    if kind not in _EDIT_KEYS:
        raise MaskError("unsupported_shape", f"shape {shape_id} is a {kind}, which cannot be edited here")
    current = describe_form(form, geometry, digits=9)
    spec: dict[str, Any] = {"type": kind}
    for key in _EDIT_KEYS[kind] + ("feather", "source_x", "source_y"):
        if key in current:
            spec[key] = current[key]
    spec["opacity"] = members[index][3]
    if not retouch:
        spec["combine"] = _combine_name(members[index][2], index == 0)
    if changes is None:
        changes = {}
    if not isinstance(changes, dict):
        raise MaskError("bad_change", "changes must be an object such as {\"radius\": 0.12}")
    if changes.get("type", kind) != kind:
        raise MaskError("bad_change", f"a {kind} cannot be turned into a {changes['type']}; remove it and "
                        "add the new shape")
    if not changes and move is None and scale is None:
        raise MaskError("bad_change", "nothing to change: give changes, move, scale or remove=true")

    if move is not None:
        dx, dy = _pair(move, "move", -1.0, 1.0)
        if "points" in spec:
            spec["points"] = [[x + dx, y + dy] for x, y in spec["points"]]
        else:
            spec["x"], spec["y"] = spec["x"] + dx, spec["y"] + dy
        if "source_x" in spec:   # a heal/clone spot keeps sampling from the same offset
            spec["source_x"], spec["source_y"] = spec["source_x"] + dx, spec["source_y"] + dy
    if scale is not None:
        if isinstance(scale, bool) or not isinstance(scale, (int, float)) or not 0.05 <= scale <= 20:
            raise MaskError("bad_change", "scale must be a number from 0.05 to 20 (1 = unchanged)")
        if kind == "gradient":
            raise MaskError("bad_change", "a gradient has no size; change its 'softness' instead")
        for key in _SIZE_KEYS:
            if key in spec:
                spec[key] = spec[key] * scale
        if "points" in spec:
            # About the centre, in screen proportions (x and y fractions are of different lengths).
            cx = sum(p[0] for p in spec["points"]) / len(spec["points"])
            cy = sum(p[1] for p in spec["points"]) / len(spec["points"])
            spec["points"] = [[cx + (x - cx) * scale, cy + (y - cy) * scale] for x, y in spec["points"]]
    spec.update(changes)

    for key in ("x", "y", "source_x", "source_y"):
        if key in spec and isinstance(spec[key], float) and -1e-6 < spec[key] < 0:
            spec[key] = 0.0
    try:
        mask_type, points, count = build_shape(spec, geometry, frozenset({"source_x", "source_y"})
                                               if form.type & TYPE_CLONE else frozenset())
    except MaskError as exc:
        raise MaskError(exc.code, f"the edited shape is not valid: {exc}",
                        hint=exc.hint or "After the change every coordinate must stay inside the photo (0..1).")
    form.points, form.count = points, count
    if form.type & TYPE_CLONE:
        form.source = struct.pack("<2f", *geometry.to_mask(_number(spec, "source_x"), _number(spec, "source_y")))
    opacity = _number(spec, "opacity", 1.0, 0.0, 1.0)
    state = STATE_USE | STATE_SHOW if retouch else _combine_state(spec, index == 0)
    members[index] = (shape_id, members[index][1], state, opacity)
    group.points = b"".join(_group_entry(*member) for member in members)
    num = sidecar.append_history(attributes, forms)
    described = describe_form(form, geometry)
    described["opacity"] = round(opacity, 3)
    warnings = list(geometry.warnings)
    if shared:
        warnings.append("this shape is also used by another module's mask, which changed with it")
    return {"module": operation, "history_item": num, "shape": described, "shapes_in_mask": len(members),
            "warnings": warnings}


def add_mask(sidecar: Sidecar, operation: str, shapes: list[Any], geometry: Geometry,
             invert: bool = False, replace_existing: bool = False, instance: int = 0) -> dict[str, Any]:
    """Limit `operation` to the given drawn shapes by appending a history entry."""
    if operation == "retouch":
        raise MaskError("bad_module", "retouch keeps its own shapes; use the retouch tool instead")
    if not isinstance(shapes, list) or not 1 <= len(shapes) <= 50:
        raise MaskError("bad_shape", "shapes must be a list of 1 to 50 shape objects")
    if geometry.rotation is not None and sidecar.runs_before_rotation(operation):
        raise MaskError("mask_before_rotation", f"'{operation}' runs before the photo is rotated, so shapes "
                        "drawn on it are placed on the unrotated photo, which is not modelled",
                        hint="Remove the rotation (straighten(0)), add the mask, then straighten again.")
    item = sidecar.latest(operation, instance)
    if item is None:
        raise MaskError("module_not_in_history", f"'{operation}' has no entry in this photo's edit history",
                        hint="Change one of the module's settings (or enable it) first, then add the mask. "
                             f"Modules in the history: {sidecar.operations()}")
    blend = _require_blend(item)
    forms = sidecar.forms()

    group_id = struct.unpack_from("<i", blend, _OFF_MASK_ID)[0]
    group = _find(forms, group_id) if group_id else None
    if group is not None and replace_existing:
        forms = _without_group(forms, group)
        group = None
    if group is None:
        group = Form(id=sidecar.new_form_id(forms), type=TYPE_GROUP, name=f"grp {operation}",
                     points=b"", count=0)
        forms.append(group)

    added = []
    for spec in shapes:
        mask_type, points, count = build_shape(spec, geometry)
        opacity = _number(spec, "opacity", 1.0, 0.0, 1.0)
        shape = Form(id=sidecar.new_form_id(forms), type=mask_type,
                     name=f"{_SHAPE_NAMES[mask_type]} #{len(forms) + 1}", points=points, count=count)
        forms.append(shape)
        group.points += _group_entry(shape.id, group.id, _combine_state(spec, group.count == 0), opacity)
        group.count += 1
        added.append(shape.id)

    mode = struct.unpack_from("<I", blend, _OFF_MASK_MODE)[0] | MASK_ENABLED | MASK_DRAWN
    combine = struct.unpack_from("<I", blend, _OFF_MASK_COMBINE)[0]
    combine = (combine | COMBINE_INVERT_DRAWN) if invert else (combine & ~COMBINE_INVERT_DRAWN)
    struct.pack_into("<I", blend, _OFF_MASK_MODE, mode)
    struct.pack_into("<I", blend, _OFF_MASK_COMBINE, combine)
    struct.pack_into("<i", blend, _OFF_MASK_ID, group.id)

    attributes = _entry_attributes(item)
    attributes["blendop_params"] = encode_blob(bytes(blend))
    num = sidecar.append_history(attributes, forms)
    return {"module": operation, "history_item": num, "shapes_added": len(added),
            "shapes_in_mask": group.count, "inverted": invert, "warnings": list(geometry.warnings)}


def _without_group(forms: list[Form], group: Form) -> list[Form]:
    """Remove a group and the shapes that no other group uses."""
    member_ids = {member[0] for member in group.members()}
    others = set()
    for form in forms:
        if form.is_group and form.id != group.id:
            others |= {member[0] for member in form.members()}
    drop = (member_ids - others) | {group.id}
    return [form for form in forms if form.id not in drop]


def clear_mask(sidecar: Sidecar, operation: str, instance: int = 0, kind: str = "all") -> dict[str, Any]:
    """Remove masks from `operation`: the drawn one, the parametric one, or both (`kind="all"`).

    For retouch every spot is removed. Opacity and blend mode survive; when they are still at
    their defaults the module goes back to "blending off".
    """
    if kind not in ("all", "drawn", "parametric"):
        raise MaskError("bad_kind", "kind must be 'all', 'drawn' or 'parametric'")
    item = sidecar.latest(operation, instance)
    if item is None:
        raise MaskError("module_not_in_history", f"'{operation}' has no entry in this photo's edit history")
    blend = _require_blend(item)
    forms = sidecar.forms()
    group_id = struct.unpack_from("<i", blend, _OFF_MASK_ID)[0]
    group = _find(forms, group_id) if group_id else None
    mode = struct.unpack_from("<I", blend, _OFF_MASK_MODE)[0]
    drop_drawn = group is not None and kind in ("all", "drawn")
    drop_parametric = bool(mode & MASK_PARAMETRIC) and operation != "retouch" and kind in ("all", "parametric")
    if not (drop_drawn or drop_parametric):
        label = {"all": "mask", "drawn": "drawn mask", "parametric": "parametric mask"}[kind]
        raise MaskError("no_mask", f"'{operation}' has no {label}")
    removed = group.count if drop_drawn else 0
    attributes = _entry_attributes(item)
    if drop_drawn:
        forms = _without_group(forms, group)
        struct.pack_into("<i", blend, _OFF_MASK_ID, 0)
        mode &= ~MASK_DRAWN
        if operation == "retouch":
            attributes["params"] = encode_blob(_retouch_pack([], _retouch_unpack(item)[1]))
    if drop_parametric:
        mode &= ~MASK_PARAMETRIC
        _reset_parametric(blend)
    if operation != "retouch":
        struct.pack_into("<I", blend, _OFF_MASK_MODE, mode)
        _collapse_uniform(blend)
    attributes["blendop_params"] = encode_blob(bytes(blend))
    num = sidecar.append_history(attributes, forms)
    return {"module": operation, "history_item": num, "shapes_removed": removed,
            "parametric_removed": drop_parametric}


def list_masks(sidecar: Sidecar, geometry: Geometry | None) -> dict[str, Any]:
    """Describe which modules carry drawn masks and what shapes they contain."""
    forms = sidecar.forms()
    by_id = {form.id: form for form in forms}
    latest: dict[tuple[str, int], HistoryItem] = {}
    for item in sidecar.active_history():
        latest[(item.operation, item.multi_priority)] = item
    modules = []
    for (operation, instance), item in sorted(latest.items()):
        if item.blendop_version != BLENDOP_VERSION:
            continue
        blend = item.blendop
        if len(blend) != _BLEND_SIZE:
            continue
        group = by_id.get(struct.unpack_from("<i", blend, _OFF_MASK_ID)[0])
        if group is not None and not group.is_group:
            group = None
        blending = describe_blend(blend)
        if group is None and not blending["active"] and instance == 0:
            continue  # (an extra instance is always listed, so its number can be found)
        shapes = []
        for index, member in enumerate(group.members() if group is not None else []):
            if member[0] in by_id:
                shape = describe_form(by_id[member[0]], geometry)
                shape["opacity"] = round(member[3], 3)
                if operation != "retouch":
                    shape["combine"] = _combine_name(member[2], index == 0)
                shapes.append(shape)
        entry = {"module": operation, "instance": instance, "enabled": item.enabled,
                 "inverted": bool(struct.unpack_from("<I", blend, _OFF_MASK_COMBINE)[0]
                                  & COMBINE_INVERT_DRAWN) and group is not None,
                 "shapes": shapes, "blend": blending["blend"], "parametric": blending["parametric"]}
        if instance:
            entry["name"] = item.multi_name
        modules.append(entry)
    warnings = list(geometry.warnings) if geometry else []
    if geometry is not None and geometry.rotation is not None:
        early = sorted({m["module"] for m in modules if m["shapes"] and sidecar.runs_before_rotation(m["module"])})
        if early:
            warnings.append(f"{early} run before the photo is rotated; their shapes are reported on the "
                            "rotated photo and are approximate — check with get_preview")
    return {"modules": modules, "form_count": len(forms), "warnings": warnings}


# ---- retouch --------------------------------------------------------------------------------

_RETOUCH_DEFAULT_TAIL = (2, 0, 0, 0, -3.0, 0.0, 3.0, 0, 10.0, 0, 0.0, 0.0, 0.0, 0.0, 2000)
_SPOT_KEYS = frozenset({"mode", "source_x", "source_y", "blur_radius", "fill_color", "fill_brightness"})


def _default_blend() -> bytes:
    """darktable's default blend settings (blending off, scene-referred RGB)."""
    head = struct.pack("<IiIffIiIfIffffI2I", 0, 4, 0x18, 0.0, 100.0, 0, 0, 0, 0.0, 5,
                       0.0, 0.0, 0.0, 0.0, 1, 0, 0)
    blob = (head + struct.pack("<64f", *([0.0, 0.0, 1.0, 1.0] * 16)) + bytes(64) + bytes(20)
            + struct.pack("<iii", 0, -1, 0))  # raster mask: instance 0, id "none" (-1), not inverted
    assert len(blob) == _BLEND_SIZE
    return blob


def _retouch_unpack(item: HistoryItem | None) -> tuple[list[tuple], tuple]:
    """Return (used shape rows, tail fields) from a retouch history entry, or defaults."""
    if item is None:
        return [], _RETOUCH_DEFAULT_TAIL
    if item.modversion != RETOUCH_VERSION:
        raise MaskError("unsupported_version", f"this photo's retouch settings are version {item.modversion}; "
                        f"only version {RETOUCH_VERSION} is supported")
    params = item.params
    if len(params) != _RETOUCH_SIZE:
        raise MaskError("unsupported_version", f"unexpected retouch settings size {len(params)}")
    rows = [_RETOUCH_FORM.unpack_from(params, _RETOUCH_FORM.size * i) for i in range(_RETOUCH_FORMS)]
    tail = _RETOUCH_TAIL.unpack_from(params, _RETOUCH_FORM.size * _RETOUCH_FORMS)
    return [row for row in rows if row[0] != 0], tail


def _retouch_pack(rows: list[tuple], tail: tuple) -> bytes:
    empty = _RETOUCH_FORM.pack(0, 0, 0, 0, 0.0, 0, 0.0, 0.0, 0.0, 0.0, 0)
    body = b"".join(_RETOUCH_FORM.pack(*row) for row in rows) + empty * (_RETOUCH_FORMS - len(rows))
    return body + _RETOUCH_TAIL.pack(*tail)


def _spot_source(spec: dict[str, Any], geometry: Geometry) -> tuple[tuple[float, float], bool]:
    """Where a clone/heal spot samples from, in display fractions; (point, was_defaulted)."""
    if "source_x" in spec or "source_y" in spec:
        return (_number(spec, "source_x"), _number(spec, "source_y")), False
    if spec.get("type", "circle") in ("polygon", "brush"):
        raise MaskError("bad_shape", f"a {spec['type']} heal/clone spot needs source_x and source_y "
                        "(where its first point samples from)")
    reach = spec.get("radius", spec.get("radius_x", 0.02))
    reach = float(reach) if isinstance(reach, (int, float)) and not isinstance(reach, bool) else 0.02
    step = min(max(reach * 2.5, 0.01), 0.4)
    x, y = _number(spec, "x"), _number(spec, "y")
    sx = x + step if x + step <= 0.98 else x - step
    return (min(max(sx, 0.0), 1.0), y), True


def add_retouch(sidecar: Sidecar, spots: list[Any], geometry: Geometry,
                replace_existing: bool = False) -> dict[str, Any]:
    """Add clone/heal/blur/fill spots to the retouch module by appending a history entry."""
    if not isinstance(spots, list) or not 1 <= len(spots) <= 100:
        raise MaskError("bad_shape", "spots must be a list of 1 to 100 spot objects")
    item = sidecar.latest("retouch")
    rows, tail = _retouch_unpack(item)
    blend = _require_blend(item) if item is not None else bytearray(_default_blend())
    forms = sidecar.forms()

    group_id = struct.unpack_from("<i", blend, _OFF_MASK_ID)[0]
    group = _find(forms, group_id) if group_id else None
    if group is not None and replace_existing:
        forms, rows, group = _without_group(forms, group), [], None
    if group is None:
        rows = []  # rows without their group are unreachable in darktable too
        group = Form(id=sidecar.new_form_id(forms), type=TYPE_GROUP | TYPE_CLONE, name="grp retouch",
                     points=b"", count=0)
        forms.append(group)
    if len(rows) + len(spots) > _RETOUCH_FORMS:
        raise MaskError("too_many_spots", f"retouch holds at most {_RETOUCH_FORMS} spots "
                        f"({len(rows)} already used)")

    placed = []
    for spec in spots:
        if not isinstance(spec, dict):
            raise MaskError("bad_shape", "each spot must be an object such as "
                            '{"x": 0.4, "y": 0.3, "radius": 0.02, "mode": "heal"}')
        mode = spec.get("mode", "heal")
        if mode not in RETOUCH_ALGORITHMS:
            raise MaskError("bad_shape", f"spot 'mode' must be one of {sorted(RETOUCH_ALGORITHMS)}")
        if spec.get("type", "circle") == "gradient":
            raise MaskError("bad_shape", "a retouch spot must be a circle, ellipse, polygon or brush")
        mask_type, points, count = build_shape(spec, geometry, _SPOT_KEYS)
        report: dict[str, Any] = {"mode": mode}
        source = b"\0" * 8
        if mode in ("clone", "heal"):
            (sx, sy), defaulted = _spot_source(spec, geometry)
            source = struct.pack("<2f", *geometry.to_mask(sx, sy))
            report.update(source_x=round(sx, 4), source_y=round(sy, 4), source_defaulted=defaulted)
            mask_type |= TYPE_CLONE
        else:
            mask_type |= TYPE_NON_CLONE
        blur_radius = _number(spec, "blur_radius", 10.0, 0.1, 200.0)
        color = spec.get("fill_color", [0.0, 0.0, 0.0])
        if not isinstance(color, (list, tuple)) or len(color) != 3:
            raise MaskError("bad_shape", "'fill_color' must be [r, g, b] with values from 0 to 1")
        red, green, blue = (_number({"c": c}, "c") for c in color)
        brightness = _number(spec, "fill_brightness", 0.0, -1.0, 1.0)
        fill_mode = 1 if "fill_color" in spec else 0  # 0 erases (fills with black + brightness)

        shape = Form(id=sidecar.new_form_id(forms), type=mask_type,
                     name=f"{_SHAPE_NAMES[mask_type & ~(TYPE_CLONE | TYPE_NON_CLONE)]} #{len(forms) + 1}",
                     points=points, count=count, source=source)
        forms.append(shape)
        opacity = _number(spec, "opacity", 1.0, 0.0, 1.0)
        group.points += _group_entry(shape.id, group.id, STATE_USE | STATE_SHOW, opacity)
        group.count += 1
        # scale 0 = the full image (no wavelet split); distort_mode 2 = current behaviour.
        rows.append((shape.id, 0, RETOUCH_ALGORITHMS[mode], 0, blur_radius, fill_mode,
                     red, green, blue, brightness, 2))
        placed.append(report)

    struct.pack_into("<i", blend, _OFF_MASK_ID, group.id)
    tail = (RETOUCH_ALGORITHMS[spots[-1].get("mode", "heal")], *tail[1:])
    attributes = _entry_attributes(item) if item is not None else {
        "operation": "retouch", "modversion": str(RETOUCH_VERSION), "multi_name": "",
        "multi_name_hand_edited": "0", "multi_priority": "0", "blendop_version": str(BLENDOP_VERSION)}
    attributes.update(enabled="1", params=encode_blob(_retouch_pack(rows, tail)),
                      blendop_params=encode_blob(bytes(blend)))
    num = sidecar.append_history(attributes, forms)
    return {"module": "retouch", "history_item": num, "spots_added": len(placed),
            "spots_total": len(rows), "spots": placed, "warnings": list(geometry.warnings)}


# ---- blend settings and parametric masks ----------------------------------------------------
# Same sidecar route as drawn masks: patch the module's 420-byte blend blob (dt_develop_blend_params_t,
# version 14) and append one history entry. Layouts and ranges follow darktable 5.6.0 (blend.h,
# blend.c, blend_gui.c, blends/*.c) and were checked against real renders.

_OFF_CST, _OFF_BLEND_MODE, _OFF_BLEND_PARAMETER, _OFF_OPACITY = 4, 8, 12, 16
_OFF_BLENDIF, _OFF_FEATHER, _OFF_BLUR, _OFF_CONTRAST, _OFF_BRIGHTNESS = 28, 32, 40, 44, 48
_OFF_BLENDIF_PARAMS, _OFF_BOOST = 68, 324

CS_RAW, CS_LAB, CS_RGB_DISPLAY, CS_RGB_SCENE = 1, 2, 3, 4
COLORSPACE_NAMES = {CS_RAW: "raw", CS_LAB: "Lab", CS_RGB_DISPLAY: "RGB (display)", CS_RGB_SCENE: "RGB (scene)"}

BLEND_NORMAL = 0x18
BLEND_REVERSE = 0x80000000
# dt_develop_blend_mode_t values behind darktable's own names ("normal" is NORMAL2, "difference" DIFFERENCE2)
BLEND_MODES = {"normal": 0x18, "multiply": 0x04, "screen": 0x09, "overlay": 0x0A, "softlight": 0x0B,
               "hardlight": 0x0C, "lighten": 0x02, "darken": 0x03, "difference": 0x17, "average": 0x05,
               "addition": 0x06, "subtract": 0x07}
_BLEND_NAMES = {value: name for name, value in BLEND_MODES.items()}
# Scene-referred RGB offers only these (blend_gui.c); blendif_rgb_jzczhz.c turns any other mode into
# "normal" without a word, so the rest are refused there.
_SCENE_BLEND_MODES = ("normal", "multiply", "difference", "average", "addition", "subtract")

# slider ranges of darktable's blending panel
FEATHER_RANGE, BLUR_RANGE, TONE_RANGE = (0.0, 250.0), (0.0, 100.0), (-100.0, 100.0)  # px, px, percent

_DEFAULT_SOFT = {"luminance": 10.0, "chroma": 10.0, "hue": 15.0}
_CZ_FULL = 0.03          # Cz (JzCzhz chroma) that "chroma 100" stands for; saturated sRGB primaries reach 0.013-0.025
_JZ_BOOST_DEFAULT = -6.64385619  # log2(0.01): darktable's default boost factor for Jz and Cz (scene RGB)


def blend_modes_for(cst: int) -> list[str]:
    return list(_SCENE_BLEND_MODES) if cst == CS_RGB_SCENE else list(BLEND_MODES)


def _u32(blend: bytes | bytearray, offset: int) -> int:
    return struct.unpack_from("<I", blend, offset)[0]


def _f32(blend: bytes | bytearray, offset: int) -> float:
    return struct.unpack_from("<f", blend, offset)[0]


def _require_blending(item: HistoryItem) -> tuple[bytearray, int]:
    blend = _require_blend(item)
    cst = struct.unpack_from("<i", blend, _OFF_CST)[0]
    if cst not in COLORSPACE_NAMES:
        raise MaskError("no_blending", f"'{item.operation}' has no blending settings in this edit (it may not "
                        "support blending at all)",
                        hint="Blending applies to image-processing modules such as exposure, color balance rgb "
                             "or sigmoid, not to the fixed input/output stages.")
    return blend, cst


def _reset_parametric(blend: bytearray) -> None:
    """Forget every parametric channel (what darktable's 'reset blend parameters' leaves behind)."""
    cst = struct.unpack_from("<i", blend, _OFF_CST)[0]
    struct.pack_into("<I", blend, _OFF_BLENDIF, 0)
    struct.pack_into("<64f", blend, _OFF_BLENDIF_PARAMS, *([0.0, 0.0, 1.0, 1.0] * 16))
    boost = [0.0] * 16
    if cst == CS_RGB_SCENE:
        boost[8] = boost[9] = boost[12] = boost[13] = _JZ_BOOST_DEFAULT
    struct.pack_into("<16f", blend, _OFF_BOOST, *boost)


def _collapse_uniform(blend: bytearray) -> None:
    """With nothing left but "uniformly" at 100% normal, switch blending off like a fresh module."""
    if (_u32(blend, _OFF_MASK_MODE) == MASK_ENABLED and abs(_f32(blend, _OFF_OPACITY) - 100.0) < 1e-6
            and _u32(blend, _OFF_BLEND_MODE) == BLEND_NORMAL):
        struct.pack_into("<I", blend, _OFF_MASK_MODE, 0)


def _check_number(value: Any, name: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise MaskError("bad_value", f"'{name}' must be a number from {low:g} to {high:g}")
    if not low <= value <= high:
        raise MaskError("bad_value", f"'{name}' must be from {low:g} to {high:g} (got {value:g})")
    return float(value)


def _mask_mode_name(mode: int) -> str:
    parts = [name for bit, name in ((MASK_DRAWN, "drawn"), (MASK_PARAMETRIC, "parametric"),
                                    (MASK_RASTER, "raster")) if mode & bit]
    return "+".join(parts) if parts else ("uniform" if mode & MASK_ENABLED else "off")


def set_blend(sidecar: Sidecar, operation: str, opacity: Any = None, blend_mode: Any = None,
              mask_feather: Any = None, mask_blur: Any = None, mask_contrast: Any = None,
              mask_brightness: Any = None, instance: int = 0) -> dict[str, Any]:
    """Change a module's opacity, blend mode and/or mask refinement; only what is given changes."""
    given = {"opacity": opacity, "blend_mode": blend_mode, "mask_feather": mask_feather,
             "mask_blur": mask_blur, "mask_contrast": mask_contrast, "mask_brightness": mask_brightness}
    if all(value is None for value in given.values()):
        raise MaskError("nothing_to_change", "give at least one of opacity, blend_mode, mask_feather, "
                        "mask_blur, mask_contrast, mask_brightness")
    item = sidecar.latest(operation, instance)
    if item is None:
        raise MaskError("module_not_in_history", f"'{operation}' has no entry in this photo's edit history",
                        hint="Change one of the module's settings (or enable it) first. "
                             f"Modules in the history: {sidecar.operations()}")
    blend, cst = _require_blending(item)
    mode = _u32(blend, _OFF_MASK_MODE)
    if cst == CS_RAW and any(value is not None for key, value in given.items() if key != "opacity"):
        raise MaskError("unsupported_colorspace", f"'{operation}' works on raw sensor data; only opacity can be "
                        "changed for it (blend modes and mask refinement are not supported there)")

    new_opacity = None if opacity is None else _check_number(opacity, "opacity", 0.0, 100.0)
    refine = {}
    for key, value, (low, high), offset, scale in (
            ("mask_feather", mask_feather, FEATHER_RANGE, _OFF_FEATHER, 1.0),
            ("mask_blur", mask_blur, BLUR_RANGE, _OFF_BLUR, 1.0),
            ("mask_contrast", mask_contrast, TONE_RANGE, _OFF_CONTRAST, 0.01),
            ("mask_brightness", mask_brightness, TONE_RANGE, _OFF_BRIGHTNESS, 0.01)):
        if value is not None:
            refine[offset] = _check_number(value, key, low, high) * scale
    new_mode = None
    if blend_mode is not None:
        name = blend_mode.strip().lower().replace(" ", "").replace("_", "").replace("-", "") \
            if isinstance(blend_mode, str) else ""
        if name not in BLEND_MODES:
            raise MaskError("unknown_blend_mode", f"unknown blend mode {blend_mode!r}; "
                            f"valid modes: {blend_modes_for(cst)}")
        if name not in blend_modes_for(cst):
            raise MaskError("blend_mode_unavailable",
                            f"'{name}' is not available for '{operation}', which blends in {COLORSPACE_NAMES[cst]}; "
                            f"available there: {blend_modes_for(cst)}")
        new_mode = BLEND_MODES[name] | (_u32(blend, _OFF_BLEND_MODE) & BLEND_REVERSE)
    if refine and not mode & (MASK_DRAWN | MASK_PARAMETRIC):
        raise MaskError("no_mask", f"'{operation}' has no mask to refine (feather, blur, contrast and "
                        "brightness only act on a mask)",
                        hint="Add one first with add_mask or add_parametric_mask.")

    if new_opacity is not None:
        struct.pack_into("<f", blend, _OFF_OPACITY, new_opacity)
    if new_mode is not None:
        struct.pack_into("<I", blend, _OFF_BLEND_MODE, new_mode)
    for offset, value in refine.items():
        struct.pack_into("<f", blend, offset, value)
    if new_opacity is not None or new_mode is not None:
        struct.pack_into("<I", blend, _OFF_MASK_MODE, mode | MASK_ENABLED)  # "uniformly" unless a mask is set
        _collapse_uniform(blend)
    attributes = _entry_attributes(item)
    attributes["blendop_params"] = encode_blob(bytes(blend))
    num = sidecar.append_history(attributes, sidecar.forms())
    result = {"module": operation, "history_item": num, **describe_blend(blend)["blend"]}
    if not item.enabled:
        result["warnings"] = [f"'{operation}' is switched off, so its blending has no visible effect yet"]
    return result


# -- parametric masks --

def _srgb_decode(value: float) -> float:
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def _srgb_encode(value: float) -> float:
    value = max(value, 0.0)
    return value * 12.92 if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055


def _lab_lightness(y: float) -> float:
    """CIE L* (0..100) of a relative luminance."""
    return 903.2963 * y if y <= 216 / 24389 else 116.0 * y ** (1 / 3) - 16.0


def _lab_luminance(lightness: float) -> float:
    return lightness / 903.2963 if lightness <= 8.0 else ((lightness + 16.0) / 116.0) ** 3


def _luminance_param(cst: int):
    """Friendly 0..100 "brightness" (the value an sRGB image shows for that grey) -> channel parameter."""
    def to_param(value: float) -> float:
        if value <= 0.0:
            return 0.0
        if value >= 100.0:
            return 1.0  # exactly 1 keeps the top of the range open, so over-bright pixels stay selected
        luminance = _srgb_decode(value / 100.0)
        return _lab_lightness(luminance) / 100.0 if cst == CS_LAB else luminance
    return to_param


def _luminance_value(cst: int, param: float) -> float:
    if param <= 0.0:
        return 0.0
    if param >= 1.0:
        return 100.0
    luminance = _lab_luminance(param * 100.0) if cst == CS_LAB else param
    return 100.0 * _srgb_encode(luminance)


def _jzazbz_hue(rgb: tuple[float, float, float]) -> float:
    """Hue (fraction of a turn) of an sRGB colour in JzAzBz, as darktable's dt_XYZ_2_JzAzBz computes it."""
    r, g, b = (_srgb_decode(c) for c in rgb)
    x = 0.4124564 * r + 0.3575761 * g + 0.1804375 * b
    y = 0.2126729 * r + 0.7151522 * g + 0.0721750 * b
    z = 0.0193339 * r + 0.1191920 * g + 0.9503041 * b
    xp, yp = 1.15 * x - 0.15 * z, 0.66 * y - (0.66 - 1.0) * x
    lms = [0.41478972 * xp + 0.57999900 * yp + 0.01464800 * z,
           -0.2015100 * xp + 1.1206490 * yp + 0.0531008 * z,
           -0.0166008 * xp + 0.2648000 * yp + 0.6684799 * z]
    c1, c2, c3, n, p = 0.8359375, 18.8515625, 18.6875, 0.159301758, 134.034375
    lms = [((c1 + c2 * (max(v / 10000.0, 0.0) ** n)) / (1.0 + c3 * (max(v / 10000.0, 0.0) ** n))) ** p for v in lms]
    az = 3.524000 * lms[0] - 4.066708 * lms[1] + 0.542708 * lms[2]
    bz = 0.199076 * lms[0] + 1.096799 * lms[1] - 1.295875 * lms[2]
    return (math.atan2(bz, az) / (2.0 * math.pi)) % 1.0


_WHEEL_SATURATION, _WHEEL_VALUE = 0.65, 0.85  # a typical photographic colour; saturated primaries land a few degrees off


def _wheel_rgb(degrees: float) -> tuple[float, float, float]:
    """sRGB colour at a position of the standard colour wheel (0 red, 120 green, 240 blue)."""
    sector, fraction = divmod((degrees % 360.0) / 60.0, 1.0)
    rise, fall = fraction, 1.0 - fraction
    pure = [(1.0, rise, 0.0), (fall, 1.0, 0.0), (0.0, 1.0, rise), (0.0, fall, 1.0), (rise, 0.0, 1.0),
            (1.0, 0.0, fall)][int(sector) % 6]
    return tuple(_WHEEL_VALUE * (1.0 - _WHEEL_SATURATION + _WHEEL_SATURATION * c) for c in pure)  # type: ignore[return-value]


_HUE_TABLE: list[float] = []


def _hue_table() -> list[float]:
    """JzAzBz hue (unwrapped, increasing) for each whole degree of the colour wheel, plus a closing entry."""
    if not _HUE_TABLE:
        values = [_jzazbz_hue(_wheel_rgb(float(degree))) for degree in range(360)]
        unwrapped = [values[0]]
        for value in values[1:]:
            unwrapped.append(unwrapped[-1] + ((value - unwrapped[-1]) % 1.0))
        unwrapped.append(unwrapped[0] + 1.0)
        _HUE_TABLE.extend(unwrapped)
    return _HUE_TABLE


def _scene_hue_param(degrees: float) -> float:
    table = _hue_table()
    degrees %= 360.0
    index = min(int(degrees), 359)
    value = table[index] + (table[index + 1] - table[index]) * (degrees - index)
    return value % 1.0


def _scene_hue_degrees(param: float) -> float:
    table = _hue_table()
    value = param if param >= table[0] else param + 1.0
    lo, hi = 0, 360
    while hi - lo > 1:
        mid = (lo + hi) // 2
        lo, hi = (mid, hi) if table[mid] <= value else (lo, mid)
    span = table[lo + 1] - table[lo]
    return (lo + ((value - table[lo]) / span if span else 0.0)) % 360.0


@dataclass(frozen=True)
class _Channel:
    name: str
    index: int            # position in blendif_parameters (input side)
    circular: bool
    to_param: Any
    from_param: Any
    boost: float = 0.0    # exponent stored in blendif_boost_factors
    unit: str = ""


def _channel(name: str, cst: int) -> _Channel:
    if cst == CS_RAW:
        raise MaskError("unsupported_colorspace", "parametric masks are not supported for modules that work on "
                        "raw sensor data")
    if name == "luminance":
        return _Channel(name, 0, False, _luminance_param(cst), lambda p, c=cst: _luminance_value(c, p), unit="0-100")
    if cst == CS_RGB_SCENE and name == "hue":
        return _Channel(name, 10, True, _scene_hue_param, _scene_hue_degrees, unit="degrees 0-360")
    if cst == CS_RGB_SCENE and name == "chroma":
        return _Channel(name, 9, False, lambda v: v / 100.0, lambda p: 100.0 * min(p, 1.0),
                        boost=math.log2(_CZ_FULL), unit="0-100")
    raise MaskError("unsupported_channel", f"'{name}' masks are not supported for modules that blend in "
                    f"{COLORSPACE_NAMES[cst]}; supported there: {parametric_channels_for(cst)}")


def parametric_channels_for(cst: int) -> list[str]:
    return ["luminance", "hue", "chroma"] if cst == CS_RGB_SCENE else (
        ["luminance"] if cst in (CS_LAB, CS_RGB_DISPLAY) else [])


def _linear_points(low: float, high: float, soft: float) -> list[float]:
    return [max(0.0, low - soft), low, high, min(100.0, high + soft)]


def _circular_points(low: float, high: float, soft: float, to_param) -> tuple[list[float], bool, bool]:
    """Trapezoid for a hue range that may wrap around the colour wheel.

    A channel's parameters live on 0..1 and cannot wrap, so a range that crosses the seam is stored as
    the inverse of the complementary trapezoid. Returns (4 parameters, inverted, soft edge cut at seam).
    """
    width = (high - low) % 360.0
    degrees = [low - soft, low, low + width, low + width + soft]
    fractions = [to_param(d % 360.0) for d in degrees]
    q = [fractions[0]]
    for before, after in zip(fractions, fractions[1:]):
        step = after - before
        q.append(q[-1] + (step + 1.0 if step < -0.5 else max(step, 0.0)))
    if q[3] <= 1.0:
        return q, False, False
    if q[1] > 1.0:            # the seam falls inside the rising ramp: start the ramp at the seam instead
        return [0.0, q[1] - 1.0, q[2] - 1.0, q[3] - 1.0], False, True
    if q[2] >= 1.0:           # the seam falls inside the plateau: store the complement, inverted
        return [q[2] - 1.0, q[3] - 1.0, q[0], q[1]], True, False
    return [q[0], q[1], q[2], 1.0], False, True   # the seam falls inside the falling ramp: end it there


def _trapezoid_weight(params: list[float], value: float) -> float:
    """The weight darktable's _blendif_compute_factor gives `value` for a channel's 4 parameters."""
    p0, p1, p2, p3 = params
    if value <= p0:
        return 0.0
    if value < p1:
        return (value - p0) / max(0.001, p1 - p0)
    if value <= p2:
        return 1.0
    if value < p3:
        return 1.0 - (value - p2) / max(0.001, p3 - p2)
    return 0.0


def add_parametric_mask(sidecar: Sidecar, operation: str, channel: Any, low: Any, high: Any, soft: Any = None,
                        invert: bool = False, replace_existing: bool = False, instance: int = 0) -> dict[str, Any]:
    """Limit `operation` to a range of tones or colours of its own input (a parametric mask)."""
    names = ("luminance", "hue", "chroma")
    channel_name = channel.strip().lower() if isinstance(channel, str) else ""
    if channel_name not in names:
        raise MaskError("unknown_channel", f"channel must be one of {list(names)}")
    item = sidecar.latest(operation, instance)
    if item is None:
        raise MaskError("module_not_in_history", f"'{operation}' has no entry in this photo's edit history",
                        hint="Change one of the module's settings (or enable it) first, then add the mask. "
                             f"Modules in the history: {sidecar.operations()}")
    blend, cst = _require_blending(item)
    spec = _channel(channel_name, cst)
    top = 360.0 if spec.circular else 100.0
    low_v = _check_number(low, "low", 0.0, top)
    high_v = _check_number(high, "high", 0.0, top)
    soft_v = _check_number(_DEFAULT_SOFT[channel_name] if soft is None else soft, "soft", 0.0, top / 2)
    warnings: list[str] = []
    if spec.circular:
        width = (high_v - low_v) % 360.0
        if width == 0.0:
            raise MaskError("bad_range", "low and high must differ (use 0-360 only for 'everything', which "
                            "needs no mask); a range with low > high wraps around, e.g. 330 to 30 for reds")
        if width + 2 * soft_v >= 360.0:
            raise MaskError("bad_range", f"a {width:g} degree range with soft={soft_v:g} fades all the way "
                            "round the colour wheel; use a smaller soft")
    else:
        if low_v >= high_v:
            raise MaskError("bad_range", "low must be smaller than high")
        if low_v <= 0.0 and high_v >= 100.0:
            raise MaskError("bad_range", "0 to 100 covers everything, so it would not restrict anything")

    forms = sidecar.forms()
    mode = _u32(blend, _OFF_MASK_MODE)
    combine = _u32(blend, _OFF_MASK_COMBINE)
    if replace_existing:
        group = _find(forms, struct.unpack_from("<i", blend, _OFF_MASK_ID)[0])
        if group is not None:
            forms = _without_group(forms, group)
        struct.pack_into("<i", blend, _OFF_MASK_ID, 0)
        _reset_parametric(blend)
        mode = 0
        combine &= ~(COMBINE_INVERT_ALL | COMBINE_INCLUSIVE | COMBINE_INVERT_DRAWN)
    elif combine & (COMBINE_INVERT_ALL | COMBINE_INCLUSIVE):
        raise MaskError("unsupported_combine", f"'{operation}' combines its mask channels in a mode (inverted or "
                        "inclusive) that this tool does not edit", hint="Pass replace=true to start the module's "
                        "mask over.")
    if mode & MASK_RASTER:
        raise MaskError("unsupported_combine", f"'{operation}' uses a raster mask; remove it in darktable first")

    blendif = _u32(blend, _OFF_BLENDIF)
    cancelling = (blendif >> 16) & ~blendif & (0x3377 if cst == CS_LAB else 0x77FF) & ~(1 << spec.index)
    if cancelling:
        raise MaskError("unsupported_combine", f"'{operation}' has a parametric channel set to select nothing",
                        hint="Pass replace=true to start the module's mask over.")

    if spec.circular:
        points, complement, cut = _circular_points(low_v, high_v, soft_v, spec.to_param)
        if cut:
            warnings.append("the soft edge was shortened where the range meets the end of the module's hue scale")
        params = points
    else:
        params, complement = [spec.to_param(p) for p in _linear_points(low_v, high_v, soft_v)], False
    bit = 1 << spec.index
    polarity = 1 << (spec.index + 16)
    blendif |= bit
    inverted = complement != bool(invert)
    blendif = (blendif | polarity) if inverted else (blendif & ~polarity)
    if spec.circular:
        grey = _jzazbz_hue((0.5, 0.5, 0.5))
        weight = _trapezoid_weight(params, grey)
        if (1.0 - weight if inverted else weight) > 0.01:
            warnings.append(f"neutral greys have no real hue (they read as about {_scene_hue_degrees(grey):.0f} "
                            "degrees) and are selected by this range too; add a chroma mask "
                            "(channel='chroma', low=10, high=100) to leave them out")
    struct.pack_into("<I", blend, _OFF_BLENDIF, blendif)
    struct.pack_into("<4f", blend, _OFF_BLENDIF_PARAMS + 16 * spec.index, *params)
    struct.pack_into("<f", blend, _OFF_BOOST + 4 * spec.index, spec.boost)
    struct.pack_into("<I", blend, _OFF_MASK_MODE, mode | MASK_ENABLED | MASK_PARAMETRIC)
    struct.pack_into("<I", blend, _OFF_MASK_COMBINE, combine)

    attributes = _entry_attributes(item)
    attributes["blendop_params"] = encode_blob(bytes(blend))
    num = sidecar.append_history(attributes, forms)
    if not item.enabled:
        warnings.append(f"'{operation}' is switched off, so the mask has no visible effect yet")
    description = describe_blend(blend)
    return {"module": operation, "history_item": num, "channel": channel_name, "low": low_v, "high": high_v,
            "soft": soft_v, "invert": bool(invert), "mask": _mask_mode_name(_u32(blend, _OFF_MASK_MODE)),
            "blend_colorspace": COLORSPACE_NAMES[cst], "parametric": description["parametric"],
            "warnings": warnings}


def describe_blend(blend: bytes | bytearray) -> dict[str, Any]:
    """Opacity, blend mode and active parametric channels of a blend blob, in friendly units."""
    mode = _u32(blend, _OFF_MASK_MODE)
    cst = struct.unpack_from("<i", blend, _OFF_CST)[0]
    value = _u32(blend, _OFF_BLEND_MODE)
    name = _BLEND_NAMES.get(value & ~BLEND_REVERSE & 0xFF, f"other(0x{value & 0xFF:02x})")
    info: dict[str, Any] = {"opacity": round(_f32(blend, _OFF_OPACITY), 2), "blend_mode": name,
                            "mask_mode": _mask_mode_name(mode),
                            "blend_colorspace": COLORSPACE_NAMES.get(cst, "none")}
    if value & BLEND_REVERSE:
        info["blend_reversed"] = True
    for key, offset, scale in (("mask_feather", _OFF_FEATHER, 1.0), ("mask_blur", _OFF_BLUR, 1.0),
                               ("mask_contrast", _OFF_CONTRAST, 100.0), ("mask_brightness", _OFF_BRIGHTNESS, 100.0)):
        if mode & (MASK_DRAWN | MASK_PARAMETRIC) and abs(_f32(blend, offset)) > 1e-6:
            info[key] = round(_f32(blend, offset) * scale, 2)
    parametric: list[dict[str, Any]] = []
    if mode & MASK_PARAMETRIC and cst in COLORSPACE_NAMES:
        blendif = _u32(blend, _OFF_BLENDIF)
        for index in range(16):
            if not blendif & (1 << index):
                continue
            params = struct.unpack_from("<4f", blend, _OFF_BLENDIF_PARAMS + 16 * index)
            inverted = bool(blendif & (1 << (index + 16)))
            entry: dict[str, Any] = {}
            spec = _friendly_channel(index, cst, _f32(blend, _OFF_BOOST + 4 * index))
            if spec is None:
                entry.update(channel=f"channel {index} (not editable here)", invert=inverted,
                             raw_range=[round(p, 4) for p in params])
            elif spec.circular:
                # a hue range is reported as the colours it selects (low > high wraps through red/0)
                a, b, c, d = (spec.from_param(p) for p in params)
                soft = (((b - a) % 360.0) + ((d - c) % 360.0)) / 2.0
                low, high = (d, a) if inverted else (b, c)
                entry.update(channel=spec.name, low=round(low, 1), high=round(high, 1), soft=round(soft, 1))
            else:
                low, high = spec.from_param(params[1]), spec.from_param(params[2])
                fade_in, fade_out = spec.from_param(params[0]), spec.from_param(params[3])
                # an open end (range reaching 0 or 100) has no ramp to measure
                ramps = ([low - fade_in] if params[1] > 0.0 else []) + ([fade_out - high] if params[2] < 1.0 else [])
                soft = sum(ramps) / len(ramps) if ramps else 0.0
                entry.update(channel=spec.name, low=round(low, 1), high=round(high, 1), soft=round(soft, 1),
                             invert=inverted)
            parametric.append(entry)
    return {"active": mode != 0, "blend": info, "parametric": parametric}


def _friendly_channel(index: int, cst: int, boost: float) -> _Channel | None:
    for name in parametric_channels_for(cst):
        spec = _channel(name, cst)
        if spec.index == index and abs(boost - spec.boost) < 1e-3:
            return spec
    return None


# ---- extra instances of a module ------------------------------------------------------------
# darktable's "duplicate instance". In the sidecar an instance is a history entry whose
# `multi_priority` is its number (0 is the module itself), plus an entry for it in
# `darktable:iop_order_list` ("module,instance,module,instance,..."): darktable ignores a history entry
# whose (module, instance) is not in that list (develop.c: "illegal iop_order"), and only writes the
# list itself once a module has several instances (exif.cc). Without the list the built-in order named
# by `iop_order_version` applies, which has instance 0 of every module only; so the list is written out
# in full, with the new instance right after the last existing one. Checked against what darktable 5.6.0
# itself writes after "duplicate instance" and against renders of two masked exposure instances.

# The built-in pipeline orders of darktable 5.6.0 (iop_order.c: v50_order, v50_jpg_order), keyed by
# `iop_order_version` (4 = v5.0 RAW, 5 = v5.0 JPEG); the JPEG one matches what a live session wrote out.
_ORDER_V50_RAW = (
    "rawprepare invert temperature rasterfile highlights cacorrect hotpixels rawdenoise demosaic "
    "denoiseprofile bilateral rotatepixels scalepixels lens cacorrectrgb hazeremoval ashift flip "
    "enlargecanvas overlay clipping liquify spots retouch exposure mask_manager tonemap toneequal "
    "crop graduatednd profile_gamma equalizer colorin channelmixerrgb diffuse censorize "
    "negadoctor blurs primaries nlmeans colorchecker defringe atrous lowpass highpass sharpen "
    "colortransfer colormapping channelmixer basicadj colorharmonizer colorbalance colorequal "
    "colorbalancergb rgbcurve rgblevels basecurve filmic sigmoid agx filmicrgb lut3d colisa "
    "tonecurve levels shadhi zonesystem globaltonemap relight bilat colorcorrection colorcontrast "
    "velvia vibrance colorzones bloom colorize lowlight monochrome grain soften splittoning "
    "vignette colorreconstruct finalscale colorout clahe overexposed rawoverexposed dither "
    "borders watermark gamma"
)
_ORDER_V50_JPEG = (
    "rawprepare invert temperature rasterfile highlights cacorrect hotpixels rawdenoise demosaic "
    "colorin denoiseprofile bilateral rotatepixels scalepixels lens cacorrectrgb hazeremoval "
    "ashift flip enlargecanvas overlay clipping liquify spots retouch exposure mask_manager "
    "tonemap toneequal crop graduatednd profile_gamma equalizer channelmixerrgb diffuse censorize "
    "negadoctor blurs primaries nlmeans colorchecker defringe atrous lowpass highpass sharpen "
    "colortransfer colormapping channelmixer basicadj colorharmonizer colorbalance colorequal "
    "colorbalancergb rgbcurve rgblevels basecurve filmic sigmoid agx filmicrgb lut3d colisa "
    "tonecurve levels shadhi zonesystem globaltonemap relight bilat colorcorrection colorcontrast "
    "velvia vibrance colorzones bloom colorize lowlight monochrome grain soften splittoning "
    "vignette colorreconstruct finalscale colorout clahe overexposed rawoverexposed dither "
    "borders watermark gamma"
)
BUILTIN_ORDERS = {4: _ORDER_V50_RAW.split(), 5: _ORDER_V50_JPEG.split()}

# Modules that cannot or should not get a second instance: darktable runs them once
# (IOP_FLAGS_ONE_INSTANCE), they have no blending (so no mask could limit them), their settings point
# at shapes of their own (retouch, spots), or this was not checked against the 5.6.0 source.
NO_INSTANCES = frozenset(
    "rawprepare invert temperature highlights cacorrect hotpixels demosaic rotatepixels scalepixels ashift "
    "flip clipping mask_manager crop profile_gamma colorin negadoctor colortransfer colormapping finalscale "
    "colorout overexposed rawoverexposed gamma rasterfile enlargecanvas equalizer clahe borders "
    "retouch spots bilateral lens tonemap colorreconstruct".split())
MAX_INSTANCE = 9
INSTANCE_NAME_MAX = 40


# Modules left switched on when rendering "the picture as a module sees it" (`input_view`): the ones
# that change the frame (so preview fractions still land on the same subject), the conversions darktable
# cannot render without, and the raw stage.
_INPUT_VIEW_KEEP = frozenset(
    "rawprepare invert temperature rasterfile highlights cacorrect hotpixels rawdenoise demosaic rotatepixels "
    "scalepixels lens ashift flip enlargecanvas clipping liquify crop borders colorin finalscale colorout gamma "
    "mask_manager".split())


def input_view(sidecar: Sidecar, operation: str, instance: int = 0) -> dict[str, Any]:
    """Change `sidecar` so that it renders the INPUT of a module: the module itself and everything that
    runs after it is switched off, apart from framing and the fixed colour conversions. That picture
    is what the module's parametric mask looks at. Returns the modules that were switched off."""
    order = sidecar.iop_order_list()
    names = [name for name, _number in order]
    if (operation, instance) not in order:
        if operation not in names:
            raise MaskError("unknown_module", f"'{operation}' is not a module of this photo's pipeline")
        raise MaskError("unknown_instance", f"{operation} has no instance {instance} on this photo",
                        hint="instance 0 is the module itself; add_module_instance returns the number of each extra one.")
    at = order.index((operation, instance))
    if "demosaic" in names and at <= names.index("demosaic"):
        raise MaskError("raw_module", f"{operation} works on raw sensor data, which has no tones or colours "
                                      "to measure yet")
    keep = _INPUT_VIEW_KEEP
    if "colorin" in names and at < names.index("colorin"):
        # On a raw, exposure and its neighbours run before the input profile. Their masks read the
        # camera's white-balanced colours, where a grey is a grey; rendered without colour
        # calibration the same data shows the uncorrected cast of the reference white balance
        # (measured live: hues 60-100 degrees away from what the mask selects). Keeping the
        # calibration on gives the colours the mask works with.
        keep = keep | {"channelmixerrgb"}
    later = set(order[at:])
    active: dict[tuple[str, int], bool] = {}
    for item in sidecar.active_history():
        key = (item.operation, item.multi_priority)
        if key in later and item.operation not in keep:
            active[key] = item.enabled
            item.element.set(_DT + "enabled", "0")
    return {"switched_off": sorted({name for (name, _number), on in active.items() if on})}


def without_module(sidecar: Sidecar, operation: str, instance: int = 0) -> None:
    """Switch one module instance off in `sidecar` (for a render that shows the edit without it)."""
    item = sidecar.latest(operation, instance)
    if item is None:
        raise MaskError("not_in_edit", f"{operation}{f' instance {instance}' if instance else ''} is not part of "
                                       "this photo's edit, so it changes nothing",
                        hint="get_edit lists the modules in use.")
    if not item.enabled:
        raise MaskError("module_off", f"{operation} is switched off, so it changes nothing")
    for entry in sidecar.active_history():
        if entry.operation == operation and entry.multi_priority == instance:
            entry.element.set(_DT + "enabled", "0")


def _exposure_settings(params: bytes, modversion: int, settings: dict[str, Any]) -> bytes:
    """Apply `exposure` (EV) and `black` (black level correction) to exposure's parameter blob.

    dt_iop_exposure_params_t, version 7: mode, black, exposure, deflicker_percentile,
    deflicker_target_level, compensate_exposure_bias, compensate_hilite_pres (7 x 4 bytes).
    """
    if modversion != 7 or len(params) != 28:
        raise MaskError("unsupported_version", f"exposure settings are stored in version {modversion} "
                        f"({len(params)} bytes); only version 7 (darktable 5.x) can be edited here")
    mode, black, exposure, percentile, target, bias, hilite = struct.unpack("<i4f2i", params)
    if mode != 0:
        raise MaskError("unsupported_setting", "exposure is in automatic (deflicker) mode, where the exposure "
                        "value is computed from the picture; switch it to manual in darktable first")
    if "exposure" in settings:
        exposure = _check_number(settings["exposure"], "exposure", -18.0, 18.0)
    if "black" in settings:
        black = _check_number(settings["black"], "black", -1.0, 1.0)
    return struct.pack("<i4f2i", mode, black, exposure, percentile, target, bias, hilite)


_INSTANCE_SETTINGS = {"exposure": (frozenset({"exposure", "black"}), _exposure_settings)}


def add_instance(sidecar: Sidecar, operation: str, name: Any = "", settings: Any = None) -> dict[str, Any]:
    """Add another instance of `operation`: a copy of instance 0's parameters with default blending."""
    if operation in NO_INSTANCES:
        raise MaskError("no_instances", f"'{operation}' cannot have a second instance (darktable runs it once, "
                        "it has no blending, or it was not verified)")
    if not isinstance(name, str) or len(name) > INSTANCE_NAME_MAX or any(ord(c) < 32 for c in name):
        raise MaskError("bad_name", f"name must be text of at most {INSTANCE_NAME_MAX} characters")
    base = sidecar.latest(operation, 0)
    if base is None:
        raise MaskError("module_not_in_history", f"'{operation}' has no entry in this photo's edit history",
                        hint="Change one of the module's settings (or enable it) first. "
                             f"Modules in the history: {sidecar.operations()}")
    params = base.params
    applied: dict[str, Any] = {}
    if settings is not None:
        if not isinstance(settings, dict) or not settings:
            raise MaskError("bad_settings", 'settings must be an object such as {"exposure": -0.7}')
        known = _INSTANCE_SETTINGS.get(operation)
        if known is None:
            raise MaskError("unsupported_setting", f"settings can be given for {sorted(_INSTANCE_SETTINGS)} only; "
                            f"'{operation}' starts as a copy of its first instance",
                            hint="Change its controls afterwards with set_control(..., instance=N).")
        unknown = set(settings) - known[0]
        if unknown:
            raise MaskError("unsupported_setting", f"unknown settings {sorted(unknown)} for '{operation}'; "
                            f"valid: {sorted(known[0])}")
        params = known[1](params, base.modversion, settings)
        applied = dict(settings)

    _blend, cst = _require_blending(base)
    blend = bytearray(_default_blend())            # blending off, opacity 100, no masks
    struct.pack_into("<i", blend, _OFF_CST, cst)
    _reset_parametric(blend)

    order = sidecar.iop_order_list()
    if not any(op == operation for op, _number in order):
        raise MaskError("bad_sidecar", f"'{operation}' is not part of the sidecar's module order")
    taken = {number for op, number in order if op == operation}
    taken |= {item.multi_priority for item in sidecar.active_history() if item.operation == operation}
    number = max(taken) + 1
    if number > MAX_INSTANCE:
        raise MaskError("too_many_instances", f"'{operation}' already uses instance numbers up to {max(taken)}; "
                        f"at most {MAX_INSTANCE} are allowed (removed instances keep their number)")
    last = max(i for i, (op, _n) in enumerate(order) if op == operation)
    order.insert(last + 1, (operation, number))

    label = name.strip()
    attributes = _entry_attributes(base)
    attributes.update(enabled="1", multi_priority=str(number), multi_name=label or str(number),
                      multi_name_hand_edited="1" if label else "0", params=encode_blob(params),
                      blendop_params=encode_blob(bytes(blend)))
    num = sidecar.append_history(attributes, sidecar.forms())
    sidecar.set_iop_order_list(order)
    return {"module": operation, "instance": number, "name": label or str(number), "history_item": num,
            "enabled": True, "settings": applied, "blending": "off (no mask, opacity 100, normal)"}


def action_position(sidecar: Sidecar, operation: str, instance: int) -> int:
    """The number darktable's action system (and so the Lua `dt.gui.action`) gives an instance: its place,
    counted from 1, among the module's instances in pipeline order. Instance 0 always exists; the others
    exist once they have a history entry."""
    if instance != 0 and sidecar.latest(operation, instance) is None:
        found = sorted({i.multi_priority for i in sidecar.active_history() if i.operation == operation} - {0})
        raise MaskError("no_such_instance", f"'{operation}' has no instance {instance}",
                        hint=f"Instances of '{operation}': {found or 'none'}; add one with add_module_instance")
    loaded = {item.multi_priority for item in sidecar.active_history() if item.operation == operation} | {0}
    order = [number for op, number in sidecar.iop_order_list() if op == operation and number in loaded]
    if instance not in order:
        raise MaskError("bad_sidecar", f"instance {instance} of '{operation}' is missing from the module order")
    return order.index(instance) + 1


def remove_instance(sidecar: Sidecar, operation: str, instance: int) -> dict[str, Any]:
    """Switch an extra instance off. History cannot be deleted through the sidecar, so the instance
    stays (disabled, numbered as before) and renders as if it were not there."""
    if instance == 0:
        raise MaskError("bad_instance", "instance 0 is the module itself; switch it off with set_module")
    item = sidecar.latest(operation, instance)
    if item is None:
        existing = sorted({i.multi_priority for i in sidecar.active_history() if i.operation == operation} - {0})
        raise MaskError("no_such_instance", f"'{operation}' has no instance {instance}",
                        hint=f"Instances of '{operation}': {existing or 'none'}")
    if not item.enabled:
        raise MaskError("already_off", f"instance {instance} of '{operation}' is already switched off")
    attributes = _entry_attributes(item)
    attributes["enabled"] = "0"
    num = sidecar.append_history(attributes, sidecar.forms())
    return {"module": operation, "instance": instance, "history_item": num, "enabled": False}

