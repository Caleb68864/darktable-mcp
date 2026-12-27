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
from dataclasses import dataclass, field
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

# dt_masks_state_t (how a shape combines inside its group)
STATE_USE, STATE_SHOW = 1, 2
COMBINE_STATES = {"union": 8, "intersection": 16, "difference": 32, "exclusion": 64}

# dt_develop_blend_params_t: field offsets used when patching an existing blob
_BLEND_SIZE = 420
_OFF_MASK_MODE, _OFF_MASK_COMBINE, _OFF_MASK_ID = 0, 20, 24
MASK_ENABLED, MASK_DRAWN = 1, 2
COMBINE_INVERT_DRAWN = 0x04  # DEVELOP_COMBINE_MASKS_POS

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

    @property
    def _inner(self) -> tuple[float, float]:
        left, top, right, bottom = self.border
        return float(self.width - left - right), float(self.height - top - bottom)

    @property
    def _short_side(self) -> float:
        return float(min(self.width, self.height))

    @property
    def display_size(self) -> tuple[float, float]:
        """Pixel size of the displayed photo (after orientation and crop)."""
        inner_w, inner_h = self._inner
        if self.orientation & _SWAP_XY:
            inner_w, inner_h = inner_h, inner_w
        left, top, right, bottom = self.crop
        return inner_w * (right - left), inner_h * (bottom - top)

    def to_mask(self, x: float, y: float) -> tuple[float, float]:
        left, top, right, bottom = self.crop
        x = left + x * (right - left)
        y = top + y * (bottom - top)
        if self.orientation & _SWAP_XY:
            x, y = y, x
        if self.orientation & _FLIP_X:
            x = 1.0 - x
        if self.orientation & _FLIP_Y:
            y = 1.0 - y
        inner_w, inner_h = self._inner
        return ((self.border[0] + x * inner_w) / self.width,
                (self.border[1] + y * inner_h) / self.height)

    def to_display(self, x: float, y: float) -> tuple[float, float]:
        inner_w, inner_h = self._inner
        x = (x * self.width - self.border[0]) / inner_w
        y = (y * self.height - self.border[1]) / inner_h
        if self.orientation & _FLIP_X:
            x = 1.0 - x
        if self.orientation & _FLIP_Y:
            y = 1.0 - y
        if self.orientation & _SWAP_XY:
            x, y = y, x
        left, top, right, bottom = self.crop
        return (x - left) / (right - left), (y - top) / (bottom - top)

    def length_to_mask(self, fraction_of_width: float) -> float:
        """A length given as a fraction of the displayed width, in mask units (short input side)."""
        return fraction_of_width * self.display_size[0] / self._short_side

    def length_to_display(self, mask_length: float) -> float:
        return mask_length * self._short_side / self.display_size[0]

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
        return math.degrees(math.atan2(dy, dx))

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


SHAPE_TYPES = ("circle", "ellipse", "polygon", "gradient")
_SHAPE_KEYS = {
    "circle": {"x", "y", "radius"},
    "ellipse": {"x", "y", "radius_x", "radius_y", "rotation"},
    "polygon": {"points"},
    "gradient": {"x", "y", "rotation", "softness"},
}
_COMMON_KEYS = {"type", "feather", "opacity", "combine"}


def build_shape(spec: Any, geometry: Geometry, extra_keys: frozenset[str] = frozenset()
                ) -> tuple[int, bytes, int]:
    """Validate one shape description and return (mask type, packed points, point count)."""
    if not isinstance(spec, dict):
        raise MaskError("bad_shape", "each shape must be an object such as "
                        '{"type": "circle", "x": 0.5, "y": 0.5, "radius": 0.1}')
    kind = spec.get("type", "circle")
    if kind not in SHAPE_TYPES:
        raise MaskError("bad_shape", f"shape type must be one of {list(SHAPE_TYPES)}")
    unknown = set(spec) - _SHAPE_KEYS[kind] - _COMMON_KEYS - extra_keys
    if unknown:
        raise MaskError("bad_shape", f"unknown keys for a {kind}: {sorted(unknown)}",
                        hint=f"A {kind} takes {sorted(_SHAPE_KEYS[kind] | _COMMON_KEYS)}.")
    feather = geometry.length_to_mask(_number(spec, "feather", 0.02, 0.0, 1.0))

    if kind == "polygon":
        points = spec.get("points")
        if not isinstance(points, list) or not 3 <= len(points) <= 200:
            raise MaskError("bad_shape", "a polygon needs 'points': a list of 3 to 200 [x, y] pairs")
        packed = b""
        for point in points:
            if not isinstance(point, (list, tuple)) or len(point) != 2:
                raise MaskError("bad_shape", "each polygon point must be an [x, y] pair")
            px, py = geometry.to_mask(_number({"x": point[0]}, "x"), _number({"y": point[1]}, "y"))
            # Control points on the corner give straight edges; state 2 keeps them as given.
            packed += struct.pack("<8fi", px, py, px, py, px, py, feather, feather, 2)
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
    a = math.radians(mask_degrees)
    dx, dy = math.cos(a), math.sin(a)
    if geometry.orientation & _FLIP_Y:
        dy = -dy
    if geometry.orientation & _FLIP_X:
        dx = -dx
    if geometry.orientation & _SWAP_XY:
        dx, dy = dy, dx
    return math.degrees(math.atan2(dy, dx))


def describe_form(form: Form, geometry: Geometry | None) -> dict[str, Any]:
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
    try:
        if form.type & TYPE_CIRCLE:
            cx, cy, radius, _border = struct.unpack_from("<4f", form.points)
            info["radius"] = round(geometry.length_to_display(radius), 4)
        elif form.type & TYPE_ELLIPSE:
            cx, cy, radius_x, radius_y, rotation = struct.unpack_from("<5f", form.points)
            info["radius_x"] = round(geometry.length_to_display(radius_x), 4)
            info["radius_y"] = round(geometry.length_to_display(radius_y), 4)
            turn = round(math.fmod(_angle_to_display(rotation, geometry), 180.0), 2)
            info["rotation"] = turn - 180.0 if turn > 90.0 else turn + 180.0 if turn <= -90.0 else turn
        elif form.type & TYPE_GRADIENT:
            cx, cy, rotation, softness = struct.unpack_from("<4f", form.points)
            info["rotation"] = round(_angle_to_display(90.0 - rotation, geometry), 2) % 360.0
            info["softness"] = round(softness, 4)
        elif form.type & TYPE_PATH:
            nodes = [struct.unpack_from("<2f", form.points, 36 * i) for i in range(form.count)]
            info["points"] = [[round(v, 4) for v in geometry.to_display(px, py)] for px, py in nodes]
            cx = cy = None
        else:
            return info
        if cx is not None:
            x, y = geometry.to_display(cx, cy)
            info["x"], info["y"] = round(x, 4), round(y, 4)
        if form.type & TYPE_CLONE:
            sx, sy = geometry.to_display(*struct.unpack("<2f", form.source[:8]))
            info["source_x"], info["source_y"] = round(sx, 4), round(sy, 4)
    except struct.error:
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

        for operation in _EARLY_GEOMETRY:
            entry = self.latest(operation)
            if entry is not None and entry.enabled:
                warnings.append(f"{_UNMODELLED_GEOMETRY[operation]} is active; mask positions are approximate "
                                "— check with get_preview")
        return Geometry(width, height, orientation, crop, border, tuple(warnings))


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


def add_mask(sidecar: Sidecar, operation: str, shapes: list[Any], geometry: Geometry,
             invert: bool = False, replace_existing: bool = False, instance: int = 0) -> dict[str, Any]:
    """Limit `operation` to the given drawn shapes by appending a history entry."""
    if operation == "retouch":
        raise MaskError("bad_module", "retouch keeps its own shapes; use the retouch tool instead")
    if not isinstance(shapes, list) or not 1 <= len(shapes) <= 50:
        raise MaskError("bad_shape", "shapes must be a list of 1 to 50 shape objects")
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


def clear_mask(sidecar: Sidecar, operation: str, instance: int = 0) -> dict[str, Any]:
    """Remove the drawn mask from `operation` (for retouch: remove every spot)."""
    item = sidecar.latest(operation, instance)
    if item is None:
        raise MaskError("module_not_in_history", f"'{operation}' has no entry in this photo's edit history")
    blend = _require_blend(item)
    forms = sidecar.forms()
    group_id = struct.unpack_from("<i", blend, _OFF_MASK_ID)[0]
    group = _find(forms, group_id) if group_id else None
    if group is None:
        raise MaskError("no_mask", f"'{operation}' has no drawn mask")
    removed = group.count
    forms = _without_group(forms, group)
    struct.pack_into("<i", blend, _OFF_MASK_ID, 0)
    attributes = _entry_attributes(item)
    if operation == "retouch":
        attributes["params"] = encode_blob(_retouch_pack([], _retouch_unpack(item)[1]))
    else:
        mode = struct.unpack_from("<I", blend, _OFF_MASK_MODE)[0] & ~MASK_DRAWN
        if mode == MASK_ENABLED:
            mode = 0  # nothing but "uniformly" left: back to blending off
        struct.pack_into("<I", blend, _OFF_MASK_MODE, mode)
    attributes["blendop_params"] = encode_blob(bytes(blend))
    num = sidecar.append_history(attributes, forms)
    return {"module": operation, "history_item": num, "shapes_removed": removed}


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
        if group is None or not group.is_group:
            continue
        shapes = [describe_form(by_id[member[0]], geometry) for member in group.members()
                  if member[0] in by_id]
        modules.append({"module": operation, "instance": instance, "enabled": item.enabled,
                        "inverted": bool(struct.unpack_from("<I", blend, _OFF_MASK_COMBINE)[0]
                                         & COMBINE_INVERT_DRAWN),
                        "shapes": shapes})
    return {"modules": modules, "form_count": len(forms),
            "warnings": list(geometry.warnings) if geometry else []}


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
    if spec.get("type", "circle") == "polygon":
        raise MaskError("bad_shape", "a polygon heal/clone spot needs source_x and source_y "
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
            raise MaskError("bad_shape", "a retouch spot must be a circle, ellipse or polygon")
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

