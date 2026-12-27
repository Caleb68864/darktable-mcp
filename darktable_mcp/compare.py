"""Before/after comparison images and per-photo edit checkpoints.

Pure Pillow and file handling, no darktable bridge: `compose` puts a "before" and an "after"
render into one labelled image, and `CheckpointStore` keeps copies of a photo's XMP sidecar (its
whole edit) in a temporary folder owned by this process so an earlier state can be loaded back.
"""

from __future__ import annotations

import atexit
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from . import overlay

LAYOUTS = ("side_by_side", "stacked")
MAX_CHECKPOINTS = 10          # per photo; the oldest is dropped when an 11th is saved
MAX_NAME = 60

# An XMP sidecar with an empty history. darktable-cli loads the sidecar that sits next to a photo
# (its live edit) unless it is handed one explicitly; this one makes it render the unedited photo.
BLANK_XMP = """<?xml version="1.0" encoding="UTF-8"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="XMP Core 4.4.0-Exiv2">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
    xmlns:darktable="http://darktable.sf.net/"
   darktable:xmp_version="5"
   darktable:history_end="0"/>
 </rdf:RDF>
</x:xmpmeta>
"""

_BACKGROUND = (24, 24, 24)
_BAR = (0, 0, 0)
_TEXT = (255, 255, 255)
_ACCENT = {"before": (255, 214, 10), "after": (0, 224, 255)}
_GAP = 6


# ---- comparison image -----------------------------------------------------------------------

def _panel(picture: Image.Image, text: str, accent: tuple[int, int, int], bar: int) -> Image.Image:
    """The picture under a black label bar that says `text`, so no label ever covers the photo."""
    canvas = Image.new("RGB", (picture.width, picture.height + bar), _BAR)
    canvas.paste(picture, (0, bar))
    draw = ImageDraw.Draw(canvas)
    font = overlay._font(max(10, round(bar * 0.62)))
    _width, height = overlay._text_size(draw, text, font)
    draw.rectangle((0, 0, max(3, bar // 6), bar - 1), fill=accent)   # colour tab: before / after
    overlay._text(draw, (bar // 6 + 8, max(0, (bar - height) // 2 - 1)), text, font, fill=_TEXT)
    return canvas


def _fit(picture: Image.Image, width: int | None = None, height: int | None = None) -> Image.Image:
    """Scale to the given width or height, keeping the aspect ratio (a no-op if already that size)."""
    if width is not None and picture.width != width:
        return picture.resize((width, max(1, round(picture.height * width / picture.width))), Image.LANCZOS)
    if height is not None and picture.height != height:
        return picture.resize((max(1, round(picture.width * height / picture.height)), height), Image.LANCZOS)
    return picture


def compose(before: Image.Image, after: Image.Image, before_label: str = "BEFORE",
            after_label: str = "AFTER", layout: str = "side_by_side") -> Image.Image:
    """One image holding both renders, each under its own label bar.

    `side_by_side` puts `before` on the left and `after` on the right at the same height;
    `stacked` puts `before` on top and `after` below at the same width. The two renders differ in
    size only when the edit crops or rotates the photo; the "before" is then scaled to match.
    """
    if layout not in LAYOUTS:
        raise ValueError(f"layout must be one of {', '.join(LAYOUTS)}")
    before, after = before.convert("RGB"), after.convert("RGB")
    side = layout == "side_by_side"
    before = _fit(before, height=after.height) if side else _fit(before, width=after.width)
    bar = max(22, round(max(after.size) / 30))
    first = _panel(before, before_label, _ACCENT["before"], bar)
    second = _panel(after, after_label, _ACCENT["after"], bar)
    if side:
        canvas = Image.new("RGB", (first.width + _GAP + second.width, first.height), _BACKGROUND)
        canvas.paste(first, (0, 0))
        canvas.paste(second, (first.width + _GAP, 0))
    else:
        canvas = Image.new("RGB", (first.width, first.height + _GAP + second.height), _BACKGROUND)
        canvas.paste(first, (0, 0))
        canvas.paste(second, (0, first.height + _GAP))
    return canvas


# ---- checkpoints ----------------------------------------------------------------------------

class CheckpointError(ValueError):
    """A checkpoint name or lookup was unusable; the message says what to do."""


def clean_name(value: Any) -> str:
    """The name trimmed, or "" for none. Raises CheckpointError for text that is not a usable name."""
    if not isinstance(value, str):
        raise CheckpointError("name must be text")
    name = value.strip()
    if len(name) > MAX_NAME:
        raise CheckpointError(f"name is longer than {MAX_NAME} characters")
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise CheckpointError("name must not contain control characters")
    return name


@dataclass
class Checkpoint:
    name: str
    path: Path
    number: int           # 1, 2, 3 ... per photo, in the order they were taken
    saved_at: float

    def summary(self) -> dict[str, Any]:
        return {"name": self.name, "number": self.number, "saved_at": time.strftime(
            "%H:%M:%S", time.localtime(self.saved_at))}


class CheckpointStore:
    """Saved XMP texts, per photo id, in a temporary folder that is removed when the server exits."""

    def __init__(self, limit: int = MAX_CHECKPOINTS, root: Path | None = None) -> None:
        self.limit = limit
        self._root = root
        self._owned = root is None
        self._items: dict[int, list[Checkpoint]] = {}
        self._counter: dict[int, int] = {}
        self._lock = threading.RLock()
        self._cleanup_registered = False

    def _folder(self) -> Path:
        if self._root is None:
            self._root = Path(tempfile.mkdtemp(prefix="dtmcp_checkpoints_"))
        if self._owned and not self._cleanup_registered:
            atexit.register(self.close)
            self._cleanup_registered = True
        self._root.mkdir(parents=True, exist_ok=True)
        return self._root

    def close(self) -> None:
        """Delete every saved checkpoint (the folder is only removed if the store created it)."""
        with self._lock:
            if self._root is not None and self._owned:
                shutil.rmtree(self._root, ignore_errors=True)
                self._root = None
            self._items.clear()

    def save(self, image_id: int, name: str, text: str) -> Checkpoint:
        """Keep `text` as the checkpoint `name` of photo `image_id` (the next free "checkpoint N"
        when `name` is empty). An existing checkpoint of that name is replaced."""
        name = clean_name(name)
        with self._lock:
            items = self._items.setdefault(image_id, [])
            number = self._counter.get(image_id, 0) + 1
            self._counter[image_id] = number
            if not name:
                name = f"checkpoint {number}"
            for old in [c for c in items if c.name.casefold() == name.casefold()]:
                self._drop(items, old)
            path = self._folder() / f"{image_id}_{number}.xmp"
            path.write_text(text, encoding="utf-8")
            entry = Checkpoint(name, path, number, time.time())
            items.append(entry)
            while len(items) > self.limit:
                self._drop(items, items[0])
            return entry

    @staticmethod
    def _drop(items: list[Checkpoint], entry: Checkpoint) -> None:
        items.remove(entry)
        try:
            entry.path.unlink()
        except OSError:
            pass

    def list(self, image_id: int) -> list[Checkpoint]:
        with self._lock:
            return list(self._items.get(image_id, []))

    def find(self, image_id: int, name: str = "") -> Checkpoint:
        """The checkpoint called `name` of the photo, or its most recent one when `name` is empty."""
        name = clean_name(name)
        with self._lock:
            items = self._items.get(image_id, [])
            if not items:
                raise CheckpointError("this photo has no checkpoints yet; call mark_checkpoint first")
            if not name:
                return items[-1]
            for entry in items:
                if entry.name.casefold() == name.casefold():
                    return entry
            known = ", ".join(repr(c.name) for c in items)
            raise CheckpointError(f"no checkpoint named {name!r} for this photo (have: {known})")
