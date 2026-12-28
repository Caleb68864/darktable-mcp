"""The LUT 3D module (`lut3d`): applying a colour look from a LUT file, through the sidecar.

darktable only reads LUT files from inside ONE root folder, set in its preferences (processing >
"3D lut root folder", conf key plugins/darkroom/lut3d/def_path); the module stores the file's path
relative to that folder, with forward slashes.

Layout of dt_iop_lut3d_params_t, version 3 (darktable 5.6.0, src/iop/lut3d.c), 12940 bytes: the
relative file path (512 bytes), application colour space, interpolation, and for compressed (.gmz)
LUTs a keypoint count, the keypoints and the LUT's name inside the file.
"""

from __future__ import annotations

import os
import struct
from pathlib import Path
from typing import Any

from . import config, masks
from .masks import MaskError

OPERATION = "lut3d"
MODVERSION = 3
_PARAMS = struct.Struct("<512s3i12288s128s")
CONF_KEY = "plugins/darkroom/lut3d/def_path"
COLOR_SPACES = ["sRGB", "Adobe RGB", "gamma Rec709 RGB", "linear Rec709 RGB", "linear Rec2020 RGB",
                "linear ProPhoto RGB"]
INTERPOLATIONS = ["tetrahedral", "trilinear", "pyramid"]
SUFFIXES = (".cube", ".3dl", ".png")          # .gmz (compressed) needs darktable's own file dialog
_PATH_BYTES = 512


def lut_folder() -> tuple[Path | None, str]:
    """darktable's LUT root folder and where that was learned: the DARKTABLE_LUT_DIR environment
    variable, else darktable's settings file (written when darktable exits)."""
    configured = os.environ.get("DARKTABLE_LUT_DIR")
    if configured:
        return Path(configured), "DARKTABLE_LUT_DIR"
    try:
        with open(os.path.join(config.config_dir(), "darktablerc"), encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith(CONF_KEY + "="):
                    value = line.split("=", 1)[1].strip()
                    return (Path(value), "darktable's preferences") if value else (None, "")
    except OSError:
        pass
    return None, ""


NO_FOLDER_HINT = ("In darktable: preferences > processing > '3D lut root folder', choose the folder that holds "
                  "your LUT files, then restart darktable. Or set the DARKTABLE_LUT_DIR environment variable of "
                  "this server to that same folder.")


def list_luts(folder: Path, search: str = "", limit: int = 60) -> dict[str, Any]:
    """LUT files under the root folder (relative paths), filtered by the words of `search`."""
    words = search.lower().split()
    found = []
    for root, dirs, files in os.walk(folder):
        dirs.sort()
        for name in sorted(files):
            if name.lower().endswith(SUFFIXES):
                relative = (Path(root) / name).relative_to(folder).as_posix()
                if all(word in relative.lower() for word in words):
                    found.append(relative)
    result: dict[str, Any] = {"folder": str(folder), "found": len(found), "files": found[:limit]}
    if len(found) > limit:
        result["note"] = f"showing {limit} of {len(found)}: give `search` words to narrow it down"
    if not found and not words:
        result["note"] = "no .cube, .3dl or .png (HaldCLUT) files in this folder"
    return result


def resolve(folder: Path, file: str) -> str:
    """The path darktable wants for `file` (relative to the root folder, forward slashes). Raises MaskError."""
    given = Path(file.strip())
    full = given if given.is_absolute() else folder / given
    try:
        relative = full.resolve().relative_to(folder.resolve()).as_posix()
    except (ValueError, OSError):
        raise MaskError("outside_lut_folder", f"'{file}' is not inside darktable's LUT folder {folder}",
                        hint="darktable only reads LUTs from inside that folder: copy the file there.") from None
    if not full.is_file():
        raise MaskError("no_such_lut", f"no LUT file '{relative}' in {folder}",
                        hint="List the files with `search`.")
    if not relative.lower().endswith(SUFFIXES):
        raise MaskError("unsupported_lut", f"'{relative}' is not a .cube, .3dl or .png (HaldCLUT) file")
    if len(relative.encode("utf-8")) >= _PATH_BYTES:
        raise MaskError("unsupported_lut", "the file's path inside the LUT folder is too long")
    return relative


def _unpack(item: masks.HistoryItem) -> list[Any]:
    if item.modversion != MODVERSION or len(item.params) != _PARAMS.size:
        raise MaskError("unsupported_module_version",
                        f"this photo's LUT 3D is stored as version {item.modversion} ({len(item.params)} bytes); "
                        f"only version {MODVERSION} of darktable 5.6 is understood")
    return list(_PARAMS.unpack(item.params))


def _label(options: list[str], index: int) -> str:
    return options[index] if 0 <= index < len(options) else str(index)


def _describe(values: list[Any], enabled: bool) -> dict[str, Any]:
    file = values[0].split(b"\0", 1)[0].decode("utf-8", "replace")
    return {"module": OPERATION, "enabled": enabled, "file": file or None,
            "color_space": _label(COLOR_SPACES, values[1]), "interpolation": _label(INTERPOLATIONS, values[2])}


def read(sidecar: masks.Sidecar) -> dict[str, Any]:
    item = sidecar.latest(OPERATION)
    if item is None:
        return {"module": OPERATION, "enabled": False, "file": None}
    return _describe(_unpack(item), item.enabled)


def write(sidecar: masks.Sidecar, relative: str, color_space: str = "sRGB", interpolation: str = "tetrahedral"
          ) -> dict[str, Any]:
    if color_space not in COLOR_SPACES:
        raise MaskError("bad_color_space", f"color_space must be one of {COLOR_SPACES}")
    if interpolation not in INTERPOLATIONS:
        raise MaskError("bad_interpolation", f"interpolation must be one of {INTERPOLATIONS}")
    item = sidecar.latest(OPERATION)
    if item is None:
        raise MaskError("not_in_edit", "LUT 3D is not part of this photo's edit yet")
    _unpack(item)                                         # version check
    values = [relative.encode("utf-8").ljust(_PATH_BYTES, b"\0"), COLOR_SPACES.index(color_space),
              INTERPOLATIONS.index(interpolation), 0, b"\0" * 12288, b"\0" * 128]
    attributes = masks._entry_attributes(item)
    attributes["params"] = masks.encode_blob(_PARAMS.pack(*values))
    attributes["enabled"] = "1"
    num = sidecar.append_history(attributes, sidecar.forms())
    return {**_describe(values, True), "history_item": num}
