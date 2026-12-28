"""The lens correction module (`lens`): which camera and lens it corrects for, read and written in a
sidecar, and a search through the Lensfun database that darktable takes its lens data from.

Layout of dt_iop_lens_params_t, version 10 (darktable 5.6.0, src/iop/lens.cc), 356 bytes: method,
corrections, mode, scale, crop factor, focal length, aperture, distance, target geometry, camera
name (128 bytes), lens name (128 bytes), TCA override and factors, the fine-tune factors of the
embedded-metadata method, "has been set" and the manual vignette.
"""

from __future__ import annotations

import functools
import os
import struct
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Any

from . import config, masks
from .masks import MaskError

OPERATION = "lens"
MODVERSION = 10
_PARAMS = struct.Struct("<3i5fi128s128si2f5fifi3f2f")
(_METHOD, _FLAGS, _MODE, _SCALE, _CROP, _FOCAL, _APERTURE, _DISTANCE, _GEOMETRY, _CAMERA, _LENS, _TCA_OVERRIDE,
 _TCA_R, _TCA_B, _FT_DIST, _FT_VIG, _FT_CA_R, _FT_CA_B, _SCALE_MD_V1, _MD_VERSION, _SCALE_MD, _HAS_BEEN_SET,
 _V_STRENGTH, _V_RADIUS, _V_STEEPNESS) = range(25)
METHODS = {0: "embedded metadata", 1: "Lensfun database", 2: "only manual vignette"}
LENSFUN = 1
# bits: 1 = TCA, 2 = vignetting, 4 = distortion
CORRECTIONS = {0: "none", 7: "all", 5: "distortion & TCA", 6: "distortion & vignetting", 3: "TCA & vignetting",
               4: "only distortion", 1: "only TCA", 2: "only vignetting"}
_NAME_BYTES = 128


def _text(raw: bytes) -> str:
    return raw.split(b"\0", 1)[0].decode("utf-8", "replace")


def _unpack(item: masks.HistoryItem) -> list[Any]:
    if item.modversion != MODVERSION or len(item.params) != _PARAMS.size:
        raise MaskError("unsupported_module_version",
                        f"this photo's lens correction is stored as version {item.modversion} "
                        f"({len(item.params)} bytes); only version {MODVERSION} of darktable 5.6 is understood")
    return list(_PARAMS.unpack(item.params))


# ---------------------------------------------------------------------------------------------
# The Lensfun database: XML files with <camera> (maker, model, mount), <lens> (maker, model, mounts)
# and <mount> (name, compatible mounts) entries.
# ---------------------------------------------------------------------------------------------

def database_dirs() -> list[Path]:
    """Folders that may hold Lensfun XML files, the user's own updates first."""
    configured = os.environ.get("DARKTABLE_LENSFUN_DIR")
    if configured:
        return [Path(configured)]
    roots = [Path.home() / ".local/share/lensfun/updates", Path.home() / ".local/share/lensfun",
             Path("/var/lib/lensfun-updates")]
    bin_dir = config.bin_dir()
    if bin_dir:
        roots.append(Path(bin_dir).parent / "share" / "lensfun")
    roots += [Path("/usr/share/lensfun"), Path("/usr/local/share/lensfun"),
              Path("/opt/homebrew/share/lensfun"), Path("/Applications/darktable.app/Contents/Resources/share/lensfun")]
    found = []
    for root in roots:
        try:
            versions = sorted((p for p in root.glob("version_*") if p.is_dir()), key=lambda p: p.name, reverse=True)
            candidates = versions + [root]
            found += [p for p in candidates if any(p.glob("*.xml"))]
        except OSError:
            continue
    return found


@functools.lru_cache(maxsize=4)
def _load(directory: str) -> dict[str, Any]:
    cameras: dict[str, dict[str, Any]] = {}
    lenses: dict[str, dict[str, Any]] = {}
    mounts: dict[str, set[str]] = {}
    for path in sorted(Path(directory).glob("*.xml")):
        try:
            root = ElementTree.parse(path).getroot()
        except (ElementTree.ParseError, OSError):
            continue
        for mount in root.iter("mount"):
            name = (mount.findtext("name") or "").strip()
            if name:
                mounts.setdefault(name, set()).update((c.text or "").strip() for c in mount.findall("compat"))
        for kind, store in (("camera", cameras), ("lens", lenses)):
            for entry in root.iter(kind):
                models = entry.findall("model")
                names = [(m.text or "").strip() for m in models if not m.get("lang")] or \
                        [(m.text or "").strip() for m in models]
                if not names or not names[0]:
                    continue
                other = [(m.text or "").strip() for m in models if m.get("lang")]
                makers = [m for m in entry.findall("maker") if not m.get("lang")] or entry.findall("maker")
                store.setdefault(names[0].lower(), {
                    "name": names[0], "maker": (makers[0].text or "").strip() if makers else "",
                    "mounts": [(m.text or "").strip() for m in entry.findall("mount")],
                    "search": " ".join([names[0], *other, (makers[0].text or "") if makers else ""]).lower()})
    return {"cameras": cameras, "lenses": lenses, "mounts": mounts}


def database() -> dict[str, Any] | None:
    """The first Lensfun database found, or None."""
    for directory in database_dirs():
        data = _load(str(directory))
        if data["lenses"]:
            return data
    return None


def _camera_mounts(data: dict[str, Any], camera: str) -> set[str] | None:
    entry = data["cameras"].get(camera.strip().lower())
    if entry is None:
        return None
    fits: set[str] = set()
    for mount in entry["mounts"]:
        fits.add(mount)
        fits |= data["mounts"].get(mount, set())
    return fits


def find_lenses(data: dict[str, Any], query: str, camera: str = "", limit: int = 25) -> dict[str, Any]:
    """Lenses whose maker or name contain every word of `query`; those that fit the camera's mount first."""
    words = query.lower().split()
    fits = _camera_mounts(data, camera) if camera else None
    matches = []
    for entry in data["lenses"].values():
        if all(word in entry["search"] for word in words):
            fit = None if fits is None else any(mount in fits for mount in entry["mounts"])
            matches.append({"lens": entry["name"], "maker": entry["maker"], "fits_camera": fit})
    matches.sort(key=lambda m: (m["fits_camera"] is False, m["lens"].lower()))
    result: dict[str, Any] = {"query": query, "found": len(matches), "lenses": matches[:limit]}
    if len(matches) > limit:
        result["note"] = f"showing {limit} of {len(matches)}: add a word (focal length, maker) to narrow it down"
    if camera and fits is None:
        result["camera_note"] = f"camera '{camera}' is not in the lens database, so the mount could not be checked"
    return result


# ---------------------------------------------------------------------------------------------
# Reading and writing the module's settings
# ---------------------------------------------------------------------------------------------

def _describe(values: list[Any], enabled: bool, data: dict[str, Any] | None) -> dict[str, Any]:
    camera, lens = _text(values[_CAMERA]), _text(values[_LENS])
    result: dict[str, Any] = {
        "module": OPERATION, "enabled": enabled,
        "method": METHODS.get(values[_METHOD], str(values[_METHOD])),
        "corrections": CORRECTIONS.get(values[_FLAGS], str(values[_FLAGS])),
        "camera": camera, "lens": lens,
        "focal_length": round(values[_FOCAL], 2), "aperture": round(values[_APERTURE], 2),
        "distance": round(values[_DISTANCE], 2), "crop_factor": round(values[_CROP], 3),
        "manual_vignette": {"strength": round(values[_V_STRENGTH], 3), "radius": round(values[_V_RADIUS], 3),
                            "steepness": round(values[_V_STEEPNESS], 3)},
    }
    if data is None:
        result["database"] = "not found (set DARKTABLE_LENSFUN_DIR to the folder with Lensfun's XML files)"
    else:
        result["camera_in_database"] = camera.lower() in data["cameras"]
        result["lens_in_database"] = lens.lower() in data["lenses"]
        if values[_METHOD] == LENSFUN and not result["lens_in_database"]:
            result["advice"] = ("this lens name is not in the lens database under exactly this name, so the "
                                "Lensfun method probably corrects nothing (darktable matches names loosely; "
                                "`show_effect(\"lens\")` tells for sure). Search with `find`, then set `lens`.")
    return result


def read(sidecar: masks.Sidecar, data: dict[str, Any] | None) -> dict[str, Any]:
    item = sidecar.latest(OPERATION)
    if item is None:
        return {"module": OPERATION, "enabled": False,
                "note": "lens correction has not been used on this photo; switch it on to see what darktable detects"}
    return _describe(_unpack(item), item.enabled, data)


def _name(value: str, what: str) -> bytes:
    raw = value.strip().encode("utf-8")
    if not raw or len(raw) >= _NAME_BYTES:
        raise MaskError("bad_name", f"{what} must be a name of 1 to {_NAME_BYTES - 1} bytes")
    return raw.ljust(_NAME_BYTES, b"\0")


def write(sidecar: masks.Sidecar, data: dict[str, Any] | None, lens: str = "", camera: str = "",
          focal_length: float | None = None, aperture: float | None = None, distance: float | None = None
          ) -> dict[str, Any]:
    """Choose the lens (and camera) by its exact Lensfun name and/or correct the shooting data the
    lens profile is looked up with. Switches the module on with the Lensfun method."""
    item = sidecar.latest(OPERATION)
    if item is None:
        raise MaskError("not_in_edit", "lens correction is not part of this photo's edit yet")
    values = _unpack(item)
    for value, what, store in ((lens, "lens", "lenses"), (camera, "camera", "cameras")):
        if not value:
            continue
        chosen = value.strip()
        if data is not None:
            entry = data[store].get(chosen.lower())
            if entry is None:
                raise MaskError(f"unknown_{what}", f"'{chosen}' is not a {what} name in the lens database",
                                hint="Search with `find` and use a name exactly as listed.")
            chosen = entry["name"]
        values[_LENS if what == "lens" else _CAMERA] = _name(chosen, what)
    for value, index, low, high, what in ((focal_length, _FOCAL, 1.0, 5000.0, "focal_length"),
                                          (aperture, _APERTURE, 0.5, 128.0, "aperture"),
                                          (distance, _DISTANCE, 0.01, 100000.0, "distance")):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise MaskError("bad_value", f"{what} must be a number from {low:g} to {high:g}")
        values[index] = float(value)
    values[_METHOD] = LENSFUN
    values[_HAS_BEEN_SET] = 1
    attributes = masks._entry_attributes(item)
    attributes["params"] = masks.encode_blob(_PARAMS.pack(*values))
    attributes["enabled"] = "1"
    num = sidecar.append_history(attributes, sidecar.forms())
    return {**_describe(values, True, data), "history_item": num}
