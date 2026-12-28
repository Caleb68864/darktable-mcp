"""The watermark module (`watermark`): a line of text (signature, copyright) or a logo file on the
picture, through the sidecar. (Its text, font, colour, file and alignment have no slider to drive.)

Layout of dt_iop_watermark_params_t, version 7 (darktable 5.6.0, src/iop/watermark.c): opacity,
scale, x and y offset, alignment (0-8, a 3x3 grid row by row from the top left), rotation, three
scale modes, the marker file's name, the text (512 bytes), the text colour and the font (64 bytes).
"""

from __future__ import annotations

import os
import struct
from typing import Any

from . import config, masks
from .borders import clean_color
from .masks import MaskError

OPERATION = "watermark"
MODVERSION = 7
_HEAD = struct.Struct("<4fif3i")
_TAIL = struct.Struct("<512s3f64s")
POSITIONS = ["top left", "top", "top right", "left", "centre", "right", "bottom left", "bottom", "bottom right"]
_ALIASES = {"center": "centre", "middle": "centre", "top center": "top", "top centre": "top",
            "bottom center": "bottom", "bottom centre": "bottom"}
TEXT_FILE, SHADOW_FILE = "simple-text.svg", "simple-text-shadow.svg"
BUILTIN_FILES = ["darktable.svg", "fixed-size-text.svg", "hasselblad.svg", "metadata-template.svg", "promo.svg",
                 SHADOW_FILE, TEXT_FILE]
DEFAULT_MARGIN = 0.02          # of the picture, towards the inside, for a mark at an edge


def user_folder() -> str:
    return os.path.join(config.config_dir(), "watermarks")


def available_files() -> list[str]:
    try:
        own = sorted(name for name in os.listdir(user_folder()) if name.lower().endswith((".svg", ".png")))
    except OSError:
        own = []
    return own + [name for name in BUILTIN_FILES if name not in own]


def _split(params: bytes) -> tuple[list[Any], bytes, list[Any]]:
    name_bytes = len(params) - _HEAD.size - _TAIL.size
    if name_bytes not in (64, 256):
        raise MaskError("unsupported_module_version", f"unexpected size of the watermark settings ({len(params)} bytes)")
    head = list(_HEAD.unpack(params[:_HEAD.size]))
    tail = list(_TAIL.unpack(params[_HEAD.size + name_bytes:]))
    return head, params[_HEAD.size:_HEAD.size + name_bytes], tail


def _unpack(item: masks.HistoryItem) -> tuple[list[Any], bytes, list[Any]]:
    if item.modversion != MODVERSION:
        raise MaskError("unsupported_module_version",
                        f"this photo's watermark is stored as version {item.modversion}; only version "
                        f"{MODVERSION} of darktable 5.6 is understood")
    return _split(item.params)


def _text(raw: bytes) -> str:
    return raw.split(b"\0", 1)[0].decode("utf-8", "replace")


def _describe(head: list[Any], name: bytes, tail: list[Any], enabled: bool) -> dict[str, Any]:
    alignment = head[4]
    return {"module": OPERATION, "enabled": enabled, "text": _text(tail[0]), "file": _text(name),
            "position": POSITIONS[alignment] if 0 <= alignment < 9 else str(alignment),
            "size_percent": round(head[1], 2), "opacity": round(head[0], 1),
            "color": [round(255 * float(v)) for v in tail[1:4]], "font": _text(tail[4]),
            "offset": [round(head[2], 4), round(head[3], 4)], "rotation": round(head[5], 2)}


def read(sidecar: masks.Sidecar) -> dict[str, Any]:
    item = sidecar.latest(OPERATION)
    if item is None:
        return {"module": OPERATION, "enabled": False, "note": "the photo has no watermark"}
    head, name, tail = _unpack(item)
    return _describe(head, name, tail, item.enabled)


def _number(name: str, value: Any, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or not low <= value <= high:
        raise ValueError(f"{name} must be a number from {low:g} to {high:g}")
    return float(value)


def clean(text: Any = None, position: Any = None, size_percent: Any = None, color: Any = None, opacity: Any = None,
          font: Any = None, shadow: Any = None, offset: Any = None, rotation: Any = None, file: Any = None
          ) -> dict[str, Any]:
    """Validate the settings given (None = leave as it is). Raises ValueError."""
    settings: dict[str, Any] = {}
    if text is not None:
        if not isinstance(text, str) or not text.strip() or "\n" in text or len(text.encode("utf-8")) >= 512:
            raise ValueError("text must be one line of 1 to 511 bytes")
        settings["text"] = text
    if position is not None:
        key = position.strip().lower().replace("-", " ") if isinstance(position, str) else ""
        key = _ALIASES.get(key, key)
        if key not in POSITIONS:
            raise ValueError(f"position must be one of {POSITIONS}")
        settings["alignment"] = POSITIONS.index(key)
    if size_percent is not None:
        settings["scale"] = _number("size_percent", size_percent, 1, 500)
    if color is not None:
        settings["color"] = clean_color("color", color)
    if opacity is not None:
        settings["opacity"] = _number("opacity", opacity, 0, 100)
    if font is not None:
        if not isinstance(font, str) or not font.strip() or len(font.encode("utf-8")) >= 60:
            raise ValueError('font must be a font name such as "DejaVu Sans" or "DejaVu Serif Bold Italic"')
        name = font.strip()
        settings["font"] = name if name.rsplit(" ", 1)[-1].isdigit() else name + " 10"
    if shadow is not None:
        if not isinstance(shadow, bool):
            raise ValueError("shadow must be true or false")
        settings["shadow"] = shadow
    if offset is not None:
        if not isinstance(offset, (list, tuple)) or len(offset) != 2:
            raise ValueError("offset must be [x, y], each from -1 to 1 (fractions of the picture)")
        settings["offset"] = (_number("offset", offset[0], -1, 1), _number("offset", offset[1], -1, 1))
    if rotation is not None:
        settings["rotation"] = _number("rotation", rotation, -180, 180)
    if file is not None:
        if not isinstance(file, str) or file.strip() not in available_files():
            raise ValueError(f"file must be one of {available_files()} (put your own .svg or .png into "
                             f"{user_folder()})")
        settings["file"] = file.strip()
    return settings


_PLACEHOLDERS = {"text": "$(WATERMARK_TEXT)", "color": "$(WATERMARK_COLOR)", "font": "$(WATERMARK_FONT"}


def unused(file: str, given: Any) -> list[str]:
    """Which of the settings just given (text, color, font) this marker file does not use: a .png
    is drawn as it is, and an .svg only takes them where it has darktable's placeholders. Only
    files in the user's own folder can be looked into."""
    asked = [name for name in ("text", "color", "font") if name in given]
    if not asked:
        return []
    if file.lower().endswith(".png"):
        return asked
    try:
        with open(os.path.join(user_folder(), file), encoding="utf-8", errors="replace") as handle:
            content = handle.read()
    except OSError:
        return []
    return [name for name in asked if _PLACEHOLDERS[name] not in content]


def _margin(alignment: int) -> tuple[float, float]:
    """Offsets that pull a mark at an edge a little into the picture (positive = right / down)."""
    column, row = alignment % 3, alignment // 3
    return ((DEFAULT_MARGIN, 0.0, -DEFAULT_MARGIN)[column], (DEFAULT_MARGIN, 0.0, -DEFAULT_MARGIN)[row])


def write(sidecar: masks.Sidecar, settings: dict[str, Any]) -> dict[str, Any]:
    item = sidecar.latest(OPERATION)
    if item is None:
        raise MaskError("not_in_edit", "the watermark is not part of this photo's edit yet")
    head, name, tail = _unpack(item)
    name_bytes = len(name)
    if "text" in settings:
        tail[0] = settings["text"].encode("utf-8").ljust(512, b"\0")
        if "file" not in settings and _text(name) not in (TEXT_FILE, SHADOW_FILE):
            name = TEXT_FILE.encode().ljust(name_bytes, b"\0")      # a marker that shows the text
    if "file" in settings:
        name = settings["file"].encode("utf-8").ljust(name_bytes, b"\0")
    if "shadow" in settings and _text(name) in (TEXT_FILE, SHADOW_FILE):
        name = (SHADOW_FILE if settings["shadow"] else TEXT_FILE).encode().ljust(name_bytes, b"\0")
    if "alignment" in settings:
        head[4] = settings["alignment"]
        if "offset" not in settings:
            head[2], head[3] = _margin(settings["alignment"])
    if "offset" in settings:
        head[2], head[3] = settings["offset"]
    if "scale" in settings:
        head[1] = settings["scale"]
        head[6] = 0                                # scale on: the image
    if "opacity" in settings:
        head[0] = settings["opacity"]
    if "rotation" in settings:
        head[5] = settings["rotation"]
    if "color" in settings:
        tail[1:4] = settings["color"]
    if "font" in settings:
        tail[4] = settings["font"].encode("utf-8").ljust(64, b"\0")
    attributes = masks._entry_attributes(item)
    attributes["params"] = masks.encode_blob(_HEAD.pack(*head) + name + _TAIL.pack(*tail))
    attributes["enabled"] = "1"
    num = sidecar.append_history(attributes, sidecar.forms())
    result = {**_describe(head, name, tail, True), "history_item": num}
    ignored = unused(result["file"], settings)
    if ignored:
        result["note"] = (f"the marker file {result['file']} does not use {' or '.join(ignored)}: "
                          + ("a .png is drawn as it is" if result["file"].lower().endswith(".png") else
                             "an .svg only takes them where it contains $(WATERMARK_TEXT), $(WATERMARK_COLOR) "
                             "or $(WATERMARK_FONT_FAMILY)")
                          + ". Leave `file` out and give `text` for a plain text mark.")
    return result
