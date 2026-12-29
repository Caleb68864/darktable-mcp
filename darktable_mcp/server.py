"""darktable-mcp server: tools that let Claude edit photos live in darktable's darkroom."""

from __future__ import annotations

import functools
import inspect
import os
import re
import shutil
import struct
import tempfile
import time
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP, Image

from . import borders
from . import compare
from . import config as config_module
from . import controls
from . import curves
from . import framing
from . import history
from . import lens as lens_data
from . import demosaic as demosaic_module
from . import levels
from . import luts
from . import masks
from . import mixer
from . import module_catalog
from . import overlay
from . import playbooks
from . import watermark as watermarks
from . import zones
from .bridge import (
    Bridge,
    DarktableError,
    DarktableHung,
    DarktableLuaError,
    DarktableNotRunning,
    DarktableTimeout,
)

mcp = FastMCP("darktable", instructions=playbooks.SERVER_INSTRUCTIONS)
bridge = Bridge()

_ERROR_CODES = {
    DarktableHung: "hung",
    DarktableTimeout: "timeout",
    DarktableNotRunning: "darktable_not_running",
    DarktableLuaError: "lua_error",
    DarktableError: "darktable_error",
}


def _error_payload(exc: Exception) -> dict[str, Any]:
    for cls, code in _ERROR_CODES.items():
        if isinstance(exc, cls):
            return {
                "ok": False,
                "error": code,
                "message": str(exc),
                "hint": getattr(exc, "hint", ""),
            }
    return {"ok": False, "error": "internal_error", "message": f"{type(exc).__name__}: {exc}"}


def _guard(call) -> dict[str, Any]:
    """Run a bridge call and always return a structured result — never raise out of a tool."""
    try:
        result = call()
    except Exception as exc:  # noqa: BLE001 - tools must never raise; report instead
        return _error_payload(exc)
    # A Lua-level failure comes back as {"error": ...}; surface it as a diagnosable not-ok result.
    if isinstance(result, dict) and "error" in result and "ok" not in result:
        payload = {"ok": False, "error": "darktable_error", "message": result["error"]}
        if isinstance(result.get("code"), str):  # a more specific machine-readable error (e.g. ambiguous_source)
            payload["error"] = result["code"]
        for key in ("where", "steps", "failed_at", "created", "skipped", "failed", "match_count", "candidates"):
            if key in result:
                payload[key] = result[key]
        return payload
    return {"ok": True, "result": result}


def _text_args(*names: str, limit: int = 4096):
    """Decorator: reject non-string (or over-long) values for the named parameters with `bad_<name>`."""
    def decorate(fn):
        signature = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            bound = signature.bind_partial(*args, **kwargs)
            for name in names:
                if name in bound.arguments:
                    error = _bad_text(bound.arguments[name], name, limit)
                    if error:
                        return error
            return fn(*args, **kwargs)
        return wrapper
    return decorate


def _validated_name(value: str) -> str | None:
    """Return a trimmed, valid external name/path, or None when it is unusable."""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped if 1 <= len(stripped) <= 255 else None


def _local_path(value: str, kind: str) -> tuple[str | None, dict[str, Any] | None]:
    """Expand `~` and require the path to exist (kind: 'file', 'dir' or 'any')."""
    if not isinstance(value, str) or not value.strip():
        return None, {"ok": False, "error": "bad_path", "message": "path must not be empty"}
    if len(value) > 4096:
        return None, {"ok": False, "error": "bad_path", "message": "path is longer than 4096 characters"}
    path = Path(value).expanduser()  # not stripped: file names may begin or end with spaces
    if not path.is_absolute():
        return None, {"ok": False, "error": "bad_path", "message": f"path must be absolute (or start with ~): {value}",
                      "hint": "darktable resolves relative paths against its own working directory."}
    ok = {"file": path.is_file(), "dir": path.is_dir(), "any": path.exists()}[kind]
    if not ok:
        return None, {"ok": False, "error": "bad_path", "message": f"{kind if kind != 'any' else 'path'} does not exist: {path}",
                      "hint": "Use an absolute path that exists on the machine running darktable."}
    # as_posix(): forward slashes survive darktable's Lua and are accepted by Windows APIs too.
    return path.as_posix(), None


def _bad_int(value: Any, name: str, low: int, high: int, clamp: bool = False) -> dict[str, Any] | None:
    """Return an error payload unless `value` is a real int (not bool) within low..high."""
    if isinstance(value, bool) or not isinstance(value, int) or (not clamp and not low <= value <= high):
        return {"ok": False, "error": f"bad_{name}", "message": f"{name} must be an integer from {low} to {high}"}
    return None


def _bad_text(value: Any, name: str, maximum: int = 10000, required: bool = False) -> dict[str, Any] | None:
    """Return an error payload unless `value` is a string of acceptable length."""
    if not isinstance(value, str):
        return {"ok": False, "error": f"bad_{name}", "message": f"{name} must be text"}
    if required and not value.strip():
        return {"ok": False, "error": f"bad_{name}", "message": f"{name} must not be empty"}
    if len(value) > maximum:
        return {"ok": False, "error": f"bad_{name}", "message": f"{name} is longer than {maximum} characters"}
    return None


def _recipe_result(response: dict[str, Any]) -> dict[str, Any]:
    """Turn failed Lua recipe steps into an honest tool-level failure."""
    result = response.get("result")
    if not response.get("ok") or not isinstance(result, dict) or not isinstance(result.get("steps"), list):
        return response
    steps = result["steps"]
    failed = sum(not isinstance(step, dict) or not step.get("ok") for step in steps)
    if failed:
        return {"ok": False, "error": "recipe_step_failed",
                "message": f"{failed} of {len(steps)} recipe steps failed", "result": result}
    return response


@mcp.tool()
def dt_status() -> dict[str, Any]:
    """Check whether darktable is running and report its version, Lua API, and image count."""
    result = _guard(lambda: bridge.call("status"))
    if result.get("ok") and isinstance(result.get("result"), dict):
        try:
            result["result"]["view"] = bridge.raw_lua('local dt=require "darktable"; return dt.gui.current_view().id')
        except Exception:
            if isinstance(result.get("result"), dict):
                result["result"]["view"] = None
    return result


@mcp.tool()
def list_images(filter: str = "", limit: int = 50) -> dict[str, Any]:
    """List photos in the darktable library, optionally filtered by a filename substring."""
    error = _bad_text(filter, "filter", 255) or _bad_int(limit, "limit", 1, 500, clamp=True)
    if error:
        return error
    limit = max(1, min(limit, 500))
    return _guard(lambda: bridge.call("list_images", filter or None, limit))


@mcp.tool()
@_text_args("query", "folder")
def open_in_darkroom(query: str = "", image_id: int | None = None, folder: str = "") -> dict[str, Any]:
    """Open a photo in the darkroom so edits are visible, and make it the photo edits apply to.

    query: a filename substring. If several library photos match, the first is opened and the
    result lists `match_count` and `other_candidates` (id, filename, folder, version) with
    `ambiguous: true` -- check that the right one is open.
    image_id: the exact photo to open (ids come from `search_images`, `list_images`, `list_collection`
    or `duplicate_image`); needed to open a virtual copy, since copies share the original's filename.
    folder: optional folder-path substring to narrow a filename query (e.g. "2024-06-wedding").
    """
    if image_id is not None:
        error = _bad_int(image_id, "image_id", 1, 2**31 - 1)
        if error:
            return error
    elif not query.strip():
        return {"ok": False, "error": "bad_query", "message": "query must not be empty (or pass image_id)"}
    return _guard(lambda: bridge.call("open_in_darkroom", query, *_trim_none(image_id, folder or None)))


@mcp.tool()
def get_current_image() -> dict[str, Any]:
    """Report the photo currently open in the darkroom (the one edits apply to): id, filename,
    folder, rating, raw?, size, edited?, and key EXIF (ISO, aperture, shutter, focal length)."""
    return _guard(lambda: bridge.call("get_current_image"))


@mcp.tool()
@_text_args("control", "direction")
def adjust(control: str, direction: str, amount: int = 3) -> dict[str, Any]:
    """Nudge a control on the current photo and watch it change live.

    control: one of brightness/exposure, warmth/temperature, tint, contrast, saturation, vibrance,
    shadows, highlights, local_contrast, sharpen, dehaze, vignette, grain, chroma, brilliance and
    more (the full list is in the error for an unknown name and in `darktable_guide`).
    direction: "up" or "down".
    amount: relative step size 1 (tiny) to 10 (large); default 3.

    Read the `darktable_guide` tool to translate a user's words (e.g. "moody", "warmer") into
    the right control and direction.
    """
    if control.lower() not in controls.CONTROLS:
        return {
            "ok": False,
            "error": "unknown_control",
            "message": f"'{control}' is not a known control. Valid: {sorted(set(controls.CONTROLS))}",
        }
    if direction.lower() not in controls.DIRECTIONS:
        return {"ok": False, "error": "bad_direction", "message": "direction must be 'up' or 'down'"}
    if isinstance(amount, bool) or not isinstance(amount, int) or not 1 <= amount <= 10:
        return {"ok": False, "error": "bad_amount", "message": "amount must be an integer from 1 to 10"}
    return _guard(lambda: bridge.call("adjust", control.lower(), direction.lower(), amount))


@mcp.tool()
def list_looks() -> dict[str, Any]:
    """List the one-word semantic looks available to `apply_look` (warmer, moody, cinematic, ...)."""
    return {"ok": True, "result": {"looks": sorted(controls.LOOKS)}}


@mcp.tool()
@_text_args("look")
def apply_look(look: str) -> dict[str, Any]:
    """Apply a one-word semantic look to the current photo by nudging several controls together.

    look: one of warmer, cooler, brighter, darker, punchy, vivid, muted, faded, moody, golden,
    cinematic, soft, crisp, grainy, vignetted, film. Use this for an overall vibe, then fine-tune
    with `adjust`.
    """
    seq = controls.LOOKS.get(look.lower())
    if seq is None:
        return {
            "ok": False,
            "error": "unknown_look",
            "message": f"'{look}' is not a known look. Valid: {sorted(controls.LOOKS)}",
        }

    def run() -> dict[str, Any]:
        steps = []
        for index, (control, direction, amount) in enumerate(seq):
            step = bridge.call("adjust", control, direction, amount)
            if isinstance(step, dict) and "error" in step:
                return {"error": step["error"], "where": step.get("where", "apply_look"),
                        "steps": steps, "failed_at": index}
            steps.append(step)
        return {"look": look.lower(), "steps": steps}

    return _guard(run)


@mcp.tool()
def build_starter_styles(image_query: str) -> dict[str, Any]:
    """Create the "MCP - ..." starter style pack by building each look on a photo and saving it.

    Pass a filename substring for any photo to build on (its edits are reset afterward, so the
    photo is left untouched). Adds reusable styles Claude can later `apply_style`.
    """

    error = _bad_text(image_query, "query", 255, required=True)
    if error:
        return error

    def run() -> dict[str, Any]:
        opened = bridge.call("open_in_darkroom", image_query)
        if isinstance(opened, dict) and opened.get("error"):
            return opened
        try:
            created, skipped, failed = [], [], []
            listing = bridge.call("list_styles")
            if not isinstance(listing, dict) or listing.get("error") or not isinstance(listing.get("styles"), list):
                return {"error": "could not list existing styles: "
                                 f"{listing.get('error') if isinstance(listing, dict) else listing!r}"}
            existing = {st["name"] for st in listing["styles"] if isinstance(st, dict) and "name" in st}
            for name, seq in controls.STARTER_STYLES.items():
                style_name = f"MCP - {name}"
                if style_name in existing:
                    skipped.append(style_name)
                    continue
                reset = bridge.call("reset_current")
                step_error = reset.get("error") if isinstance(reset, dict) else None
                for c, d, a in seq:
                    if step_error:
                        break
                    step = bridge.call("adjust", c, d, a)
                    step_error = step.get("error") if isinstance(step, dict) else None
                if not step_error:
                    made = bridge.call("create_style_from_current", style_name, f"darktable-mcp starter: {name}")
                    step_error = made.get("error") if isinstance(made, dict) else None
                if step_error:
                    failed.append({"style": style_name, "error": str(step_error)})
                else:
                    created.append(style_name)
            if failed:
                return {"error": f"{len(failed)} starter style(s) failed", "created": created,
                        "skipped": skipped, "failed": failed}
            return {"created": created, "skipped": skipped}
        finally:
            bridge.call("reset_current")

    return _guard(run)


@mcp.tool()
def list_styles() -> dict[str, Any]:
    """List the saved styles (looks) available in darktable."""
    return _guard(lambda: bridge.call("list_styles"))


@mcp.tool()
@_text_args("name")
def apply_style(name: str, all_selected: bool = False) -> dict[str, Any]:
    """Apply a saved style to the current darkroom photo (or the whole lighttable selection).

    Styles hold module settings without drawn masks or extra instances; a style saved from a masked
    edit applies those modules to the whole picture (see `create_style_from_current`). Check the
    result with `get_preview`."""
    name = _validated_name(name)
    if name is None:
        return {"ok": False, "error": "bad_name", "message": "name must contain 1 to 255 characters"}
    return _guard(lambda: bridge.call("apply_style", name, all_selected))


@mcp.tool()
@_text_args("path")
def import_style(path: str) -> dict[str, Any]:
    """Import a .dtstyle file (e.g. a downloaded style or LUT-based look pack) into darktable."""
    path, error = _local_path(path, "file")
    if error:
        return error
    return _guard(lambda: bridge.call("import_style", path))


@mcp.tool()
@_text_args("name", "directory")
def export_style(name: str, directory: str) -> dict[str, Any]:
    """Export a saved style to a .dtstyle file in `directory` (to share or back up)."""
    name = _validated_name(name)
    if name is None:
        return {"ok": False, "error": "bad_name", "message": "name must contain 1 to 255 characters"}
    directory, error = _local_path(directory, "dir")
    if error:
        return error
    return _guard(lambda: bridge.call("export_style", name, directory))


@mcp.tool()
@_text_args("name")
def delete_style(name: str) -> dict[str, Any]:
    """Delete a saved style by name."""
    name = _validated_name(name)
    if name is None:
        return {"ok": False, "error": "bad_name", "message": "name must contain 1 to 255 characters"}
    return _guard(lambda: bridge.call("delete_style", name))


@mcp.tool()
@_text_args("from_query", "from_folder")
def copy_edit(from_query: str = "", all_selected: bool = False, from_image_id: int | None = None,
              from_folder: str = "") -> dict[str, Any]:
    """Copy the full edit from one photo onto the current photo (or the whole selection).

    Refused (`has_local_edits`) when the source edit has drawn masks or extra module instances:
    this copy cannot carry them. Use `copy_modules` for such edits.

    from_query: a filename substring of the photo whose edit you want to copy.
    If more than one library photo matches, nothing is changed and the error lists the
    `candidates` (id, filename, folder, version); repeat the call with `from_image_id` (exact) or
    `from_folder` (folder-path substring) to say which one.
    """
    if from_image_id is not None:
        error = _bad_int(from_image_id, "from_image_id", 1, 2**31 - 1)
        if error:
            return error
    elif not from_query.strip():
        return {"ok": False, "error": "bad_query", "message": "query must not be empty (or pass from_image_id)"}
    local = _local_edit_modules(from_query, from_image_id, from_folder)
    if local:
        return {"ok": False, "error": "has_local_edits",
                "message": "the source edit uses drawn masks or extra module instances (" + ", ".join(local)
                           + "), which this whole-edit copy cannot carry: the masks would be dropped and the "
                             "masked modules applied to the whole picture",
                "hint": "Use copy_modules with the module names from get_edit instead; it copies masks and "
                        "instances correctly.", "modules": local}
    return _guard(lambda: bridge.call("copy_edit", from_query, all_selected,
                                      *_trim_none(from_image_id, from_folder or None)))


def _local_edit_modules(from_query: str, from_image_id: int | None, from_folder: str) -> list[str]:
    """Selectors of the source photo's enabled modules that have a drawn mask or are extra instances.
    `copy_edit` goes through a darktable style, which drops drawn masks and doubles up instances
    (measured: a masked exposure arrived twice, unmasked). Empty when the source cannot be read, so
    the plain copy still works without sidecars."""
    try:
        info = bridge.call("edit_source", *_trim_none(from_query or None, from_image_id, from_folder or None),
                           timeout=90)
        if not isinstance(info, dict) or "error" in info:
            return []
        path = Path(str(info.get("sidecar", "")))
        if not path.is_file():
            return []
        described = history.describe_edit(masks.Sidecar.parse(path.read_text(encoding="utf-8")))
        return [str(m.get("selector") or m.get("module")) for m in described.get("modules", [])
                if m.get("enabled") and (m.get("drawn_mask") or m.get("instance"))]
    except Exception:  # noqa: BLE001 - a failed check must not block the copy
        return []


# ---- copying parts of an edit (history.py) ----

def _lua_failure(reply: Any) -> dict[str, Any] | None:
    """A tool-level failure for a Lua helper's reply that is an error (or not a table), else None."""
    if not isinstance(reply, dict):
        return {"ok": False, "error": "darktable_error", "message": "unexpected reply from darktable"}
    if "error" in reply:
        return _guard(lambda: reply)
    return None


def _load_sidecar(info: dict[str, Any], who: str) -> masks.Sidecar:
    """Read and parse the sidecar darktable reported for a photo (`MaskError` when unusable)."""
    path = Path(str(info.get("sidecar", "")))
    if not path.is_file():
        raise masks.MaskError(
            "no_sidecar", f"no XMP sidecar found for {who} at {path}",
            hint="Edits are read through sidecars. In darktable preferences > storage, set 'write sidecar file "
                 "for each image' to 'on import' or 'after edit'.")
    try:
        return masks.Sidecar.parse(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise masks.MaskError("bad_sidecar", f"cannot read the sidecar of {who}: {exc}") from exc
    except masks.MaskError as exc:
        raise masks.MaskError(exc.code, f"{who}: {exc}", exc.hint) from exc


def _photo_geometry(sidecar: masks.Sidecar, info: dict[str, Any]) -> masks.Geometry | None:
    """Size and orientation of a photo for comparisons; None when they cannot be worked out."""
    try:
        exif = masks.read_exif_orientation(Path(str(info.get("path", ""))) / str(info.get("filename", "")))
        return sidecar.geometry(int(info["width"]), int(info["height"]), exif)
    except (masks.MaskError, KeyError, TypeError, ValueError):
        return None


def _photo_kind(info: dict[str, Any]) -> tuple[bool, int, int]:
    return bool(info.get("is_raw")), int(info.get("width") or 0), int(info.get("height") or 0)


@mcp.tool()
def get_edit(image_id: int | None = None) -> dict[str, Any]:
    """Describe what a photo's edit consists of: the modules in its active history. Read-only.

    Without `image_id` it describes the photo open in the darkroom (its live edit is saved first);
    with `image_id` (from `search_images`, `list_collection`, ...) any library photo, which needs its
    XMP sidecar on disk. Use it to see what an edit contains before `copy_modules` copies part of it,
    or to answer "what did I do to this photo?".

    Returns `history_end` (steps in effect), `history_length` and `undone_steps`, and one row per
    module instance in stack order: `module` (darktable's internal name), `name` (the friendly name
    other tools accept, when there is one), `instance` (0 = the base, 1+ = extra instances, each
    its own row, with its `label`) and `selector` (`exposure` or `exposure:1`, what `copy_modules`
    takes to copy that instance alone), `enabled`, `drawn_mask` and
    `parametric_mask` (the module is limited to shapes / to a luminance, hue or chroma range;
    `null` when unreadable), `automatic` (darktable applied it by itself, e.g. the scene-referred
    defaults; `preset` names which) and `technical` (pipeline plumbing such as input/output colour
    profile or raw preparation, which `copy_modules` refuses by default). Retouch rows carry
    `spots`. A module with `automatic: false` and `technical: false` is the part worth copying.
    """
    if image_id is not None:
        error = _bad_int(image_id, "image_id", 1, 2**31 - 1)
        if error:
            return error
    try:
        info = (bridge.call("edit_source", None, image_id, timeout=90) if image_id is not None
                else bridge.call("sidecar_info", timeout=90))
        failure = _lua_failure(info)
        if failure:
            return failure
        described = history.describe_edit(_load_sidecar(info, str(info.get("filename", "the photo"))))
        return {"ok": True, "result": {"image": info.get("filename"), "image_id": info.get("id"), **described}}
    except masks.MaskError as exc:
        return _mask_error(exc)
    except Exception as exc:  # noqa: BLE001 - tools must never raise; report instead
        return _error_payload(exc)


@mcp.tool()
@_text_args("from_query", "from_folder")
def copy_modules(from_query: str = "", modules: list[str] | None = None, all_selected: bool = False,
                 include_masks: bool = True, from_image_id: int | None = None, from_folder: str = "",
                 allow_technical: bool = False) -> dict[str, Any]:
    """Copy only the named modules of one photo's edit onto the photo open in the darkroom, or
    onto every photo in the lighttable selection, leaving all other modules of the target alone
    ("copy the colour grade but not the crop or retouch"). `copy_edit` copies everything instead.

    from_query / from_image_id / from_folder: the photo to copy from, resolved exactly as for
    `copy_edit` (several matches: nothing is changed and `candidates` are listed).
    modules: friendly names (`exposure`, `color_balance`, `filmic`, ...) or darktable internal names
    (`colorbalancergb`, `retouch`, `crop`, ...); `get_edit` lists what the source has.
    Module instances: a bare name (`exposure`) copies the module's base instance and all its ENABLED
    extra instances (switched-off extras are left behind). The base instance replaces the target's
    base instance, as for any module. Each extra instance is ADDED to the target as a new instance:
    it keeps its number if the target has no instance with that number, else it gets the next free
    one (`source_instance` in the result says what it was); the target's own extra instances are never
    overwritten, so copying the same bare name twice adds the instances twice. `name:N`
    (`exposure:1`) copies exactly that one instance (`exposure:0` = the base only) and REPLACES the
    target's instance N, creating it when the target has none; use it to refresh instances. The
    instances are placed in the target's module order next to the module's other instances, with
    their masks. A target with its own order of modules other than darktable 5.x's built-in one
    is refused (`unsupported_order`), as is a `name:N` copy onto a target without settings for the
    base instance of that module (`target_needs_base`), and more than 9 instances (`too_many_instances`).
    all_selected: false = the photo open in the darkroom; true = every selected photo (except the
    source). All targets are checked first and nothing is applied if any one is refused; the result
    has one entry per photo in `results`.

    Each module's latest active settings, including its blend settings, become a new history entry on
    the target (like darktable's paste in append mode); an entry for a module the target already has
    supersedes it. Undo works as usual for the darkroom photo.

    Masks: drawn shapes a copied module uses come along. Ids are renumbered when they would collide
    with ids already on the target (`shape_ids_renumbered`); the target's own shapes are kept.
    `include_masks=false` copies the module without its drawn mask (a parametric mask stays);
    `retouch` is refused then, since its spots are its whole point. Shapes are stored in the
    unprocessed image's coordinates, so they land in the same place on a same-size, same-orientation
    frame (a burst); if the photos differ in size or orientation a warning says so and nothing is
    remapped, so check with `get_preview`. Modules that use another module's raster mask are refused.

    Refused without `allow_technical=true`: `rawprepare`, `demosaic`, `colorin`, `colorout`, `gamma`,
    `finalscale` -- plumbing tied to one file's sensor and profiles. Even with it they are only
    copied between photos of the same kind (raw or not) and pixel size. Geometry modules (`flip`,
    `crop`, `ashift`, `lens`, `liquify`, ...) are allowed when you name them; they are tied to the
    frame, so differing photos produce a warning.

    The source is read from its XMP sidecar (a source open in the darkroom is saved first), the
    result goes in through darktable's own sidecar import, and the target's sidecar is rewritten.
    """
    if from_image_id is not None:
        error = _bad_int(from_image_id, "from_image_id", 1, 2**31 - 1)
        if error:
            return error
    elif not from_query.strip():
        return {"ok": False, "error": "bad_query", "message": "query must not be empty (or pass from_image_id)"}
    if not isinstance(modules, list) or not 1 <= len(modules) <= 40:
        return {"ok": False, "error": "bad_modules", "message": "modules must be a list of 1 to 40 module names"}
    operations: list[str] = []
    for module in modules:
        name, colon, number = module.partition(":") if isinstance(module, str) else (module, "", "")
        operation, error = _operation(name)
        if error:
            return error
        if colon:
            if not number.strip().isdigit() or int(number) > masks.MAX_INSTANCE:
                return {"ok": False, "error": "bad_instance", "message": f"'{module}': after the colon give an "
                        f"instance number from 0 to {masks.MAX_INSTANCE} (0 = the base instance), e.g. 'exposure:1'"}
            operation = f"{operation}:{int(number)}"
        if operation not in operations:
            operations.append(operation)
    for name, value in (("all_selected", all_selected), ("include_masks", include_masks),
                        ("allow_technical", allow_technical)):
        if not isinstance(value, bool):
            return {"ok": False, "error": "bad_flag", "message": f"{name} must be a boolean"}
    try:
        info = bridge.call("edit_source", *_trim_none(from_query or None, from_image_id, from_folder or None),
                           timeout=90)
        failure = _lua_failure(info)
        if failure:
            return failure
        source_name = str(info.get("filename", "the source photo"))
        source = _load_sidecar(info, f"source photo {source_name}")
        history.select_items(source, operations, allow_technical)   # refuse early, before touching a target
        source_geometry = _photo_geometry(source, info)

        def merge(target: masks.Sidecar, target_info: dict[str, Any], geometry: masks.Geometry | None
                  ) -> dict[str, Any]:
            if target_info.get("id") == info.get("id"):
                raise masks.MaskError("same_photo", "the source and the target are the same photo",
                                      hint="Open or select a different photo to copy onto.")
            history.check_technical_fit(operations, allow_technical, _photo_kind(info), _photo_kind(target_info))
            result = history.copy_modules(
                source, target, operations, include_masks=include_masks, allow_technical=allow_technical,
                source_geometry=source_geometry, target_geometry=geometry or _photo_geometry(target, target_info))
            result["source"] = source_name
            return result

        if not all_selected:
            return _sidecar_edit(lambda sidecar, geometry, target_info: merge(sidecar, target_info, geometry),
                                 with_info=True)
        return _copy_modules_to_selection(info, merge)
    except masks.MaskError as exc:
        return _mask_error(exc)
    except Exception as exc:  # noqa: BLE001 - tools must never raise; report instead
        return _error_payload(exc)


def _copy_modules_to_selection(source_info: dict[str, Any], merge) -> dict[str, Any]:
    """Build every selected photo's new edit first, then apply them; report each photo."""
    reply = bridge.call("selected_edit_targets", timeout=90)
    failure = _lua_failure(reply)
    if failure:
        return failure
    prepared: list[tuple[dict[str, Any], masks.Sidecar, dict[str, Any]]] = []
    results: list[dict[str, Any]] = []
    for target_info in reply.get("images", []):
        name = str(target_info.get("filename"))
        if target_info.get("id") == source_info.get("id"):
            results.append({"image": name, "id": target_info.get("id"), "ok": True, "skipped": "this is the source"})
            continue
        try:
            sidecar = _load_sidecar(target_info, name)
            prepared.append((target_info, sidecar, merge(sidecar, target_info, _photo_geometry(sidecar, target_info))))
        except masks.MaskError as exc:
            payload = _mask_error(exc)
            payload.update(message=f"{name}: {exc}", image=name, id=target_info.get("id"), results=results,
                           nothing_applied=True)
            return payload
    if not prepared:
        return {"ok": False, "error": "no_target", "message": "the selection contains only the source photo"}
    for target_info, sidecar, report in prepared:
        row: dict[str, Any] = {"image": target_info.get("filename"), "id": target_info.get("id"), **report}
        fd, tmp = tempfile.mkstemp(suffix=".xmp", prefix="dtmcp_copy_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(sidecar.to_text())
            applied = bridge.call("apply_sidecar_to", target_info.get("id"), Path(tmp).as_posix(), timeout=90)
        except Exception as exc:  # noqa: BLE001 - one failing photo must not hide the others
            applied = {"error": str(exc)}
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        row["ok"] = not (isinstance(applied, dict) and applied.get("error"))
        if not row["ok"]:
            row["error"] = applied["error"]
        results.append(row)
    failed = [row for row in results if not row["ok"]]
    applied = [row for row in results if row["ok"] and "skipped" not in row]
    summary = {"source": source_info.get("filename"), "applied": len(applied), "failed": len(failed),
               "results": results}
    if failed:
        return {"ok": False, "error": "partial_apply", "message": f"{len(failed)} of {len(results)} photos could "
                "not be updated; the others were", "result": summary}
    return {"ok": True, "result": summary}


@mcp.tool()
@_text_args("name")
def create_style_from_current(name: str, description: str = "") -> dict[str, Any]:
    """Save the current photo's edit as a reusable named style.

    A style carries module settings only. Drawn masks and extra module instances do not survive it:
    applied to another photo, a masked module acts on the whole picture and an instance can arrive
    doubled. When the current edit has any, the style is still saved and the reply lists them under
    `not_carried` with a `warning`; use `copy_modules` to copy such an edit instead."""
    name = _validated_name(name)
    if name is None:
        return {"ok": False, "error": "bad_name", "message": "name must contain 1 to 255 characters"}
    error = _bad_text(description, "description")
    if error:
        return error
    reply = _guard(lambda: bridge.call("create_style_from_current", name, description))
    if reply.get("ok"):
        local = _current_local_edit_modules()
        if local:
            reply["not_carried"] = local
            reply["warning"] = ("this edit uses drawn masks or extra module instances (" + ", ".join(local)
                                + "); a style cannot carry them, so applying it elsewhere changes the whole "
                                  "picture with those modules. Use copy_modules to copy this edit with its masks.")
    return reply


def _current_local_edit_modules() -> list[str]:
    """Selectors of the open photo's enabled modules with a drawn mask or an instance number above 0;
    empty when the edit cannot be read (the check must never fail the caller)."""
    try:
        info = bridge.call("sidecar_info", timeout=90)
        if not isinstance(info, dict) or "error" in info:
            return []
        path = Path(str(info.get("sidecar", "")))
        if not path.is_file():
            return []
        described = history.describe_edit(masks.Sidecar.parse(path.read_text(encoding="utf-8")))
        return [str(m.get("selector") or m.get("module")) for m in described.get("modules", [])
                if m.get("enabled") and (m.get("drawn_mask") or m.get("instance"))]
    except Exception:  # noqa: BLE001
        return []


@mcp.tool()
def get_preview(max_size: int = 1024, grid: bool = False, region: list[float] | None = None,
                show_masks: bool = False) -> Image:
    """Render the current darkroom edit to an image so you can SEE the result.

    Returns a JPEG of the photo with all current edits applied (long edge capped at `max_size`).
    Call this after making changes to check how the photo looks, then decide what to adjust next.
    Raises with a clear message if darktable is not running or no photo is open.

    Aids for placing masks and retouch spots (`add_mask`, `retouch`), which take positions as
    fractions of the full photo (x 0 = left, 1 = right; y 0 = top, 1 = bottom):
    - `grid=true` draws lines every 0.1 with labels (0.1 ... 0.9) along the top edge (x) and the
      left edge (y). Read a position off the grid instead of guessing it.
    - `region=[x0, y0, x1, y1]` returns only that part of the photo (fractions of the full photo,
      each side at least 0.02), enlarged to about `max_size` on its long edge (up to the 4096
      render limit). Use it to find small defects (dust, blemishes) and to place small shapes.
      With `grid=true` the labels stay in FULL-photo coordinates (finer lines, e.g. every 0.05,
      0.02 or 0.01, the smaller the region), so what you read there can be passed straight to
      `add_mask`/`retouch`.
    - `show_masks=true` outlines the existing drawn masks and retouch spots, each labelled with
      its module name; heal/clone spots also get a cross at the source with a line to the spot,
      and gradients an arrow pointing the way the mask fades out. Use it to verify placement.
    Bad arguments raise an error that says what to fix.
    """
    if _bad_int(max_size, "max_size", 64, 4096, clamp=True):
        raise ValueError("max_size must be an integer")
    max_size = max(64, min(max_size, 4096))  # keep previews sane and fast
    if not isinstance(grid, bool) or not isinstance(show_masks, bool):
        raise ValueError("grid and show_masks must be true or false")
    box = overlay.validate_region(region) if region is not None else None
    if box is None and not grid and not show_masks:
        return Image(data=_render_preview(max_size), format="jpeg")
    modules = _preview_masks() if show_masks else []
    return Image(data=_annotated_preview(max_size, grid, box, modules), format="jpeg")


@mcp.tool()
def measure_photo(points: list[list[float]] | None = None,
                  regions: list[list[float]] | None = None,
                  as_seen_by: str = "", instance: int = 0) -> dict[str, Any]:
    """Measure the open photo's current edit in numbers: how bright it is, what is clipped, and the
    brightness and colour at chosen places. Use it to decide and to verify instead of judging a
    small preview by eye, and to get exact values for `add_parametric_mask`.

    Always returned, for the whole picture (`overall`):
    - `luminance`: mean and percentiles p1..p99 on the 0-100 scale (0 black, ~46 mid grey, 100 white);
      p50 is the median, p1 / p99 the darkest / brightest tones present.
    - `histogram_pct`: share of the picture in each tenth of that scale (10 numbers, dark to bright).
    - `clipped_highlights_pct` / `clipped_shadows_pct`: share of pixels blown to white in at least one
      channel / crushed to black.
    - `average_colour`, and `assessment`: plain findings such as "highlights are clipped in 3.1% of the
      picture" or "dark overall" (empty when nothing stands out).
    points: [[x, y], ...] (preview fractions, as for `add_mask`; up to 30). Each returns the `rgb`
    there (average of a small patch) with its `luminance` (0-100), `hue` (colour-wheel degrees; null
    for a neutral grey) and `chroma` (0-100).
    regions: [[x0, y0, x1, y1], ...] (up to 12). Each returns luminance mean / p5 / p50 / p95, clipping,
    the average colour, and `hue_range` (low, high: where about 90% of its coloured pixels sit).

    luminance, hue and chroma are in the units `add_parametric_mask` takes: to select "tones like this
    sky", measure a region on it and pass its p5..p95 as the luminance range, or its `hue_range`
    low..high as the hue range.

    as_seen_by: a module name ("exposure", "color balance rgb", ...; `instance` picks one of several).
    By default the numbers describe the FINISHED picture. A parametric mask looks at its module's
    INPUT instead, and on a raw photo the two differ a lot: the tone mapper (sigmoid, filmic, agx)
    and the base exposure run later, so highlights that read 84 in the finished picture were 74
    where exposure saw them (and colour strength differed more: thresholds taken from the finished
    picture picked the wrong pixels on a quarter of a test raw, against 5% with `as_seen_by`). With
    `as_seen_by` the photo is rendered with that module and everything after it switched off
    (framing kept; the live edit is not touched), so every number is what that module's mask
    compares against. Use it whenever the reading is for `add_parametric_mask` on a raw photo or
    under a strong grade; it takes a few seconds longer and needs darktable-cli. The result then
    carries `as_seen_by` (with the modules `switched_off`) and no `assessment`. On an unedited
    JPEG both views are the same.
    Typical uses: before/after numbers for an exposure change, checking that highlights are not
    clipped before export, comparing a face's brightness across photos of a set.
    """
    import io
    from PIL import Image as PILImage

    from . import measure

    try:
        spots = measure.validate_points(points)
        boxes = measure.validate_regions(regions)
    except ValueError as exc:
        return {"ok": False, "error": "bad_request", "message": str(exc)}
    if not isinstance(as_seen_by, str):
        return {"ok": False, "error": "bad_request", "message": "as_seen_by must be a module name"}
    operation = None
    if as_seen_by.strip():
        operation, error = _operation(as_seen_by)
        error = error or _bad_instance(instance)
        if error:
            return error
    try:
        if operation:
            image, view = _render_input_view(operation, instance)
        else:
            image, view = PILImage.open(io.BytesIO(_render_preview(1024))), None
        result = measure.measure(image, spots, boxes)
        if view is not None:
            del result["assessment"]   # "dark overall" would describe a working stage, not the photo
            result["as_seen_by"] = view
        result["measured_at"] = {"width": image.width, "height": image.height}
        return {"ok": True, "result": result}
    except masks.MaskError as exc:
        return _mask_error(exc)
    except Exception as exc:  # noqa: BLE001 - tools must never raise; report instead
        return _error_payload(exc)


@mcp.tool()
def show_effect(module: str, instance: int = 0, max_size: int = 1024) -> list:
    """See WHERE one module changes the photo and how much: the real footprint of its masks.

    Renders the open photo twice with darktable-cli, once as it is and once with that module
    switched off (the live edit is not touched), and compares the two. Unlike
    `get_preview(show_masks=true)`, which only outlines drawn shapes, this shows the final result
    of everything that limits the module: drawn shapes, tone and colour (parametric) masks, their
    combination, feathering, blur, opacity. Use it after `add_mask` / `add_parametric_mask` /
    `set_blend` to check that the module acts on the intended area and nowhere else.

    Returns two things:
    - numbers: `changed_pct` (share of the picture visibly changed), `strongly_changed_pct` (changed
      by at least half of the largest change), `largest_change` and `average_change` (0-100, where
      100 is black to white), `brightness_shift` of the changed part (positive = brighter), `area`
      ([x0, y0, x1, y1] box around every changed pixel, in preview fractions), `where` (how the
      change is spread over a 3x3 grid of the picture) and sometimes a plain `finding` such as
      "the whole picture is changed".
    - a picture: the photo in grey with the changed parts tinted yellow, the stronger the change
      the more yellow (scaled so the largest change is full yellow).
    A module with a mask but a setting that does nothing (exposure 0) shows no change: give it its
    effect first. Pixels the module cannot visibly change (pure black under an exposure change)
    stay grey even inside the mask. Reading it: yellow spilling outside the subject = tighten the mask (`edit_mask`,
    a narrower range, `mask_contrast`); patchy yellow inside it = widen the range or add
    `mask_feather`. `module` and `instance` as for `add_mask`. Takes about ten seconds.
    """
    import io
    import json
    from concurrent.futures import ThreadPoolExecutor

    from . import effect

    operation, error = _operation(module)
    error = error or _bad_instance(instance)
    if error:
        raise ValueError(error["message"])
    if _bad_int(max_size, "max_size", 64, 2048, clamp=True):
        raise ValueError("max_size must be an integer")
    max_size = max(64, min(max_size, 2048))
    info = bridge.call("sidecar_info", timeout=90)
    if not isinstance(info, dict) or info.get("error"):
        raise RuntimeError(info.get("error") if isinstance(info, dict) else "unexpected reply from darktable")
    try:
        sidecar = _load_sidecar(info, str(info.get("filename", "the photo")))
        current = sidecar.to_text()
        masks.without_module(sidecar, operation, instance)
    except masks.MaskError as exc:
        raise ValueError(f"{exc}{(' ' + exc.hint) if exc.hint else ''}") from exc
    folder = tempfile.mkdtemp(prefix="dtmcp_effect_")
    try:
        paths = []
        for name, text in (("with.xmp", current), ("without.xmp", sidecar.to_text())):
            paths.append(Path(folder) / name)
            paths[-1].write_text(text, encoding="utf-8")
        with ThreadPoolExecutor(max_workers=2) as pool:
            with_module, without = pool.map(
                lambda path: _render_headless_image(info, max_size, path, what="the comparison"), paths)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    label = f"{operation}{f' {instance}' if instance else ''}: yellow = changed by this module"
    picture, stats = effect.effect_map(with_module, without, label)
    stats = {"module": operation, "instance": instance, "image": info.get("filename"), **stats}
    out = io.BytesIO()
    picture.save(out, format="JPEG", quality=90)
    return [json.dumps(stats), Image(data=out.getvalue(), format="jpeg")]


def _render_input_view(operation: str, instance: int):
    """The open photo as `operation` receives it, rendered headlessly from a changed copy of its
    sidecar, and a description of that view. The live edit and its sidecar are left alone."""
    info = bridge.call("sidecar_info", timeout=90)
    if not isinstance(info, dict) or info.get("error"):
        raise RuntimeError(info.get("error") if isinstance(info, dict) else "unexpected reply from darktable")
    sidecar = _load_sidecar(info, str(info.get("filename", "the photo")))
    view = masks.input_view(sidecar, operation, instance)
    fd, tmp = tempfile.mkstemp(suffix=".xmp", prefix="dtmcp_view_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(sidecar.to_text())
        image = _render_headless_image(info, 1024, Path(tmp), what="the module's input")
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    return image, {"module": operation, "instance": instance, **view}


def _render_preview(size: int) -> bytes:
    """Ask darktable for a JPEG of the current edit, `size` px on the long edge."""
    fd, tmp = tempfile.mkstemp(suffix=".jpg", prefix="dtmcp_preview_")
    os.close(fd)
    try:
        result = bridge.call("export_preview", Path(tmp).as_posix(), size, timeout=90)
        if isinstance(result, dict) and result.get("error"):
            raise RuntimeError(f"could not render preview: {result['error']}")
        data = Path(tmp).read_bytes()
        if not data:
            raise RuntimeError("preview render produced no image data")
        return data
    except DarktableError as exc:
        # get_preview must return an Image; turn bridge errors into a clear raised message.
        hint = getattr(exc, "hint", "")
        raise RuntimeError(f"{exc}{(' — ' + hint) if hint else ''}") from exc
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _preview_masks() -> list[dict[str, Any]]:
    """The drawn masks and retouch spots of the open photo, as `masks.list_masks` reports them."""
    reply = _sidecar_edit(masks.list_masks, write=False)
    if reply.get("ok"):
        return reply["result"].get("modules", [])
    if reply.get("error") == "bad_sidecar" and "no darktable edit history" in str(reply.get("message")):
        return []  # an unedited photo has no masks
    hint = f" — {reply['hint']}" if reply.get("hint") else ""
    raise RuntimeError(f"could not read the drawn masks for show_masks: {reply.get('message')}{hint}")


def _annotated_preview(max_size: int, grid: bool, box: overlay.Region | None,
                       modules: list[dict[str, Any]]) -> bytes:
    import io
    from PIL import Image as PILImage

    region = box or overlay.FULL
    size = overlay.render_size_for(region, max_size) if box else max_size
    picture = PILImage.open(io.BytesIO(_render_preview(size)))
    picture.load()
    if box:
        wanted = overlay.corrected_render_size(region, max_size, *picture.size)
        if wanted > max(picture.size) * 1.1 and max(picture.size) >= size * 0.95:
            picture = PILImage.open(io.BytesIO(_render_preview(wanted)))  # aspect needed more pixels
            picture.load()
        picture = overlay.crop_region(picture, region, max_size)
    picture = picture.convert("RGB")
    if grid:
        picture = overlay.draw_grid(picture, region)
    if modules:
        picture = overlay.draw_masks(picture, modules, region)
    out = io.BytesIO()
    picture.save(out, format="JPEG", quality=90)
    return out.getvalue()


# -- before/after comparison and checkpoints ------------------------------

_CHECKPOINTS = compare.CheckpointStore()
_AGAINST = ("original", "checkpoint")
MAX_COMPARE_SIZE = 2048


def _open_photo() -> dict[str, Any]:
    """The photo open in the darkroom (id, path, filename, ...); raises RuntimeError if none."""
    try:
        reply = bridge.call("get_current_image")
    except DarktableError as exc:
        hint = getattr(exc, "hint", "")
        raise RuntimeError(f"{exc}{(' — ' + hint) if hint else ''}") from exc
    image = reply.get("image") if isinstance(reply, dict) else None
    if not isinstance(image, dict) or reply.get("error"):
        raise RuntimeError("no photo is open in the darkroom; call open_in_darkroom first")
    return image


def _render_headless_image(photo: dict[str, Any], size: int, xmp: Path | None, what: str = "the before image"):
    """Render the photo's file with darktable-cli in its own private config and an in-memory
    library, so the live session, its library and its sidecar are never touched. `xmp` is the
    edit to apply; None renders the file with no edit at all (darktable's default rendering)."""
    from PIL import Image as PILImage
    from . import headless

    source = Path(str(photo.get("path") or "")) / str(photo.get("filename") or "")
    # a folder of its own: darktable-cli does not overwrite an existing output file (it writes a
    # "_01" copy next to it instead), so the output name must be free
    folder = tempfile.mkdtemp(prefix="dtmcp_before_")
    tmp = os.path.join(folder, "before.jpg")
    try:
        if xmp is None:
            # darktable-cli applies the sidecar lying next to the photo (the live edit!) unless it
            # is given an XMP of its own, and an XMP with an empty history gives the plain default
            xmp = Path(folder) / "blank.xmp"
            xmp.write_text(compare.BLANK_XMP, encoding="utf-8")
        # quality 88 is what the live preview export uses (dtmcp.lua _export_preview), so both
        # halves carry the same JPEG noise and differ only where the edit does
        headless.render(source, tmp, xmp=xmp, max_size=size, quality=88, timeout=180)
        picture = PILImage.open(tmp)
        picture.load()
        return picture
    except FileNotFoundError as exc:
        raise RuntimeError(f"cannot render {what}: {exc}") from exc
    except headless.RenderError as exc:
        raise RuntimeError(f"darktable-cli failed to render {what}: {exc} {exc.output}".strip()) from exc
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@mcp.tool()
def compare_preview(against: str = "original", max_size: int = 1024, layout: str = "side_by_side",
                    region: list[float] | None = None, checkpoint: str = "") -> Image:
    """See "before" and "after" in ONE image: the reference on the left, the current edit on the
    right, each under a label ("BEFORE ..." / "AFTER ..."). Use it to judge whether an edit helped.

    `against` chooses the "before":
    - "original": the photo with no edits at all, as darktable renders it by default. It is rendered
      by a separate darktable-cli process, so your live edit, the open photo and the library are
      not touched. Needs darktable-cli (set DARKTABLE_BIN_DIR if it is not on PATH). Tone and
      colour match what darktable shows; fine detail can differ slightly from the live render.
    - "checkpoint": the state saved by `mark_checkpoint` (the one called `checkpoint`, or the most
      recent when that is empty).
    `max_size` is the long edge of EACH half (64-2048, default 1024), so the image is about twice
    as wide (or, for layout="stacked", twice as tall). `layout`: "side_by_side" or "stacked"
    (before above after; better for wide panoramas). `region=[x0, y0, x1, y1]` (fractions of the
    photo, each side at least 0.02) zooms both halves into the same area, as in `get_preview`; if
    the edit crops the photo, the fractions apply to each half's own framing.
    Rendering the "after" briefly steps out of the darkroom, like `get_preview`. Raises a clear
    error if darktable is not running, no photo is open or there is nothing to compare against.
    """
    import io
    from PIL import Image as PILImage

    if _bad_int(max_size, "max_size", 64, MAX_COMPARE_SIZE, clamp=True):
        raise ValueError("max_size must be an integer")
    max_size = max(64, min(max_size, MAX_COMPARE_SIZE))
    if against not in _AGAINST:
        raise ValueError(f"against must be one of: {', '.join(_AGAINST)}")
    if layout not in compare.LAYOUTS:
        raise ValueError(f"layout must be one of: {', '.join(compare.LAYOUTS)}")
    box = overlay.validate_region(region) if region is not None else None
    try:
        wanted = compare.clean_name(checkpoint)
    except compare.CheckpointError as exc:
        raise ValueError(str(exc)) from exc

    photo = _open_photo()
    xmp = None
    before_label = "BEFORE: original (no edits)"
    if against == "checkpoint":
        try:
            entry = _CHECKPOINTS.find(int(photo.get("id") or 0), wanted)
        except compare.CheckpointError as exc:
            raise RuntimeError(str(exc)) from exc
        if not entry.path.is_file():
            raise RuntimeError(f"checkpoint {entry.name!r} is no longer on disk; mark it again")
        xmp, before_label = entry.path, f"BEFORE: checkpoint '{entry.name}'"

    region_box = box or overlay.FULL
    size = overlay.render_size_for(region_box, max_size) if box else max_size
    after = PILImage.open(io.BytesIO(_render_preview(size)))
    after.load()
    if box:
        better = overlay.corrected_render_size(region_box, max_size, *after.size)
        if better > max(after.size) * 1.1 and max(after.size) >= size * 0.95:
            size = better
            after = PILImage.open(io.BytesIO(_render_preview(size)))  # the aspect needed more pixels
            after.load()
    before = _render_headless_image(photo, size, xmp)
    if box:
        before, after = (overlay.crop_region(picture, region_box, max_size) for picture in (before, after))
    image = compare.compose(before, after, before_label, "AFTER: current edit", layout)
    out = io.BytesIO()
    # a higher quality and full-resolution colour than get_preview: this is a second JPEG
    # generation, and chroma smearing around saturated edges would read as a difference
    image.convert("RGB").save(out, format="JPEG", quality=95, subsampling=0)
    return Image(data=out.getvalue(), format="jpeg")


def _checkpoint_list(image_id: int) -> list[dict[str, Any]]:
    return [entry.summary() for entry in _CHECKPOINTS.list(image_id)]


@mcp.tool()
def mark_checkpoint(name: str = "") -> dict[str, Any]:
    """Save the current edit of the open photo so you can try something and come back to it.

    Give it a short `name` ("before masks", "warm"), or leave it empty for "checkpoint N". Marking
    a name that exists replaces it. The last 10 checkpoints per photo are kept (the oldest is dropped
    first) until this server stops. Returns the photo's checkpoints, oldest first. Use
    `restore_checkpoint` to go back and `compare_preview(against="checkpoint")` to see the
    difference. Like `get_preview`, this briefly steps out of the darkroom to save the edit.
    Checkpoints are the way back: darktable's own undo is cleared whenever the darkroom is left
    (every `get_preview`, `add_mask` and similar call), so there is no step-by-step undo.
    """
    try:
        name = compare.clean_name(name)
    except compare.CheckpointError as exc:
        return {"ok": False, "error": "bad_name", "message": str(exc)}
    try:
        info = bridge.call("sidecar_info", timeout=90)
        if not isinstance(info, dict) or info.get("error"):
            message = info.get("error") if isinstance(info, dict) else "unexpected reply from darktable"
            return {"ok": False, "error": "darktable_error", "message": message}
        sidecar_path = Path(str(info.get("sidecar", "")))
        if not sidecar_path.is_file():
            return {"ok": False, "error": "no_sidecar", "message": f"no XMP sidecar found at {sidecar_path}",
                    "hint": "Checkpoints are saved through the sidecar. In darktable preferences > storage, set "
                            "'write sidecar file for each image' to 'on import' or 'after edit'."}
        image_id = int(info.get("id") or 0)
        entry = _CHECKPOINTS.save(image_id, name, sidecar_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - tools must never raise; report instead
        return _error_payload(exc)
    return {"ok": True, "result": {"saved": entry.name, "image": info.get("filename"),
                                   "checkpoints": _checkpoint_list(image_id)}}


@mcp.tool()
def restore_checkpoint(name: str = "") -> dict[str, Any]:
    """Put the open photo's edit back to a checkpoint saved with `mark_checkpoint`.

    `name` picks the checkpoint; empty restores the most recent one. The photo's whole edit is
    replaced by the saved one (one undoable step in darktable) and the checkpoint stays available,
    so you can restore it again after more experiments. Edits made since are lost, so mark a new
    checkpoint first if you may want them back. Rating, labels, tags and metadata text are not
    part of the edit and stay as they are now. Call `get_preview` afterwards to see the result.
    """
    try:
        name = compare.clean_name(name)
        photo = _open_photo()
        entry = _CHECKPOINTS.find(int(photo.get("id") or 0), name)
        if not entry.path.is_file():
            return {"ok": False, "error": "checkpoint_missing",
                    "message": f"checkpoint {entry.name!r} is no longer on disk; it cannot be restored"}
        applied = bridge.call("restore_edit", entry.path.as_posix(), timeout=90)
        if isinstance(applied, dict) and applied.get("error"):
            return {"ok": False, "error": "darktable_error", "message": applied["error"]}
    except compare.CheckpointError as exc:
        return {"ok": False, "error": "bad_checkpoint", "message": str(exc)}
    except Exception as exc:  # noqa: BLE001 - tools must never raise; report instead
        return _error_payload(exc)
    return {"ok": True, "result": {"restored": entry.name, "image": photo.get("filename"),
                                   "checkpoints": _checkpoint_list(int(photo.get("id") or 0))}}


@mcp.tool()
def reset_current() -> dict[str, Any]:
    """Discard all edits on the current photo and start over."""
    return _guard(lambda: bridge.call("reset_current"))


# -- organizing: ratings, labels, tags, metadata ---------------------------

@mcp.tool()
def set_rating(rating: int, all_selected: bool = False) -> dict[str, Any]:
    """Set the star rating (-1 reject, 0 none, 1-5 stars) on the current photo.

    all_selected: if true, apply to every photo currently selected in the lighttable instead.
    """
    if _bad_int(rating, "rating", -1, 5):
        return {"ok": False, "error": "bad_rating", "message": "rating must be -1 to 5"}
    return _guard(lambda: bridge.call("set_rating", rating, all_selected))


@mcp.tool()
@_text_args("color")
def set_color_label(color: str, on: bool = True, all_selected: bool = False) -> dict[str, Any]:
    """Toggle a color label (red/yellow/green/blue/purple) on the current photo (or selection)."""
    if color.lower() not in controls.COLOR_LABELS:
        return {"ok": False, "error": "bad_color", "message": f"color must be one of {sorted(controls.COLOR_LABELS)}"}
    return _guard(lambda: bridge.call("set_color_label", color.lower(), on, all_selected))


@mcp.tool()
def get_labels() -> dict[str, Any]:
    """Get the current photo's star rating and color labels."""
    return _guard(lambda: bridge.call("get_labels"))


@mcp.tool()
@_text_args("tag")
def add_tag(tag: str, all_selected: bool = False) -> dict[str, Any]:
    """Attach a tag (keyword) to the current photo, creating the tag if needed.

    all_selected: if true, tag every photo currently selected in the lighttable instead.
    """
    tag = _validated_name(tag)
    if tag is None:
        return {"ok": False, "error": "bad_name", "message": "tag must contain 1 to 255 characters"}
    return _guard(lambda: bridge.call("add_tag", tag, all_selected))


@mcp.tool()
@_text_args("tag")
def remove_tag(tag: str, all_selected: bool = False) -> dict[str, Any]:
    """Detach a tag from the current photo (or the whole lighttable selection)."""
    tag = _validated_name(tag)
    if tag is None:
        return {"ok": False, "error": "bad_name", "message": "tag must contain 1 to 255 characters"}
    return _guard(lambda: bridge.call("remove_tag", tag, all_selected))


@mcp.tool()
def get_tags() -> dict[str, Any]:
    """List the tags attached to the current photo."""
    return _guard(lambda: bridge.call("get_tags"))


@mcp.tool()
@_text_args("field")
def set_metadata(field: str, value: str) -> dict[str, Any]:
    """Set a metadata field (title/creator/publisher/rights/description) on the current photo."""
    if field.lower() not in controls.METADATA_FIELDS:
        return {"ok": False, "error": "bad_field", "message": f"field must be one of {sorted(controls.METADATA_FIELDS)}"}
    error = _bad_text(value, "value")
    if error:
        return error
    return _guard(lambda: bridge.call("set_metadata", field.lower(), value))


@mcp.tool()
def get_metadata() -> dict[str, Any]:
    """Get the current photo's metadata (title/creator/...), EXIF (camera, lens, ISO, aperture,
    shutter, focal length, capture time), state (id, folder, raw?, size, edited?) and GPS location."""
    return _guard(lambda: bridge.call("get_metadata"))


@mcp.tool()
def set_location(latitude: float, longitude: float, elevation: float | None = None) -> dict[str, Any]:
    """Geotag the current photo with GPS latitude/longitude (and optional elevation in metres)."""
    values = (latitude, longitude) if elevation is None else (latitude, longitude, elevation)
    if (not all(isinstance(value, (int, float)) and not isinstance(value, bool) and controls.math.isfinite(value)
                for value in values)
            or not -90 <= latitude <= 90 or not -180 <= longitude <= 180):
        return {"ok": False, "error": "bad_location", "message": "location must use finite coordinates in valid ranges"}
    return _guard(lambda: bridge.call("set_location", latitude, longitude, elevation))


# -- browsing & library ----------------------------------------------------

@mcp.tool()
def list_collection(limit: int = 100) -> dict[str, Any]:
    """List the photos in darktable's current collection (the active lighttable filter), with ids.

    Change the collection with `set_collection`; use this to confirm what a batch tool with
    `all_selected=true` will see.
    """
    error = _bad_int(limit, "limit", 1, 1000, clamp=True)
    if error:
        return error
    limit = max(1, min(limit, 1000))
    return _guard(lambda: bridge.call("list_collection", limit))


@mcp.tool()
def get_selection() -> dict[str, Any]:
    """List the photos currently selected in the lighttable: `count`, and `images` with each photo's
    id, filename, folder and version (the first 200). Tools with `all_selected=true` act on these."""
    return _guard(lambda: bridge.call("get_selection"))


_SELECT_MODES = ("replace", "add", "remove", "clear")


def _clean_ids(image_ids: Any, most: int) -> tuple[list[int] | None, dict[str, Any] | None]:
    """A de-duplicated id list, or an error payload."""
    if (not isinstance(image_ids, list) or not 1 <= len(image_ids) <= most
            or any(_bad_int(i, "image_ids", 1, 2**31 - 1) for i in image_ids)):
        return None, {"ok": False, "error": "bad_image_ids",
                      "message": f"image_ids must be a list of 1 to {most} integer photo ids"}
    return list(dict.fromkeys(image_ids)), None


@mcp.tool()
@_text_args("mode")
def select_images(image_ids: list[int] | None = None, mode: str = "replace",
                  whole_collection: bool = False) -> dict[str, Any]:
    """Choose which photos are selected in the lighttable, so tools with `all_selected=true`
    (`copy_modules`, `copy_edit`, `apply_style`, `set_rating`, `set_color_label`, `add_tag`,
    `remove_tag`, `group_images`, `export_images`) act on exactly those photos.

    image_ids: photo ids from `search_images` or `list_collection`.
    whole_collection=true: instead of ids, every photo the lighttable currently shows (narrow it
    first with `set_collection`).
    mode: "replace" (default) makes these the selection; "add" / "remove" change the current
    selection; "clear" selects nothing (no ids needed).
    If any id matches no photo, nothing is changed (`unknown_ids`). The reply is the resulting
    selection, as from `get_selection`.

    `open_in_darkroom` resets the selection to the photo it opens, so select after opening. The
    photo open in the darkroom stays open; selecting does not switch to it.
    """
    if mode not in _SELECT_MODES:
        return {"ok": False, "error": "bad_mode", "message": f"mode must be one of {list(_SELECT_MODES)}"}
    if not isinstance(whole_collection, bool):
        return {"ok": False, "error": "bad_flag", "message": "whole_collection must be true or false"}
    ids: list[int] | None = None
    if mode != "clear":
        if whole_collection == (image_ids is not None):
            return {"ok": False, "error": "bad_request",
                    "message": "give either image_ids or whole_collection=true (not both, not neither)"}
        if image_ids is not None:
            ids, error = _clean_ids(image_ids, 2000)
            if error:
                return error
    return _guard(lambda: bridge.call("select_images", ids, mode, whole_collection, timeout=60))


@mcp.tool()
def duplicate_image(with_edit: bool = False) -> dict[str, Any]:
    """Create a virtual copy of the current photo; returns the copy's `new_id`.

    with_edit=false (default): the copy starts unedited. with_edit=true: the copy keeps the
    current edit, so you can try a variation (an A/B variant) without losing the original.
    Open the copy with `open_in_darkroom(image_id=new_id)`; copies share the original's filename.
    """
    if not isinstance(with_edit, bool):
        return {"ok": False, "error": "bad_with_edit", "message": "with_edit must be true or false"}
    return _guard(lambda: bridge.call("duplicate_image", *_trim_none(with_edit or None)))


@mcp.tool()
@_text_args("path")
def import_images(path: str) -> dict[str, Any]:
    """Import a photo file or a whole folder into the darktable library."""
    path, error = _local_path(path, "any")
    if error:
        return error
    return _guard(lambda: bridge.call("import_images", path))


# -- finding photos: search, collections, film rolls, groups ---------------

def _trim_none(*values: Any) -> tuple[Any, ...]:
    """Drop trailing None values so optional bridge arguments are only sent when used."""
    items = list(values)
    while items and items[-1] is None:
        items.pop()
    return tuple(items)


def _bad_number(value: Any, name: str, low: float, high: float) -> dict[str, Any] | None:
    """Return an error payload unless `value` is a finite real number (not bool) within low..high."""
    import math

    if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
            or not low <= value <= high):
        return {"ok": False, "error": f"bad_{name}", "message": f"{name} must be a number from {low:g} to {high:g}"}
    return None


def _bad_flag(value: Any, name: str) -> dict[str, Any] | None:
    if value is not None and not isinstance(value, bool):
        return {"ok": False, "error": f"bad_{name}", "message": f"{name} must be true or false"}
    return None


def _bad_day(value: Any, name: str) -> dict[str, Any] | None:
    """A date criterion: empty (unset) or a real calendar date written YYYY-MM-DD."""
    from datetime import date

    error = _bad_text(value, name, 10)
    if error or not value:
        return error
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError(value)
        date.fromisoformat(value)
    except ValueError:
        return {"ok": False, "error": f"bad_{name}", "message": f"{name} must be a real date written YYYY-MM-DD"}
    return None


def _bad_range(low: Any, high: Any, low_name: str, high_name: str) -> dict[str, Any] | None:
    if low is not None and high is not None and low > high:
        return {"ok": False, "error": "bad_range", "message": f"{low_name} must not be greater than {high_name}"}
    return None


_TAG_MATCHES = ("exact", "prefix")


@mcp.tool()
def search_images(
    filename: str = "", folder: str = "", min_rating: int | None = None, max_rating: int | None = None,
    rejected: bool | None = None, color: str = "", tag: str = "", tag_match: str = "exact",
    camera: str = "", lens: str = "", iso_min: int | None = None, iso_max: int | None = None,
    focal_min: float | None = None, focal_max: float | None = None, date_from: str = "",
    date_to: str = "", edited: bool | None = None, limit: int = 50, include_tags: bool = True,
) -> dict[str, Any]:
    """Find library photos by what they are: rating, labels, tags, camera, lens, ISO, date, edit state.

    Use this to answer "which photos are ...?" before acting on them. Every argument is optional and
    they combine with AND; text matches ignore case. Each result has id, filename, folder, version
    (0 = the original, 1+ = virtual copies), rating, labels, is_altered (has an edit), tags and EXIF
    (maker, model, lens, iso, aperture, shutter, focal_length, ISO capture datetime). Photos
    missing the data a criterion needs (e.g. no capture date) do not match it.

    filename / folder: substrings of the file name / folder path.
    min_rating / max_rating: star range 0-5 (rejected photos are left out unless `rejected=true`).
    rejected: true = only rejected photos, false = leave them out.
    color: red, yellow, green, blue or purple.
    tag: a tag name; tag_match "exact" (default) or "prefix" (also matches tags starting with the
    text, e.g. tag "places|" with "prefix" finds everything under the places hierarchy).
    camera / lens: substrings of "maker model" / the lens name.
    iso_min / iso_max, focal_min / focal_max: inclusive ranges (focal length in mm).
    date_from / date_to: capture dates, YYYY-MM-DD, inclusive.
    edited: true = only photos that have been edited, false = only untouched ones.
    limit: 1-500 (default 50). The result says `truncated: true` when more photos match; narrow the
    criteria or raise the limit. include_tags=false skips the tag lookup for returned photos.

    To act on what you found, open one with `open_in_darkroom(image_id=...)`, or make the lighttable
    show a set with `set_collection` and use `all_selected=true` tools.
    """
    for value, name, longest in ((filename, "filename", 255), (folder, "folder", 1024), (color, "color", 20),
                                 (tag, "tag", 255), (camera, "camera", 255), (lens, "lens", 255),
                                 (tag_match, "tag_match", 20)):
        error = _bad_text(value, name, longest)
        if error:
            return error
    for value, name, low, high in ((min_rating, "min_rating", 0, 5), (max_rating, "max_rating", 0, 5),
                                   (iso_min, "iso_min", 0, 10_000_000), (iso_max, "iso_max", 0, 10_000_000)):
        if value is not None and _bad_int(value, name, low, high):
            return {"ok": False, "error": f"bad_{name}", "message": f"{name} must be an integer from {low} to {high}"}
    for value, name in ((focal_min, "focal_min"), (focal_max, "focal_max")):
        if value is not None:
            error = _bad_number(value, name, 0, 100_000)
            if error:
                return error
    error = (_bad_flag(rejected, "rejected") or _bad_flag(edited, "edited") or _bad_flag(include_tags, "include_tags")
             or _bad_int(limit, "limit", 1, 500, clamp=True) or _bad_day(date_from, "date_from")
             or _bad_day(date_to, "date_to") or _bad_range(min_rating, max_rating, "min_rating", "max_rating")
             or _bad_range(iso_min, iso_max, "iso_min", "iso_max")
             or _bad_range(focal_min, focal_max, "focal_min", "focal_max")
             or _bad_range(date_from or None, date_to or None, "date_from", "date_to"))
    if error:
        return error
    if color and color.lower() not in controls.COLOR_LABELS:
        return {"ok": False, "error": "bad_color", "message": f"color must be one of {sorted(controls.COLOR_LABELS)}"}
    if tag_match not in _TAG_MATCHES:
        return {"ok": False, "error": "bad_tag_match", "message": f"tag_match must be one of {list(_TAG_MATCHES)}"}
    if rejected is True and (min_rating is not None or max_rating is not None):
        return {"ok": False, "error": "conflicting_criteria",
                "message": "rejected=true cannot be combined with min_rating/max_rating (rejected photos have no stars)"}
    limit = max(1, min(limit, 500))

    candidates = {
        "filename": filename, "folder": folder, "min_rating": min_rating, "max_rating": max_rating,
        "rejected": rejected, "color": color.lower(), "tag": tag, "tag_match": tag_match if tag else "",
        "camera": camera, "lens": lens, "iso_min": iso_min, "iso_max": iso_max, "focal_min": focal_min,
        "focal_max": focal_max, "date_from": date_from, "date_to": date_to, "edited": edited,
    }
    criteria = {key: value for key, value in candidates.items() if value is not None and value != ""}
    response = _guard(lambda: bridge.call("search_images", criteria, limit, include_tags))
    if response.get("ok") and isinstance(response.get("result"), dict):
        response["result"]["criteria"] = criteria
    return response


# What `set_collection` accepts, checked live against darktable 5.6 (see tests/test_library.py).
_COLLECTION_FIELDS = ("folder", "film_roll", "tag", "rating", "color_label", "camera", "lens", "iso",
                      "date", "filename")
_COLLECTION_MODES = ("and", "or", "except")
_COMPARE = r"(?:>=|<=)?"
_COLLECTION_VALUE_PATTERNS = {
    "rating": re.compile(rf"{_COMPARE}-?[0-5]|\[-?[0-5];[0-5]\]"),
    "iso": re.compile(rf"{_COMPARE}\d{{1,8}}|\[\d{{1,8}};\d{{1,8}}\]"),
    "date": re.compile(rf"{_COMPARE}\d{{4}}-\d{{2}}-\d{{2}}|\[\d{{4}}-\d{{2}}-\d{{2}};\d{{4}}-\d{{2}}-\d{{2}}\]"),
}


def _collection_rule(rule: Any, index: int) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    """Validate one rule and translate its value to darktable's syntax."""
    def bad(message: str) -> tuple[None, dict[str, Any]]:
        return None, {"ok": False, "error": "bad_rules", "message": f"rule {index + 1}: {message}"}

    if not isinstance(rule, dict) or set(rule) - {"field", "value", "mode"}:
        return bad('each rule must be an object with "field", "value" and optional "mode"')
    field, value, mode = rule.get("field"), rule.get("value"), rule.get("mode", "and")
    if field not in _COLLECTION_FIELDS:
        return bad(f"field must be one of {list(_COLLECTION_FIELDS)}")
    if mode not in _COLLECTION_MODES:
        return bad(f"mode must be one of {list(_COLLECTION_MODES)}")
    if not isinstance(value, str) or not value.strip() or len(value) > 255:
        return bad("value must be text of 1 to 255 characters")
    value = value.strip()
    pattern = _COLLECTION_VALUE_PATTERNS.get(field)
    if pattern and not pattern.fullmatch(value):
        examples = {"rating": '"3", ">=3", "-1" (rejected), "[2;4]"', "iso": '"400", ">=1600", "[100;800]"',
                    "date": '"2024-06-01", ">=2024-06-01", "[2024-06-01;2024-06-30]"'}[field]
        return bad(f"{field} value must look like {examples}")
    if field == "color_label" and value.lower() not in controls.COLOR_LABELS:
        return bad(f"color_label value must be one of {sorted(controls.COLOR_LABELS)}")
    if field == "date":
        from datetime import date

        try:
            for day in re.findall(r"\d{4}-\d{2}-\d{2}", value):
                date.fromisoformat(day)
        except ValueError:
            return bad("date value contains a day that does not exist")
        value = value.replace("-", ":")  # darktable writes dates as YYYY:MM:DD
    elif field == "color_label":
        value = value.lower()
    elif field in ("camera", "lens") and "%" not in value:
        value = f"%{value}%"  # darktable matches these as a whole; wildcards make it a substring
    return {"field": field, "value": value, "mode": mode}, None


@mcp.tool()
def set_collection(rules: list[dict[str, str]] | None = None, reset: bool = False) -> dict[str, Any]:
    """Make the lighttable show a filtered set of photos, using darktable's own collection rules.

    Use this to pick the photos a batch tool should act on: set the collection, check it with
    `list_collection`, then use `all_selected=true` tools on a selection. Pass `reset=true` (no
    rules) to go back to all images. Use `search_images` instead when you only need to look.

    rules: a list of {"field", "value", "mode"}; each rule is combined with the ones before it by
    mode "and" (default; both must hold), "or" (either), or "except" (leave these out).
    Fields and values:
    - folder: a folder path; end it with "*" to include sub-folders. film_roll: the same, exact.
    - tag: a tag name; "places|%" = everything below the "places" tag.
    - rating: "3", ">=3", "[2;4]" or "-1" (rejected). Note "<=2" also includes rejected photos.
    - color_label: red/yellow/green/blue/purple.
    - camera / lens: text matched anywhere in the name.
    - iso: "400", ">=1600", "[100;800]".
    - date (capture day): "2024-06-01", ">=2024-06-01", "[2024-06-01;2024-06-30]".
    - filename: text matched anywhere in the file name.
    Example: [{"field": "folder", "value": "/photos/2024-06*"}, {"field": "rating", "value": ">=3"},
    {"field": "color_label", "value": "red", "mode": "except"}]. At most 10 rules.

    darktable applies these itself, so edge cases follow its rules (e.g. photos with no ISO count
    as ISO 0). Returns the number of photos now in the collection and the rules darktable reports.
    """
    if not isinstance(reset, bool):
        return {"ok": False, "error": "bad_reset", "message": "reset must be true or false"}
    if reset:
        if rules:
            return {"ok": False, "error": "bad_rules", "message": "pass either rules or reset=true, not both"}
        return _guard(lambda: bridge.call("set_collection", None, True))
    if not isinstance(rules, list) or not 1 <= len(rules) <= 10:
        return {"ok": False, "error": "bad_rules", "message": "rules must be a list of 1 to 10 rules (or use reset=true)"}
    checked = []
    for index, rule in enumerate(rules):
        converted, error = _collection_rule(rule, index)
        if error:
            return error
        checked.append(converted)
    return _guard(lambda: bridge.call("set_collection", checked))


@mcp.tool()
def list_folders() -> dict[str, Any]:
    """List the film rolls (folders photos were imported from) with their photo counts.

    Use this to learn what folders exist; pass a path to `set_collection` (field "folder") or a
    fragment of it to `search_images(folder=...)`.
    """
    return _guard(lambda: bridge.call("list_folders"))


_GROUP_ACTIONS = ("get", "group", "ungroup", "set_leader")


@mcp.tool()
def group_images(action: str, image_ids: list[int] | None = None, all_selected: bool = False) -> dict[str, Any]:
    """Group photos (e.g. a burst or bracket set) so darktable collapses them behind one leader.

    action:
    - "group": put every photo after the first into the first photo's group (needs 2 or more).
    - "ungroup": take each photo out of its group.
    - "set_leader": make the first photo the leader (the one shown when the group is collapsed).
    - "get": report the first photo's group (leader and members); changes nothing.
    Which photos: `image_ids` (ids from `search_images`/`list_collection`, in order), else the
    lighttable selection with all_selected=true, else the current darkroom photo.
    Virtual copies (see `duplicate_image`) already belong to their original's group, so a group
    can be large: the result gives `member_count` and the first 50 members.
    Grouping only changes what the lighttable shows when its grouping switch (the "G" button) is on.
    """
    if action not in _GROUP_ACTIONS:
        return {"ok": False, "error": "bad_action", "message": f"action must be one of {list(_GROUP_ACTIONS)}"}
    if image_ids is not None:
        if (not isinstance(image_ids, list) or not 1 <= len(image_ids) <= 500
                or any(_bad_int(i, "image_ids", 1, 2**31 - 1) for i in image_ids)):
            return {"ok": False, "error": "bad_image_ids",
                    "message": "image_ids must be a list of 1 to 500 integer photo ids"}
        image_ids = list(dict.fromkeys(image_ids))  # a photo listed twice is still one photo
    if not isinstance(all_selected, bool):
        return {"ok": False, "error": "bad_all_selected", "message": "all_selected must be true or false"}
    return _guard(lambda: bridge.call("group_images", action, image_ids, all_selected))


@mcp.tool()
@_text_args("path", "format")
def export_image(path: str, format: str = "jpeg", max_size: int = 0,
                 overwrite: bool = False) -> dict[str, Any]:
    """Export the current photo (with its edits) to a real file.

    format: jpeg/png/tiff. max_size: cap the long edge in pixels (0 = full resolution).
    Note: full-resolution exports of large raws are slow and memory-heavy; a capped size
    (e.g. 2560) is faster and safer. The parent folder of `path` must already exist.
    """
    if format.lower() not in controls.EXPORT_FORMATS:
        return {"ok": False, "error": "bad_format",
                "message": f"format must be one of {sorted(controls.EXPORT_FORMATS)}"}
    if isinstance(max_size, bool) or not isinstance(max_size, int) or not 0 <= max_size <= 16384:
        return {"ok": False, "error": "bad_size", "message": "max_size must be an integer from 0 to 16384"}
    path = Path(path).expanduser().as_posix()
    if len(os.path.basename(path).encode("utf-8", "replace")) > 255:
        return {"ok": False, "error": "bad_path", "message": "output file name is longer than 255 bytes"}
    if os.path.exists(path) and not overwrite:
        return {"ok": False, "error": "exists", "message": f"output file already exists: {path}",
                "hint": "pass overwrite=True"}
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        return {"ok": False, "error": "bad_path",
                "message": f"output folder does not exist: {parent}",
                "hint": "Create the folder first, or choose an existing one."}
    size = max_size if max_size > 0 else None
    # Full-res high-quality renders can take minutes; give them room rather than aborting mid-render.
    return _guard(lambda: bridge.call("export_image", path, format.lower(), size, timeout=300))


_EXPORT_EXTENSION = {"jpeg": "jpg", "jpg": "jpg", "png": "png", "tiff": "tif"}


@mcp.tool()
@_text_args("folder", "format")
def export_images(folder: str, image_ids: list[int] | None = None, all_selected: bool = False,
                  format: str = "jpeg", max_size: int = 0, overwrite: bool = False) -> dict[str, Any]:
    """Export several photos (each with its edit) into one folder, in one call.

    folder: an existing folder; each file is named after its photo (`IMG_0042.CR2` -> `IMG_0042.jpg`;
    virtual copies get `_v1`, `_v2`; two photos with the same name from different folders get `_<id>`).
    image_ids: the photos to export (ids from `search_images`), up to 200; or all_selected=true for
    the lighttable selection (`select_images`). Give one of the two. For just the photo open in the
    darkroom use `export_image`.
    format: jpeg/png/tiff. max_size: cap the long edge in pixels (0 = full resolution; photos are
    never enlarged). overwrite=false leaves existing files alone and lists them under `skipped`.

    Photos are exported one after another (a few seconds each, longer for full-size raws); the
    reply lists `exported` (id, filename, path), `skipped` and `failed`, and stops early only if
    darktable stops answering.
    """
    if format.lower() not in controls.EXPORT_FORMATS:
        return {"ok": False, "error": "bad_format",
                "message": f"format must be one of {sorted(controls.EXPORT_FORMATS)}"}
    if isinstance(max_size, bool) or not isinstance(max_size, int) or not 0 <= max_size <= 16384:
        return {"ok": False, "error": "bad_size", "message": "max_size must be an integer from 0 to 16384"}
    for name, value in (("all_selected", all_selected), ("overwrite", overwrite)):
        if not isinstance(value, bool):
            return {"ok": False, "error": "bad_flag", "message": f"{name} must be true or false"}
    if all_selected == (image_ids is not None):
        return {"ok": False, "error": "bad_request",
                "message": "give either image_ids or all_selected=true (not both, not neither)"}
    target = Path(folder).expanduser()
    if not folder.strip() or not target.is_dir():
        return {"ok": False, "error": "bad_path", "message": f"output folder does not exist: {folder}",
                "hint": "Create the folder first, or choose an existing one."}
    try:
        if image_ids is not None:
            ids, error = _clean_ids(image_ids, 200)
            if error:
                return error
            found = bridge.call("select_images_lookup", ids, timeout=60)
        else:
            found = bridge.call("get_selection", timeout=60)
        if not isinstance(found, dict) or "error" in found:
            return _guard(lambda: found)
        photos = found.get("images") or []
        if not photos:
            return {"ok": False, "error": "no_selection", "message": "no photos are selected",
                    "hint": "Select photos with select_images, or pass image_ids."}
        if found.get("images_truncated") or len(photos) > 200:
            return {"ok": False, "error": "too_many", "message": "more than 200 photos; export them in batches"}
        extension = _EXPORT_EXTENSION[format.lower()]
        stems = [Path(str(p["filename"])).stem + (f"_v{p['version']}" if p.get("version") else "") for p in photos]
        size = max_size if max_size > 0 else None
        exported: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for photo, stem in zip(photos, stems):
            if stems.count(stem) > 1:
                stem = f"{stem}_{photo['id']}"
            path = (target / f"{stem}.{extension}").as_posix()
            entry = {"id": photo["id"], "filename": photo["filename"], "path": path}
            if os.path.exists(path) and not overwrite:
                skipped.append({**entry, "reason": "file exists"})
                continue
            try:
                reply = bridge.call("export_one", photo["id"], path, format.lower(), size, timeout=300)
            except DarktableNotRunning:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad photo must not stop the batch
                failed.append({**entry, "reason": str(exc)[:300]})
                continue
            if isinstance(reply, dict) and "error" not in reply and os.path.exists(path):
                exported.append(entry)
            else:
                reason = reply.get("error") if isinstance(reply, dict) else "unexpected reply from darktable"
                failed.append({**entry, "reason": reason or "darktable wrote no file"})
        result = {"folder": target.as_posix(), "exported_count": len(exported), "exported": exported,
                  "skipped": skipped, "failed": failed}
        if skipped and not exported and not failed:
            result["hint"] = "every file already exists; pass overwrite=true to replace them"
        if failed and not exported and not skipped:
            return {"ok": False, "error": "export_failed", "message": "no photo could be exported",
                    "result": result}
        return {"ok": True, "result": result}
    except Exception as exc:  # noqa: BLE001 - tools must never raise; report instead
        return _error_payload(exc)


# ---- WP-C: Platform support & resilience ----

@mcp.tool()
def restart_darktable(confirm: bool = False) -> dict[str, Any]:
    """Restart the darktable GUI after a hang; requires confirmation because it closes the window."""
    if not confirm:
        return {"ok": False, "error": "confirmation_required",
                "message": "Restarting darktable closes its window. Call with confirm=True to continue."}

    from . import config
    from . import bridge as bridge_module

    if not bridge_module.darktable_launchable():
        # Check before stopping anything: closing a working darktable we cannot relaunch is worse.
        return {"ok": False, "error": "darktable_not_found",
                "message": f"darktable executable not found: {config.darktable_exe()}",
                "hint": "Install darktable, put it on PATH, or set DARKTABLE_BIN_DIR; nothing was stopped."}
    started = time.monotonic()
    timings: dict[str, float] = {}
    try:
        step = time.monotonic()
        bridge_module._stop_darktable(timeout=10)
        timings["stop_seconds"] = round(time.monotonic() - step, 3)

        if bridge_module._process_running():
            return {"ok": False, "error": "stop_failed",
                    "message": "darktable is still running after the stop request.",
                    "hint": "Close darktable before retrying; locks were left untouched."}

        step = time.monotonic()
        removed = bridge_module._remove_stale_locks()
        timings["lock_cleanup_seconds"] = round(time.monotonic() - step, 3)

        step = time.monotonic()
        # A relaunched GUI has no copy of the prior session's Lua helper.
        bridge.reset_helper()
        bridge_module._launch_darktable()
        launch_at = time.monotonic()
        while time.monotonic() - launch_at < 90:
            status = dt_status()
            if status.get("ok"):
                break
            time.sleep(min(1, max(0, 90 - (time.monotonic() - launch_at))))
        else:
            return {"ok": False, "error": "startup_timeout",
                    "message": "darktable did not answer within 90 seconds after restart.",
                    "hint": "Check the darktable-mcp.log file in the system temp directory."}
        timings["startup_seconds"] = round(time.monotonic() - step, 3)

        step = time.monotonic()
        time.sleep(config.settle_seconds())
        bridge.reset_helper()
        timings["settle_seconds"] = round(time.monotonic() - step, 3)
        timings["total_seconds"] = round(time.monotonic() - started, 3)
        return {"ok": True, "result": {"restarted": True, "removed_locks": removed, "timings": timings}}
    except Exception as exc:  # noqa: BLE001 - tool boundary returns structured errors
        return _error_payload(exc)


# ---- WP-A: Exact controls, recipes, honest results ----

@mcp.tool()
@_text_args("control")
def set_control(control: str, value: float, instance: int = 0) -> dict[str, Any]:
    """Set an exact slider value in real units and return the value darktable applied.

    Same control names as `adjust` (see `darktable_guide` for each control's range and default).
    A value past the slider's limit is clamped; the reply says `clamped`. Turns the control's
    module on if it was off. Raw-only controls (highlight_clip) refuse JPEG/PNG photos.
    `instance` addresses an extra instance of the control's module made with `add_module_instance`
    (0, the default, is the module itself): set_control("exposure", -0.7, instance=1).
    """
    name = control.lower()
    if name not in controls.CONTROLS:
        return {"ok": False, "error": "unknown_control",
                "message": f"'{control}' is not a known control. Valid: {sorted(controls.CONTROLS)}"}
    error = _bad_instance(instance)
    if error:
        return error
    try:
        if isinstance(value, bool):
            raise ValueError("bool is not a number")
        number = float(value)
    except (TypeError, ValueError):
        return {"ok": False, "error": "bad_value", "message": "value must be a finite number"}
    if not controls.math.isfinite(number):
        return {"ok": False, "error": "bad_value", "message": "value must be a finite number"}

    position = 0
    operation = controls.CONTROLS[name].split("/")[1]
    if instance or operation in _extra_instances:
        # With extra instances darktable's own default target is whichever instance was used last,
        # so even instance 0 is addressed by position. darktable numbers a module's instances by
        # their place in the pipeline, which only the sidecar knows; this also checks the instance exists.
        found = _sidecar_edit(lambda sidecar, _geometry: {
            "position": masks.action_position(sidecar, operation, instance)}, write=False)
        if not found.get("ok"):
            return found
        position = found["result"]["position"]

    def run() -> dict[str, Any]:
        result = bridge.call("set_control", name, number, *([position] if position else []))
        if isinstance(result, dict) and position:
            result["instance"] = instance
        if isinstance(result, dict):
            # darktable's own answer to "set" is the value it applied (real units, clamped to the
            # slider's limits); the readback is only a 0..1 slider position plus flag bits (+2, +4).
            applied = result.pop("applied", None)
            readback = result.get("readback")
            isnumber = isinstance(applied, (int, float)) and not isinstance(applied, bool)
            if isnumber and controls.math.isfinite(applied):
                result["value"] = round(applied, 5)  # darktable stores float32: 0.3 comes back as 0.29999995
                result["units"] = "EV" if name in {"brightness", "exposure"} else "real"
                result["clamped"] = abs(applied - number) > 0.01 * max(1.0, abs(number))
                if isinstance(readback, (int, float)):
                    result["normalized"] = result.pop("readback") % 2.0
            elif isinstance(readback, (int, float)):
                bounds = controls.CONTROL_RANGES.get(name)
                if bounds:
                    low, high = bounds
                    result["value"] = low + (readback % 2.0) * (high - low)
                    result["units"] = "EV" if name in {"brightness", "exposure"} else "real"
                else:
                    result["normalized"] = result.pop("readback")
        return result
    return _guard(run)


@mcp.tool()
@_text_args("module")
def set_module(module: str, enabled: bool) -> dict[str, Any]:
    """Switch a darktable processing module on or off. `module`: any name from `list_modules`
    (e.g. "lens" for lens correction, "monochrome", "bloom") or one of the older friendly names."""
    name = module.lower()
    if not isinstance(enabled, bool):
        return {"ok": False, "error": "bad_enabled", "message": "enabled must be a boolean"}
    if name in controls.MODULES:
        return _guard(lambda: bridge.call("set_module", name, enabled))
    operation, _entry, error = _catalog_module(module)
    if error:
        return error
    reply = _guard(lambda: bridge.call("set_module_op", operation, enabled))
    if reply.get("ok"):
        reply["result"] = {"module": operation, **reply["result"]}
    return reply


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _catalog_module(module: Any) -> tuple[str | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Find a module of the catalog by darktable's internal name, its title in darktable's interface
    or one of this server's older friendly names. Returns (operation, entry, error)."""
    error = _bad_text(module, "module", 64, required=True)
    if error:
        return None, None, error
    wanted = _plain(module)
    catalog = module_catalog.MODULES
    for operation, entry in catalog.items():
        if wanted in (_plain(operation), _plain(entry["title"])):
            return operation, entry, None
    friendly = controls.MODULES.get(module.strip().lower())
    if friendly in catalog:
        return friendly, catalog[friendly], None
    close = sorted(entry["title"] for operation, entry in catalog.items()
                   if wanted and (wanted in _plain(entry["title"]) or wanted in operation))
    return None, None, {"ok": False, "error": "unknown_module",
                        "message": f"'{module}' is not a module this server can drive."
                                   + (f" Did you mean: {close}?" if close else " `list_modules` shows all of them.")}


@mcp.tool()
def list_modules(search: str = "") -> dict[str, Any]:
    """List every darktable processing module this server can drive (about 60: tone, colour, detail,
    correction, effect and technical modules), each with what it is for.

    `search` narrows the list to modules whose name or purpose contains that text ("blur", "denoise",
    "black & white"). Each entry: `module` (the name to pass to other tools), `title` (its name in
    darktable's interface), `purpose`, `controls` (how many settings `set_module_params` can change),
    `masks` (whether `add_mask` / `add_parametric_mask` / `set_blend` work on it) and `raw_only`.
    Next: `describe_module` for a module's settings, then `set_module_params`. The everyday controls
    (exposure, contrast, saturation, ...) are quicker through `adjust` / `set_control`; curves, colour
    pickers and lens selection are not drivable (use `apply_style` for looks that need them).
    """
    error = _bad_text(search, "search", 80)
    if error:
        return error
    wanted = _plain(search)
    found = []
    for operation, entry in module_catalog.MODULES.items():
        if wanted and wanted not in _plain(f"{operation} {entry['title']} {entry['purpose']}"):
            continue
        item = {"module": operation, "title": entry["title"], "purpose": entry["purpose"],
                "controls": len(entry["controls"]), "masks": entry["masks"]}
        if entry.get("raw_only"):
            item["raw_only"] = True
        found.append(item)
    return {"ok": True, "result": {"modules": found, "count": len(found)}}


def _describe_control(name: str, control: dict[str, Any]) -> dict[str, Any]:
    described = {"name": name, "label": control["path"].split("/", 2)[2], "kind": control["kind"]}
    for key in ("min", "max", "usual", "default", "unit", "options"):
        if key in control:
            described[key] = control[key]
    if control.get("more_options"):
        described["note"] = "darktable offers more options than are listed here"
    if control.get("when"):
        described["only_when"] = _when_text(control)
    elif control.get("needs"):
        described["only_when"] = control["needs"]
    if control.get("hint"):
        described["note"] = control["hint"]
    return described


def _write_sidecar_field(operation: str, key: str, control: dict[str, Any], value: Any) -> dict[str, Any]:
    """Set one stored setting of a module in the sidecar: for a slider or dropdown darktable's action
    system cannot address. Returns {"applied": value} or {"error": text}."""
    spec = control["sidecar"]
    layout = struct.Struct(spec["format"])
    enabled = _guard(lambda: bridge.call("set_module_op", operation, True))
    if not enabled.get("ok"):
        return {"error": enabled.get("message", "darktable did not switch the module on")}

    def edit(sidecar: masks.Sidecar, _geometry: Any) -> dict[str, Any]:
        item = sidecar.latest(operation)
        if item is None:
            raise masks.MaskError("not_in_edit", f"{operation} is not part of this photo's edit yet")
        if item.modversion != spec["version"] or len(item.params) != layout.size:
            raise masks.MaskError("unsupported_module_version",
                                  f"{operation} is stored as version {item.modversion} ({len(item.params)} bytes); "
                                  f"only version {spec['version']} of darktable 5.6 is understood")
        values = list(layout.unpack(item.params))
        values[spec["index"]] = control["options"].index(value) if control["kind"] == "dropdown" else float(value)
        attributes = masks._entry_attributes(item)
        attributes["params"] = masks.encode_blob(layout.pack(*values))
        attributes["enabled"] = "1"
        sidecar.append_history(attributes, sidecar.forms())
        ignored, unless = spec.get("ignored_if"), spec.get("ignored_unless")
        if ignored and values[ignored[0]]:
            return {"ignored": ignored[1]}
        if unless and not values[unless[0]]:
            return {"ignored": unless[1]}
        return {}

    reply = _sidecar_edit(edit)
    if not reply.get("ok"):
        return {"error": reply.get("message", "the sidecar could not be written")}
    return {"applied": value, **reply["result"]}


def _when_text(control: dict[str, Any]) -> str:
    """In words, the mode a control needs before darktable shows it: "method is 'x' or 'y'"."""
    parts = []
    for other, values in control["when"].items():
        if values in ([True], [False]):
            parts.append(f"{other} is {'on' if values[0] else 'off'}")
        else:
            parts.append(f"{other} is " + " or ".join(f"'{value}'" for value in values))
    if control.get("also"):
        parts.append(control["also"])
    return "; ".join(parts)


def _switches_first(wanted: list[tuple[str, dict[str, Any], Any]]) -> list[tuple[str, dict[str, Any], Any]]:
    """Put a setting that reveals others ahead of the ones it reveals; the given order otherwise."""
    by_name = {key: control for key, control, _value in wanted}

    def depth(key: str, seen: tuple[str, ...] = ()) -> int:
        needs = [other for other in by_name[key].get("when", {}) if other in by_name and other not in seen]
        return 1 + max((depth(other, seen + (key,)) for other in needs), default=-1)

    return [item for _rank, _place, item in
            sorted((depth(item[0]), place, item) for place, item in enumerate(wanted))]


@mcp.tool()
def describe_module(module: str) -> dict[str, Any]:
    """Show the settings of one darktable module that `set_module_params` can change.

    `module`: a name from `list_modules` (darktable's internal name such as "bloom", or its title
    such as "split-toning"). Each control has a `name` (pass it to `set_module_params`), its `label`
    in darktable's interface and a `kind`:
    - "slider": a number between `min` and `max` (hard limits; `usual` is the range the slider
      normally covers; `default` and `unit` where known),
    - "dropdown": one of `options` (text),
    - "toggle": true or false.
    The numbers are the ones darktable's own sliders show. `only_when` on a control means darktable
    hides it, and ignores it, unless the named setting of the same module has one of the values given:
    set that setting in the same `set_module_params` call (the order does not matter). Where it
    names something else (another tool's setting, the sensor type), that has to hold first.
    """
    operation, entry, error = _catalog_module(module)
    if error:
        return error
    result = {"module": operation, "title": entry["title"], "purpose": entry["purpose"], "masks": entry["masks"],
              "controls": [_describe_control(name, control) for name, control in entry["controls"].items()]}
    if entry.get("raw_only"):
        result["raw_only"] = True
    if not entry["controls"]:
        result["note"] = "no drivable settings: switch it on or off with set_module"
    return {"ok": True, "result": result}


def _param_value(name: str, control: dict[str, Any], value: Any) -> Any:
    """Check one value against its control; returns the value to send. Raises ValueError."""
    kind = control["kind"]
    if kind == "slider":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not controls.math.isfinite(value):
            raise ValueError(f"{name} is a slider: give a number from {control['min']} to {control['max']}")
        return float(value)
    if kind == "dropdown":
        options = control["options"]
        if isinstance(value, str):
            for option in options:
                if _plain(option) == _plain(value):
                    return option
        raise ValueError(f"{name} is a dropdown: give one of {options}")
    if not isinstance(value, bool):
        raise ValueError(f"{name} is a toggle: give true or false")
    return value


@mcp.tool()
def set_module_params(module: str, params: dict, instance: int = 0) -> dict[str, Any]:
    """Change settings of ANY darktable module: sliders, dropdowns and toggles, several at once.

    This reaches the modules and settings the everyday tools do not cover (bloom, soften, split-toning,
    monochrome, diffuse or sharpen, color calibration, blurs, graduated density, censorize, highlight
    reconstruction, demosaic, hot pixels, ...). `module` and the control names come from
    `list_modules` and `describe_module`; read `describe_module` first for ranges and options.
    params: {control name: value}: a number for a slider (clamped to its limits; the reply says so),
    an option's text for a dropdown, true/false for a toggle. Up to 40 at once, applied in the order
    given, except that a setting which reveals others goes first; the module is switched on. Examples:
    set_module_params("bloom", {"strength": 40, "size": 30})
    set_module_params("monochrome", {"highlights": 0.2})
    set_module_params("color calibration", {"adaptation": "CAT16 (CIECAM16)"})
    set_module_params("highlights", {"method": "guided laplacians", "iterations": 30})
    Everything is checked before anything is changed. Each change is one undo step in darktable.
    `instance` as for `set_control`. Raw-only modules refuse JPEG/PNG photos. A setting that darktable
    hides in the module's current mode (`only_when` in `describe_module`) is reported under `failed`
    with the setting it needs, and the rest still apply. Always
    look at `get_preview` afterwards; `set_module(module, false)` switches the module off again.
    """
    operation, entry, error = _catalog_module(module)
    error = error or _bad_instance(instance)
    if error:
        return error
    if not isinstance(params, dict) or not params or len(params) > 40:
        return {"ok": False, "error": "bad_params",
                "message": "params must be a non-empty object {control name: value} with at most 40 entries"}
    available = entry["controls"]
    wanted = []
    for name, value in params.items():
        key = _plain(name).replace(" ", "_") if isinstance(name, str) else ""
        control = available.get(key)
        if control is None:
            return {"ok": False, "error": "unknown_control",
                    "message": f"{entry['title']} has no control '{name}'. Its controls: {sorted(available)}"}
        try:
            wanted.append((key, control, _param_value(key, control, value)))
        except ValueError as exc:
            return {"ok": False, "error": "bad_value", "message": str(exc)}
    position, error = _action_position(operation, instance)
    if error:
        return error
    applied: dict[str, Any] = {}
    clamped: list[str] = []
    failed: dict[str, str] = {}
    warnings: list[str] = []
    try:
        for key, control, value in _switches_first(wanted):
            if control.get("sidecar"):
                continue                      # written below, once the action settings are in
            reply = bridge.call("set_param", control["path"], control["kind"], value, position, timeout=60)
            if control.get("when") and isinstance(reply, dict) and reply.get("error"):
                # darktable may still be redrawing the module after the switch that reveals this one
                time.sleep(0.4)
                reply = bridge.call("set_param", control["path"], control["kind"], value, position, timeout=60)
            if not isinstance(reply, dict) or reply.get("error"):
                failed[key] = reply.get("error") if isinstance(reply, dict) else "unexpected reply from darktable"
                if control.get("when"):
                    failed[key] = (f"darktable hides this setting in the module's current mode: it needs "
                                   f"{_when_text(control)}. Set that in the same call.")
                elif control.get("needs"):
                    failed[key] = (f"darktable hides this setting in the module's current mode: it needs "
                                   f"{control['needs']}.")
                continue
            if control["kind"] == "slider":
                got = reply.get("applied")
                if isinstance(got, (int, float)) and controls.math.isfinite(got):
                    applied[key] = round(got, 5)
                    if abs(got - value) > 0.01 * max(1.0, abs(value)):
                        clamped.append(key)
                else:
                    applied[key] = value
            elif control["kind"] == "dropdown":
                index = reply.get("index")
                # `list_varies`: darktable builds this list per photo, so the place in it proves nothing
                if index != control["options"].index(value) and not control.get("list_varies"):
                    failed[key] = f"darktable does not offer '{value}' here (the list depends on the photo or mode)"
                else:
                    applied[key] = value
            else:
                applied[key] = bool(reply.get("state"))
        for key, control, value in sorted(wanted, key=lambda entry: entry[1]["kind"] != "dropdown"):
            if not control.get("sidecar"):
                continue
            if instance:
                failed[key] = "this setting can only be set on the module's first instance"
                continue
            inside = value
            if control["kind"] == "slider":
                inside = min(max(value, control["min"]), control["max"])
                if inside != value:
                    clamped.append(key)
            reply = _write_sidecar_field(operation, key, control, inside)
            if reply.get("error"):
                failed[key] = reply["error"]
                continue
            applied[key] = reply["applied"]
            if reply.get("ignored"):
                warnings.append(f"{key}: {reply['ignored']}")
    except Exception as exc:  # noqa: BLE001 - tools must never raise; report instead
        payload = _error_payload(exc)
        payload["applied_before_error"] = applied
        return payload
    result: dict[str, Any] = {"module": operation, "applied": applied}
    if instance:
        result["instance"] = instance
    if clamped:
        result["clamped"] = clamped
    if warnings:
        result["warnings"] = warnings
    if failed:
        result["failed"] = failed
    if not applied:
        return {"ok": False, "error": "darktable_error", "message": "; ".join(f"{k}: {v}" for k, v in failed.items()),
                "failed": failed}
    return {"ok": True, "result": result}


@mcp.tool()
def tone_curve(points: list[list[float]] | None = None, interpolation: str = "smooth",
               a: list[list[float]] | None = None, b: list[list[float]] | None = None) -> dict[str, Any]:
    """Shape the photo's tones with a curve: darktable's tone curve module, for adjustments a single
    slider cannot make (lift only the deep shadows, flatten only the brightest tones, an S-curve with
    a chosen pivot, a matte "faded" black). Its `a` and `b` curves reshape colour the same way.

    points: [[input, output], ...] in lightness 0-100 as the finished picture shows it (0 black, 50
    mid grey, 100 white; close to the `luminance` numbers of `measure_photo`). A point says "tones
    that are `input` now become `output`": output above input brightens those tones, below darkens.
    The curve runs smoothly through the points; black [0, 0] and white [100, 100] are kept fixed
    unless you give a point at input 0 or 100. Up to 18 points; 1-4 is usual. Examples:
    - more contrast (S-curve): [[25, 20], [75, 82]]         - less contrast: [[25, 30], [75, 70]]
    - brighter midtones, ends kept: [[50, 60]]              - open the shadows only: [[15, 22], [50, 50]]
    - tame highlights only: [[50, 50], [85, 78]]            - faded/matte blacks: [[0, 8], [30, 30], [60, 60]]
    A point ON the diagonal ([50, 50]) pins those tones: without one, a change at one end leans on
    the rest of the curve a little (a lifted black darkened the midtones by 1.6 in a test).
    Keep outputs rising with the inputs: a curve that goes down inverts tones.
    `points=[[0, 0], [100, 100]]` is a straight line (no change).
    a, b: curves on the two colour axes of Lab, [[input, output], ...] from -128 to 128 with 0 =
    no colour (grey). `a` runs from green (negative) to magenta/red (positive), `b` from blue
    (negative) to yellow (positive); vivid colours of a photo reach about +-60 to 80. The ends
    [-128, -128] and [128, 128] are kept unless given. Examples:
    - more colour on one axis, greys kept: a=[[-40, -52], [0, 0], [40, 52]]
    - less colour: b=[[-40, -30], [0, 0], [40, 30]]
    - a cast over everything (warmer): b=[[0, 6]]       - cooler: b=[[0, -6]]
    - strengthen only one side (richer yellows, blues kept): b=[[-40, -40], [0, 0], [40, 55]]
    - mute only the greens: a=[[-50, -30], [0, 0], [40, 40]]
    Give [0, 0] whenever greys should stay neutral: without it they take a tint. To take a colour
    curve away again pass its straight line, `a=[[-128, -128], [128, 128]]`.
    Each of `points`, `a`, `b` REPLACES that whole curve (give all its points); the ones not given
    are kept. With none of them the current curves are returned and nothing changes.
    interpolation: "smooth" (default, never overshoots), "cubic" or "catmull-rom" (rounder, can
    overshoot between far-apart points); applies to the curves given in this call.
    The module works after the tone mapper. While `a` and `b` are straight, colours keep their
    saturation in step with the lightness curve ("Lab, linked channels"); once one of them bends
    the module is switched to "Lab, independent channels" (darktable ignores them otherwise) and the
    lightness curve changes lightness alone - the reply says so. It supports masks like any module
    (module name "tonecurve"). Look at `get_preview` afterwards; `set_module("tone curve", false)`
    switches it off.
    """
    if points is None and a is None and b is None:
        return _sidecar_edit(lambda sidecar, _geometry: curves.read_curve(sidecar), write=False)
    cleaned: dict[str, Any] = {"points": None, "a": None, "b": None}
    for name, given, clean in (("points", points, curves.clean_points), ("a", a, curves.clean_color_points),
                               ("b", b, curves.clean_color_points)):
        if given is None:
            continue
        try:
            cleaned[name] = clean(given)
        except ValueError as exc:
            return {"ok": False, "error": "bad_points", "message": f"{name}: {exc}"}
    if not isinstance(interpolation, str) or interpolation not in curves.INTERPOLATIONS:
        return {"ok": False, "error": "bad_interpolation",
                "message": f"interpolation must be one of {sorted(curves.INTERPOLATIONS)}"}
    # the module has to be in the edit before its settings can be rewritten: switching it on puts it there
    enabled = _guard(lambda: bridge.call("set_module_op", curves.OPERATION, True))
    if not enabled.get("ok"):
        return enabled
    reply = _sidecar_edit(lambda sidecar, _geometry: curves.write_curve(
        sidecar, cleaned["points"], interpolation, cleaned["a"], cleaned["b"]))
    falling = [name for name, curve in cleaned.items()
               if curve and any(y1 < y0 for (_x0, y0), (_x1, y1) in zip(curve, curve[1:]))]
    if reply.get("ok") and falling:
        reply["result"]["warning"] = ("the curve goes down between two points, which inverts those "
                                      + ("tones" if falling == ["points"] else "tones or colours")
                                      + f" ({', '.join(falling)})")
    return reply


@mcp.tool()
def rgb_curve(red: list[list[float]] | None = None, green: list[list[float]] | None = None,
              blue: list[list[float]] | None = None, interpolation: str = "smooth",
              all_channels: list[list[float]] | None = None, preserve_colors: str | None = None
              ) -> dict[str, Any]:
    """Shape the red, green and blue channels each with their own curve: darktable's rgb curve module
    in "independent channels" mode. For colour work no slider does: tint only the shadows or only
    the highlights, split toning, removing a cast that is only in the bright or only in the dark
    tones, a cross-processed look.

    red / green / blue: [[input, output], ...] on a 0-100 scale of how strong that channel is (0 none,
    50 middle grey, 100 white). A point says "where this channel is `input`, make it `output`". The
    curve runs smoothly through the points; [0, 0] and [100, 100] stay fixed unless you give a point
    at input 0 or 100. Raising a channel adds that colour, lowering it adds the opposite colour:
    red <-> cyan, green <-> magenta, blue <-> yellow. Up to 18 points per channel; 1-3 is usual.
    Keep the moves small (3-10): a change of 5 is clearly visible. Examples:
    - warm highlights, cool shadows: red=[[25, 23], [75, 78]], blue=[[25, 29], [75, 70]]
    - green cast in the shadows only: green=[[20, 16], [50, 50]]
    - warmer overall in the midtones: red=[[50, 53]], blue=[[50, 45]]
    - faded blue-ish blacks: blue=[[0, 6], [40, 40]]
    A point ON the diagonal ([50, 50]) pins those tones so a change elsewhere does not lean on them.
    A channel you do not give keeps the curve it has; [[0, 0], [100, 100]] makes one straight again.
    Without any channel the current curves are returned and nothing changes.
    interpolation: "smooth" (default, never overshoots), "cubic" or "catmull-rom"; applies to the
    channels given in this call.
    The scale is the channel's brightness in the picture as you see it: the tool places the module
    AFTER the tone mapper (filmic / sigmoid / agx) in the pipeline (reported once as `moved`; darktable
    then shows the photo's module order as "custom"), so the same numbers act alike on a raw and on a
    JPEG. Measured: a green or blue point lands on its output; a RED move shows about 1.5 times as
    strong on screen as its numbers (the module works in a wider colour space than the screen), so
    give red smaller moves. Check with `get_preview` or `measure_photo` and adjust. Moving all three
    channels the same way changes brightness and contrast, not colour: use `tone_curve` for that.
    all_channels: ONE curve for all three channels instead (darktable's "RGB, linked channels"), same
    0-100 scale: a contrast or brightness curve that works on the colour channels rather than on
    Lab lightness like `tone_curve`, e.g. all_channels=[[25, 20], [75, 82]] for an S-curve. It
    cannot be combined with red / green / blue in one call, and each way replaces the other: the
    module holds either one curve for all or one per channel.
    preserve_colors (only with the one curve for all): how colours are kept while the curve moves
    brightness - "luminance" (darktable's default; colours keep their strength), "none" (each
    channel follows the curve on its own: a brightening curve washes colours out, by about a
    quarter in a test, a darkening one deepens them), "max RGB", "average RGB", "sum RGB",
    "norm RGB", "basic power". They differ mostly in how far vivid colours follow the curve
    ("sum RGB" hardly brightened saturated patches in a test, greys always follow fully). Given
    alone it changes only this, keeping the curve.
    Masks work on it like on any module (module name "rgbcurve"); `set_module("rgb curve", false)`
    switches it off.
    """
    given = {name: points for name, points in (("red", red), ("green", green), ("blue", blue)) if points is not None}
    if all_channels is not None or preserve_colors is not None:
        if given:
            return {"ok": False, "error": "bad_arguments",
                    "message": "all_channels and preserve_colors are for one curve on all channels; they cannot be "
                               "combined with red, green or blue in the same call"}
        linked = None
        if all_channels is not None:
            try:
                linked = curves.clean_points(all_channels)
            except ValueError as exc:
                return {"ok": False, "error": "bad_points", "message": f"all_channels: {exc}"}
        if not isinstance(interpolation, str) or interpolation not in curves.INTERPOLATIONS:
            return {"ok": False, "error": "bad_interpolation",
                    "message": f"interpolation must be one of {sorted(curves.INTERPOLATIONS)}"}
        if preserve_colors is not None and preserve_colors not in curves.PRESERVE:
            return {"ok": False, "error": "bad_preserve_colors",
                    "message": f"preserve_colors must be one of {curves.PRESERVE}"}
        enabled = _guard(lambda: bridge.call("set_module_op", curves.RGB_OPERATION, True))
        if not enabled.get("ok"):
            return enabled
        reply = _sidecar_edit(lambda sidecar, _geometry: curves.write_rgb_linked(
            sidecar, linked, interpolation, preserve_colors))
        if reply.get("ok") and linked and any(y1 < y0 for (_x0, y0), (_x1, y1) in zip(linked, linked[1:])):
            reply["result"]["warning"] = "the curve goes down between two points, which inverts those tones"
        return reply
    if not given:
        return _sidecar_edit(lambda sidecar, _geometry: curves.read_rgb_curve(sidecar), write=False)
    cleaned: dict[str, list[tuple[float, float]]] = {}
    for name, points in given.items():
        try:
            cleaned[name] = curves.clean_points(points)
        except ValueError as exc:
            return {"ok": False, "error": "bad_points", "message": f"{name}: {exc}"}
    if not isinstance(interpolation, str) or interpolation not in curves.INTERPOLATIONS:
        return {"ok": False, "error": "bad_interpolation",
                "message": f"interpolation must be one of {sorted(curves.INTERPOLATIONS)}"}
    # the module has to be in the edit before its settings can be rewritten: switching it on puts it there
    enabled = _guard(lambda: bridge.call("set_module_op", curves.RGB_OPERATION, True))
    if not enabled.get("ok"):
        return enabled
    reply = _sidecar_edit(lambda sidecar, _geometry: curves.write_rgb_curve(sidecar, cleaned, interpolation))
    falling = [name for name, points in cleaned.items()
               if any(y1 < y0 for (_x0, y0), (_x1, y1) in zip(points, points[1:]))]
    if reply.get("ok") and falling:
        reply["result"]["warning"] = (f"the {' and '.join(falling)} curve goes down between two points, which "
                                      f"inverts those tones")
    return reply


@mcp.tool()
def lens_correction(find: str = "", lens: str = "", camera: str = "", focal_length: float | None = None,
                    aperture: float | None = None, distance: float | None = None) -> dict[str, Any]:
    """See and choose WHICH LENS darktable's lens correction corrects for. darktable reads camera and
    lens from the photo and looks the pair up in its lens database (Lensfun); when the photo does not
    name its lens (adapted or manual lenses, some cameras) or names it differently, nothing is
    corrected until the lens is chosen by hand, which this tool does.

    - No arguments: report the module's state: method, corrections, the camera and lens it uses,
      focal length, aperture, distance, and whether that camera and lens are in the database.
    - find="tamron 17-50": search the lens database (every word must occur in maker or name); lenses
      that fit the camera's mount come first (`fits_camera`). Changes nothing.
    - lens="<exact name from find>": use this lens. Switches lens correction on with the "Lensfun
      database" method. camera="<exact name>" replaces the camera too (rarely needed).
    - focal_length (mm), aperture (f-number), distance (metres to the subject): correct the shooting
      data the profile is read at, for lenses that do not report it (a manual 50 mm at f/2.8:
      focal_length=50, aperture=2.8).
    Everything else of the module goes through `set_module_params("lens", {...})`: which
    `corrections` to apply (all / only distortion / ...), `correction_method`, `scale`, the manual
    vignette (`vignette_strength`, `vignette_radius`, `vignette_steepness`), TCA overrides; see
    `describe_module("lens")`. `set_module("lens", true/false)` switches it on and off, and
    `show_effect("lens")` shows whether and where it changes the picture.
    """
    data = lens_data.database()
    if isinstance(find, str) and find.strip():
        if data is None:
            return {"ok": False, "error": "no_lens_database", "message": "the Lensfun database was not found",
                    "hint": "Set DARKTABLE_LENSFUN_DIR to the folder with Lensfun's XML files "
                            "(in darktable's install folder: share/lensfun/version_1)."}
        current = _sidecar_edit(lambda sidecar, _geometry: lens_data.read(sidecar, data), write=False)
        known = current.get("result", {}).get("camera", "") if current.get("ok") else ""
        return {"ok": True, "result": lens_data.find_lenses(data, find, camera.strip() or known)}
    changing = bool(lens or camera) or any(v is not None for v in (focal_length, aperture, distance))
    if not changing:
        return _sidecar_edit(lambda sidecar, _geometry: lens_data.read(sidecar, data), write=False)
    if not isinstance(lens, str) or not isinstance(camera, str):
        return {"ok": False, "error": "bad_name", "message": "lens and camera must be names"}
    # the module has to be in the edit before its settings can be rewritten: switching it on puts it there
    enabled = _guard(lambda: bridge.call("set_module_op", lens_data.OPERATION, True))
    if not enabled.get("ok"):
        return enabled
    return _sidecar_edit(lambda sidecar, _geometry: lens_data.write(
        sidecar, data, lens=lens, camera=camera, focal_length=focal_length, aperture=aperture, distance=distance))


@mcp.tool()
def channel_mixer(red: list[float] | None = None, green: list[float] | None = None,
                  blue: list[float] | None = None, grey: list[float] | None = None,
                  colorfulness: list[float] | None = None,
                  brightness: list[float] | None = None) -> dict[str, Any]:
    """Mix the colour channels, or turn the photo black-and-white with chosen channel weights: the
    R, G, B, colorfulness, brightness and gray tabs of darktable's color calibration module.

    grey: [from_red, from_green, from_blue] makes the photo BLACK-AND-WHITE; the numbers say how much
    each colour contributes to the brightness (they are scaled to add up to 1, so overall brightness
    holds). This is how a coloured filter on black-and-white film works: a channel with a high
    number makes things of that colour light, a low or negative one makes them dark. Examples:
    - neutral, as the eye sees brightness: [0.22, 0.72, 0.06]
    - dramatic dark blue sky, light skin (red filter): [0.9, 0.3, -0.2]
    - milder sky, natural skin (orange/yellow filter): [0.5, 0.5, 0.0]
    - light foliage, darker skin and lips (green filter): [0.1, 0.8, 0.1]
    - pale hazy look, dark reds (blue filter): [0.0, 0.2, 0.8]
    grey=[0, 0, 0] returns to colour.
    red / green / blue: [from_red, from_green, from_blue] is what the OUTPUT channel is made of;
    unchanged is red=[1, 0, 0], green=[0, 1, 0], blue=[0, 0, 1]. Keep each row adding up to 1 or
    neutral greys get a colour cast (the result warns). Examples: swap red and blue (infrared-style
    blue sky from a red one): red=[0, 0, 1], blue=[1, 0, 0]; teal-and-orange lean:
    blue=[0, 0.3, 0.7]; stronger separation of colours: red=[1.2, -0.1, -0.1],
    green=[-0.1, 1.2, -0.1], blue=[-0.1, -0.1, 1.2].
    colorfulness: [where_red, where_green, where_blue] makes colours stronger (positive) or weaker
    (negative) depending on which channel is strong there: [0.2, 0.2, 0.2] is more colour everywhere,
    [0, 0, 0.3] mostly in blues and purples, [-0.2, 0, 0] mutes reds, yellows and greens. Greys stay
    grey. Strengthened colours come out a little darker. 0.1-0.3 is usual: 0.2 on all three raised
    the colourfulness of muted test colours by a fifth to a half; 1 is extreme.
    brightness: [where_red, where_green, where_blue] lightens (positive) or darkens (negative) by
    how much of each channel a place has: [0, 0, -0.2] darkens blues most (a deeper sky),
    [0.15, 0, 0] lightens skin and warm tones most. It is not a clean colour selection: greys and
    whites contain all three channels and move as well (use a mask or `color_equalizer` to hit one
    colour only). 0.05-0.2 is usual; 0.1 on all three is a clearly brighter photo, -1 turns it black.
    [0, 0, 0] switches either off.
    Numbers from -2 to 2. A row you do not give is kept. Without arguments the current mix is
    returned and nothing changes. The module's white balance part is not touched. Negative numbers
    can push strong colours below black: look at `get_preview` afterwards. Masks work on it (module
    name "channelmixerrgb"), e.g. black-and-white everywhere but one drawn area.
    """
    given = {name: weights for name, weights in (("red", red), ("green", green), ("blue", blue), ("grey", grey),
                                                 ("colorfulness", colorfulness), ("brightness", brightness))
             if weights is not None}
    if not given:
        return _sidecar_edit(lambda sidecar, _geometry: mixer.read(sidecar), write=False)
    rows: dict[str, list[float]] = {}
    for name, weights in given.items():
        try:
            rows[name] = mixer.clean_weights(name, weights)
        except ValueError as exc:
            return {"ok": False, "error": "bad_weights", "message": str(exc)}
    # the module has to be in the edit before its settings can be rewritten: switching it on puts it there
    enabled = _guard(lambda: bridge.call("set_module_op", mixer.OPERATION, True))
    if not enabled.get("ok"):
        return enabled
    return _sidecar_edit(lambda sidecar, _geometry: mixer.write(sidecar, rows))


@mcp.tool()
def demosaic(method: str | None = None, lmmse_refine: str | None = None,
             dual_threshold: float | None = None) -> dict[str, Any]:
    """Choose how a raw photo's sensor data is turned into full-colour pixels: the method of
    darktable's demosaic module. Raw photos only. The default is right for most photos; change it
    for fine-detail problems seen at 100% (maze patterns, zipper edges, colour moire) or for very
    noisy high-ISO frames.

    method, for the usual Bayer sensors:
    - "RCD" (default): good detail, few artefacts.          - "AMaZE": most fine detail at low ISO, slower.
    - "LMMSE": best for noisy high-ISO photos.               - "VNG4": smooth areas without maze patterns,
    - "PPG": fast, older.                                      softer detail.
    - "RCD (dual)", "AMaZE (dual)": that method in detailed areas, VNG4 in smooth ones.
    - "passthrough (monochrome)": no colour reconstruction, for cameras with the colour filter removed.
    For Fujifilm X-Trans sensors: "Markesteijn 1-pass" (default), "Markesteijn 3-pass" (best, slower),
    "VNG", "frequency domain chroma" (noisy photos), "Markesteijn 3-pass (dual)",
    "passthrough (monochrome)". A method of the other sensor type is refused; the reply's `methods`
    lists the ones this photo can take.
    lmmse_refine (LMMSE only): "basic", "median" (default), "3x median", "refine & medians",
    "2x refine + medians" - more steps clean more noise and cost detail.
    dual_threshold (dual methods only), 0-1, default 0.2: higher sends more of the picture to the
    smooth method.
    Without arguments the current method is returned and nothing changes. The difference shows only
    at pixel level: judge it with `get_preview(region=...)` on a detailed area, not on the whole
    picture. The module's other settings (colour smoothing, match greens, PPG's edge threshold,
    capture sharpening) are in `set_module_params("demosaic", ...)`; darktable hides some of them
    with some methods, and `describe_module("demosaic")` says which.
    """
    if method is None and lmmse_refine is None and dual_threshold is None:
        return _sidecar_edit(lambda sidecar, _geometry: demosaic_module.read(sidecar), write=False)
    enabled = _guard(lambda: bridge.call("set_module_op", demosaic_module.OPERATION, True))
    if not enabled.get("ok"):
        return enabled
    return _sidecar_edit(lambda sidecar, _geometry: demosaic_module.write(sidecar, method, lmmse_refine,
                                                                          dual_threshold))


@mcp.tool()
def rgb_levels(black: float | None = None, grey: float | None = None, white: float | None = None,
               channel: str = "all", preserve_colors: str | None = None) -> dict[str, Any]:
    """Set the black, grey and white points of the photo open in the darkroom: darktable's rgb
    levels module. Stretches a flat photo to full contrast, or removes a colour cast per channel.

    black, white: the input values that become pure black and pure white, 0 to 1. Raising black
    (0.02-0.1) deepens the shadows and cuts haze; lowering white (0.6-0.95) brightens the photo
    until that value is white. Everything below black is clipped. Go in small steps.
    The values are linear light, not the brightness you see: a mid grey is about 0.18, and 0.5
    is already a light tone (188 of 255 on screen), so white=0.5 clips everything lighter.
    grey: where the middle tone sits, between black and white. Halfway between them changes
    nothing; nearer to black brightens the midtones, nearer to white darkens them. It is strong:
    with black 0 and white 1, grey 0.45 or 0.55 is a clear change and 0.3 or 0.7 a drastic one.
    When you move only black or white, grey keeps its relative place between them.
    channel: "all" (one set of points for red, green and blue) or "red", "green", "blue" for that
    channel alone, e.g. channel="blue", white=0.9 strengthens blue in the highlights (less yellow).
    Using one channel makes the three independent; "all" links them again.
    preserve_colors (with "all"): "luminance" (default; colours keep their strength), "none"
    (each channel on its own: brightening then washes colours out, by about a quarter in a
    test), or "max RGB", "average RGB", "sum RGB", "norm RGB", "basic power", which keep the
    colours like "luminance" but brighten a little less.
    A point you do not give is kept. Without black, grey, white and preserve_colors the current
    points are returned and nothing changes. `set_module("rgblevels", false)` switches it off.
    Changing one channel shifts the other two a little on screen. Check the result with
    `get_preview`. Masks work (module "rgblevels").
    """
    if all(value is None for value in (black, grey, white, preserve_colors)):
        return _sidecar_edit(lambda sidecar, _geometry: levels.read(sidecar), write=False)
    try:
        if channel not in levels.CHANNELS:
            raise masks.MaskError("bad_channel", f"channel must be one of {levels.CHANNELS}")
        if preserve_colors is not None and preserve_colors not in levels.PRESERVE:
            raise masks.MaskError("bad_preserve_colors", f"preserve_colors must be one of {levels.PRESERVE}")
        levels.place((0.0, 0.5, 1.0), None, None, None)
        for name, value in (("black", black), ("grey", grey), ("white", white)):
            if value is not None:
                levels._point(name, value)
    except masks.MaskError as exc:
        return {"ok": False, "error": exc.code, "message": str(exc)}
    # the module has to be in the edit before its settings can be rewritten: switching it on puts it there
    enabled = _guard(lambda: bridge.call("set_module_op", levels.OPERATION, True))
    if not enabled.get("ok"):
        return enabled
    return _sidecar_edit(lambda sidecar, _geometry: levels.write(sidecar, channel, black, grey, white, preserve_colors))


@mcp.tool()
def color_zones(select_by: str = "hue", saturation: list | None = None, lightness: list | None = None,
                hue_shift: list | None = None, width: float | None = None,
                strong: bool | None = None) -> dict[str, Any]:
    """Change saturation, lightness or hue only in chosen zones of the picture, with darktable's
    color zones module. The zones are picked by colour (`select_by="hue"`), by how light a place is
    ("lightness") or by how colourful it is ("chroma"). The last two are what no other tool does:
    mute the colour in the shadows, tame only the loudest colours, lift colour in pale areas.

    saturation / lightness / hue_shift: each a list of [at, amount] points, up to 6.
    - `at`: where in the selection the change is strongest. By hue: a place on the colour wheel in
      degrees (0 red, 30 orange, 60 yellow, 120 green, 180 cyan, 240 blue, 300 magenta) or a name:
      red, orange, skin, yellow, lime, green, foliage, teal, cyan, sky, blue, purple, magenta, pink.
      By lightness: 0 (black) to 100 (white). By chroma: 0 (grey) to 100; pale colours are around
      10-25, ordinary ones 30-50, vivid ones 60 and up (few photos have anything above 90).
    - `amount`: saturation in percent of the colour there (-100 removes it, +100 doubles it);
      lightness in EV (-2 to 2; 1 doubles the brightness); hue_shift in degrees (-180 to 180,
      positive turns red towards yellow, yellow towards green, green towards blue).
    The change fades out to nothing `width` away on each side of a point (default 30 degrees by hue,
    15 by lightness or chroma), unless another point is nearer. Examples:
    - deeper, darker sky: select_by="hue", saturation=[["sky", 30]], lightness=[["sky", -0.4]]
    - only orange stays in colour: select_by="hue", saturation=[["orange", 0], [150, -100], [270, -100]], width=60
    - colourless shadows: select_by="lightness", saturation=[[0, -80]], width=25
    - tame only the loudest colours: select_by="chroma", saturation=[[90, -40]], width=40
    - greener, less yellow foliage: select_by="hue", hue_shift=[["foliage", 15]]
    A curve you do not give is kept, as long as `select_by` stays the same (otherwise it is made
    flat, and the reply says so); [] makes a curve flat. Without any curve the current state is
    returned and nothing changes.
    When selecting by hue, lightness and hue changes are applied less to weak colours (greys have no
    real hue): `strong=true` applies them in full, at the risk of blotches in near-grey areas.
    The module works on the finished picture, after the tone mapper. `color_equalizer` is the
    simpler tool for one colour range; use this one for selections by lightness or chroma, for
    several colours at once, or for a chosen width. Masks work on it (module name "colorzones").
    Look at `get_preview` afterwards; `set_module("colorzones", false)` switches it off.
    """
    if not isinstance(select_by, str) or select_by.strip().lower() not in zones.SELECT_BY:
        return {"ok": False, "error": "bad_select_by", "message": f"select_by must be one of {sorted(zones.SELECT_BY)}"}
    select_by = select_by.strip().lower()
    given = {name: points for name, points in (("lightness", lightness), ("saturation", saturation),
                                               ("hue_shift", hue_shift)) if points is not None}
    if strong is not None and not isinstance(strong, bool):
        return {"ok": False, "error": "bad_strong", "message": "strong must be true or false"}
    if not given:
        return _sidecar_edit(lambda sidecar, _geometry: zones.read(sidecar), write=False)
    try:
        span = zones.clean_width(select_by, width)
        cleaned = {name: zones.clean_points(name, select_by, points) for name, points in given.items()}
        for name, points in cleaned.items():
            zones.build_nodes(name, select_by, points, span)
    except ValueError as exc:
        return {"ok": False, "error": "bad_points", "message": str(exc)}
    # the module has to be in the edit before its settings can be rewritten: switching it on puts it there
    enabled = _guard(lambda: bridge.call("set_module_op", zones.OPERATION, True))
    if not enabled.get("ok"):
        return enabled
    return _sidecar_edit(lambda sidecar, _geometry: zones.write(sidecar, select_by, cleaned, span, strong))


def _picture_fingerprint() -> list[int] | None:
    """A coarse copy of darktable's current picture, to tell whether an edit changed anything."""
    import io
    from PIL import Image as PILImage
    try:
        with PILImage.open(io.BytesIO(_render_preview(256))) as picture:
            return list(picture.convert("RGB").resize((24, 24)).tobytes())
    except Exception:  # noqa: BLE001 - only a check; never let it break the edit
        return None


@mcp.tool()
def apply_lut(file: str = "", search: str = "", color_space: str = "sRGB",
              interpolation: str = "tetrahedral") -> dict[str, Any]:
    """Give the photo a colour look from a LUT file (film emulations, cinematic grades, creative
    looks): darktable's LUT 3D module. Works with .cube, .3dl and .png (HaldCLUT) files.

    darktable only reads LUTs from inside ONE folder, its "3D lut root folder" (preferences >
    processing). This tool finds that folder from darktable's settings or the DARKTABLE_LUT_DIR
    environment variable; if neither is set it says how to set it up.
    - No arguments: the LUT folder, the files in it, and the LUT the photo uses now.
    - search="kodak": only the files whose path contains every word.
    - file="<path as listed>": apply that LUT (replaces the one in use) and switch the module on.
    color_space: the colour space the LUT was MADE for; nearly every downloadable look is "sRGB"
    (default). Others: "Adobe RGB", "gamma Rec709 RGB", "linear Rec709 RGB", "linear Rec2020 RGB",
    "linear ProPhoto RGB". The wrong one gives washed-out or harsh colours.
    interpolation: "tetrahedral" (default, best), "trilinear", "pyramid".
    The LUT acts after the tone mapper, on the finished picture. A look that is too strong can be
    dialled back with `set_blend("lut3d", opacity=50)`; masks work on it; `set_module("lut3d",
    false)` removes the look. Look at `get_preview` afterwards. If the result carries a `warning`
    that nothing changed, darktable's own LUT folder is not the one this tool was told.
    """
    folder, source = luts.lut_folder()
    if folder is None or not folder.is_dir():
        message = ("darktable's LUT folder is not set up" if folder is None
                   else f"the LUT folder {folder} (from {source}) does not exist")
        return {"ok": False, "error": "no_lut_folder", "message": message, "hint": luts.NO_FOLDER_HINT}
    if not isinstance(file, str) or not file.strip():
        current = _sidecar_edit(lambda sidecar, _geometry: luts.read(sidecar), write=False)
        listing = luts.list_luts(folder, search if isinstance(search, str) else "")
        listing["folder_from"] = source
        listing["in_use"] = current["result"] if current.get("ok") else None
        return {"ok": True, "result": listing}
    if color_space not in luts.COLOR_SPACES:
        return {"ok": False, "error": "bad_color_space", "message": f"color_space must be one of {luts.COLOR_SPACES}"}
    if interpolation not in luts.INTERPOLATIONS:
        return {"ok": False, "error": "bad_interpolation",
                "message": f"interpolation must be one of {luts.INTERPOLATIONS}"}
    try:
        relative = luts.resolve(folder, file)
    except masks.MaskError as exc:
        return {"ok": False, "error": exc.code, "message": str(exc), **({"hint": exc.hint} if exc.hint else {})}
    # switch a LUT already in use off first, so that "before" is the picture without any look
    enabled = _guard(lambda: bridge.call("set_module_op", luts.OPERATION, False))
    if not enabled.get("ok"):
        return enabled
    before = _picture_fingerprint()
    enabled = _guard(lambda: bridge.call("set_module_op", luts.OPERATION, True))
    if not enabled.get("ok"):
        return enabled
    reply = _sidecar_edit(lambda sidecar, _geometry: luts.write(sidecar, relative, color_space, interpolation))
    if reply.get("ok"):
        after = _picture_fingerprint()
        if before is not None and after is not None and max(abs(a - b) for a, b in zip(before, after)) <= 1:
            reply["result"]["warning"] = (
                f"the picture did not change. darktable's own '3D lut root folder' is probably not {folder} "
                f"(this tool took that from {source}); set it in darktable's preferences > processing and "
                f"restart darktable. (A LUT that changes nothing, or a file darktable could not read, would "
                f"look the same.)")
    return reply


@mcp.tool()
def add_frame(size_percent: float | None = None, color: Any = None, aspect: Any = None,
              position: list[float] | None = None, line_percent: float | None = None,
              line_color: Any = None, line_offset: float | None = None) -> dict[str, Any]:
    """Put a coloured border around the photo (a white gallery mat, a black frame, a square canvas
    for social media): darktable's framing module. The border is added OUTSIDE the picture, so the
    exported image gets bigger; nothing is cropped.

    size_percent: border width, roughly in percent of the photo's shorter side (0-50; 5-10 is a
      normal mat; measured: 10 gave a border of 8% of the shorter side). When an `aspect` forces
      a shape, this is the width of the narrowest border.
    color: "white" (default), "black", "grey", "light grey", "dark grey", "cream", "#rrggbb" or
      [r, g, b] with 0-255.
    aspect: the shape of the OUTER frame. "border" (default): the same border on all four sides.
      "image": shaped like the photo. A ratio like "1:1" (square), "4:5", "3:2", "16:9" (up to 3:1):
      the photo is set into a frame of that shape, e.g. a landscape photo on a square canvas.
    position: [horizontal, vertical], where the photo sits in the frame when the borders differ;
      [0.5, 0.5] centred (default), [0.5, 0.4] a little above centre as on a classic mat.
    line_percent: a thin decorative line inside the border, its thickness in percent of the border
      width (0 = none, 2-5 is fine); line_color as `color` (default black); line_offset 0-1: 0 the
      line touches the photo, 1 it runs at the outer edge (default 0.5).
    A setting you do not give is kept. Without arguments the current frame is returned and nothing
    changes. `set_module("framing", false)` removes the frame. Add the frame LAST: it changes the
    picture's size, so positions for masks, crops and measurements then refer to the framed
    picture. Look at `get_preview` afterwards.
    """
    try:
        settings = borders.clean(size_percent, color, aspect, position, line_percent, line_color, line_offset)
    except ValueError as exc:
        return {"ok": False, "error": "bad_setting", "message": str(exc)}
    if not settings:
        return _sidecar_edit(lambda sidecar, _geometry: borders.read(sidecar), write=False)
    # the module has to be in the edit before its settings can be rewritten: switching it on puts it there
    enabled = _guard(lambda: bridge.call("set_module_op", borders.OPERATION, True))
    if not enabled.get("ok"):
        return enabled
    return _sidecar_edit(lambda sidecar, _geometry: borders.write(sidecar, settings))


@mcp.tool()
def add_watermark(text: str | None = None, position: str | None = None, size_percent: float | None = None,
                  color: Any = None, opacity: float | None = None, font: str | None = None,
                  shadow: bool | None = None, offset: list[float] | None = None,
                  rotation: float | None = None, file: str | None = None) -> dict[str, Any]:
    """Put a line of text (a signature, a copyright notice) or a logo on the picture: darktable's
    watermark module. It is rendered into every export of this photo.

    text: the line to show, e.g. "© 2026 Jane Doe".
    position: "bottom right", "bottom left", "bottom", "top left", "top", "top right", "left",
      "right" or "centre". At an edge the mark is set in a little from the border.
    size_percent: width of the mark in percent of the picture's width (1-500; a discreet signature
      is 10-20, a proof overlay across the picture 60-80).
    color: "white", "black", "grey", "#rrggbb" or [r, g, b] with 0-255 (text marks only).
    opacity: 0-100; 30-60 keeps a mark discreet.
    font: a font installed on the computer, e.g. "DejaVu Sans", "DejaVu Serif Bold Italic".
    shadow: true gives the text a soft shadow so it stays readable on mixed backgrounds.
    offset: [x, y] fine position as fractions of the picture, positive = right / down; replaces the
      automatic inset. rotation: degrees, -180 to 180 (e.g. -30 for a diagonal proof mark).
    file: a marker file instead of plain text: one of darktable's own ("darktable.svg",
      "promo.svg", ...) or your own .svg/.png from the `watermarks` folder in darktable's
      configuration folder (the error message names it; no restart needed). A .png is drawn
      as it is, so text, color and font do nothing with it; an .svg takes them only where it
      holds darktable's placeholders. Exports and comparisons draw your own files too.
    A setting you do not give is kept. Without arguments the current watermark is returned and
    nothing changes. `set_module("watermark", false)` removes it. Look at `get_preview` afterwards:
    pick white text on dark corners, black on light ones (`measure_photo` tells).
    """
    try:
        settings = watermarks.clean(text, position, size_percent, color, opacity, font, shadow, offset, rotation, file)
    except ValueError as exc:
        return {"ok": False, "error": "bad_setting", "message": str(exc)}
    if not settings:
        return _sidecar_edit(lambda sidecar, _geometry: watermarks.read(sidecar), write=False)
    # the module has to be in the edit before its settings can be rewritten: switching it on puts it there
    enabled = _guard(lambda: bridge.call("set_module_op", watermarks.OPERATION, True))
    if not enabled.get("ok"):
        return enabled
    return _sidecar_edit(lambda sidecar, _geometry: watermarks.write(sidecar, settings))


def _action_position(operation: str, instance: int) -> tuple[int, dict[str, Any] | None]:
    """Where darktable's action system finds an instance of a module (0 = its preferred one). With
    extra instances even instance 0 is addressed by its place in the pipeline, which the sidecar knows."""
    if not instance and operation not in _extra_instances:
        return 0, None
    found = _sidecar_edit(lambda sidecar, _geometry: {
        "position": masks.action_position(sidecar, operation, instance)}, write=False)
    if not found.get("ok"):
        return 0, found
    return found["result"]["position"], None


@mcp.tool()
@_text_args("mode")
def set_white_balance(mode: str) -> dict[str, Any]:
    """Choose the camera's as-shot white balance or darktable's camera reference preset."""
    name = mode.lower()
    if name not in controls.WHITE_BALANCE_MODES:
        return {"ok": False, "error": "unknown_white_balance",
                "message": f"mode must be one of {sorted(controls.WHITE_BALANCE_MODES)}"}
    return _guard(lambda: bridge.call("set_white_balance", name))


@mcp.tool()
def crop(left: float, top: float, right: float, bottom: float, aspect: str | None = None) -> dict[str, Any]:
    """Crop the photo open in the darkroom. Fractions of the WHOLE (uncropped) photo as displayed:
    left/top = 0 is the top-left corner, right/bottom = 1 the bottom-right; left < right and
    top < bottom. `crop(0, 0, 1, 1)` removes the crop. The numbers always refer to the full frame,
    so calling crop again replaces the previous crop rather than cropping the crop.

    aspect (optional): "3:2", "4:5", "1:1", "16:9" (width:height as displayed; "2:3" is portrait)
    or "original". The result is the largest box of that aspect ratio, centred inside the given
    box (use crop(0, 0, 1, 1, "1:1") for a centred square of the whole photo). The reply reports
    the final box, size in pixels and aspect. Existing masks stay on the same picture content.
    Call `get_preview` afterwards to check the framing; `reset_current` also removes the crop.
    On a photo with a frame (`add_frame`) the numbers still refer to the photo without its border.
    """
    if aspect is not None and not isinstance(aspect, str):
        return {"ok": False, "error": "bad_aspect", "message": "aspect must be text such as '3:2'"}
    def edit(sidecar: masks.Sidecar, geometry: masks.Geometry) -> dict[str, Any]:
        result = framing.set_crop(sidecar, geometry, left, top, right, bottom, aspect)
        if geometry.frame != (0.0, 0.0, 1.0, 1.0):
            result["note"] = ("this photo has a frame (add_frame): the crop's numbers are fractions of the photo "
                              "itself, without the frame's border")
        return result

    return _sidecar_edit(edit)


@mcp.tool()
def straighten(degrees: float, crop_to_fit: bool = True) -> dict[str, Any]:
    """Rotate the photo open in the darkroom by a small angle to level a tilted horizon.

    degrees: -10 to 10. Positive turns the picture counter-clockwise on screen (the right side
    rises, the left side drops): use it when the horizon runs downhill to the right. Negative turns
    it clockwise. 0 removes the rotation. Judge the tilt on a `get_preview` first, then confirm.
    crop_to_fit (default true): crops away the empty corners the rotation would otherwise leave,
    keeping the photo's aspect ratio (the picture gets slightly tighter). false keeps the whole
    rotated frame with empty (black) corners.
    Rotation is done by darktable's "rotate and perspective" module; a photo that already has
    perspective correction is refused. Mask positions follow the rotation exactly: `add_mask` and
    `retouch` take positions on the straightened picture (as `get_preview` shows it), and shapes
    placed before the straighten are reported by `list_masks` where they are now drawn. Only a
    custom module order, which the tool then reports in `warnings`, makes positions approximate.
    """
    if not isinstance(crop_to_fit, bool):
        return {"ok": False, "error": "bad_flag", "message": "crop_to_fit must be a boolean"}
    return _sidecar_edit(lambda sidecar, geometry: framing.set_straighten(
        sidecar, geometry, degrees, crop_to_fit))


_TONE_MASK_RANGES = {"exposure": (-4.0, 4.0), "contrast": (-2.0, 2.0)}  # the sliders' soft ranges, EV


def _tone_mask_ev(position: Any, kind: str) -> float | None:
    """A mask slider's value in EV from its 0..1 slider position; None at or past the ends of the
    slider's range (the range stretches there, so the position no longer maps to a value)."""
    low, high = _TONE_MASK_RANGES[kind]
    if isinstance(position, bool) or not isinstance(position, (int, float)) or not 0.0 < position < 1.0:
        return None
    return round(low + position * (high - low), 3)


def _failed(reply: Any) -> bool:
    return not isinstance(reply, dict) or "error" in reply


def _history_params(operation: str) -> tuple[bool, bytes | None]:
    """The parameters of a module as the open photo's history holds them (read from the XMP sidecar after
    darktable flushes the history): (readable, params), with params None when the module is not in the
    edit or is off. `readable` is False when there is no sidecar to read."""
    try:
        info = bridge.call("sidecar_info", timeout=90)
        path = Path(str(info.get("sidecar", ""))) if isinstance(info, dict) else None
        if path is None or not path.is_file():
            return False, None
        item = masks.Sidecar.parse(path.read_text(encoding="utf-8")).latest(operation)
    except Exception:  # noqa: BLE001 - verification is best effort; the caller falls back to a blind second pass
        return False, None
    return True, (item.params if item is not None and item.enabled else None)


def _set_verified(func: str, args: tuple, operation: str, matches) -> Any:
    """Run a bridge call that sets sliders and make sure darktable kept it. Measured: darktable sometimes
    swallows a slider set (it reports the value, but no history entry is written), mostly shortly after the
    darkroom was re-entered (every `get_preview` and sidecar read does that), so the history is read back and
    the call repeated until `matches(params)` holds. Without a readable sidecar it just runs the call twice.
    The waits are here, not in Lua: a sleeping Lua call stalls darktable's redraws."""
    reply: Any = None
    for attempt in range(_SET_ATTEMPTS):
        if attempt:
            time.sleep(_SET_SETTLE_SECONDS)
        reply = bridge.call(func, *args, timeout=60)
        if _failed(reply):
            return reply
        time.sleep(_SET_SETTLE_SECONDS)
        readable, params = _history_params(operation)
        if not readable:
            return bridge.call(func, *args, timeout=60)
        if params is not None and matches(params):
            return reply
    return {"error": "darktable did not keep the setting after several tries (it can ignore a change made "
                     "while it is busy); wait a few seconds and call again",
            "code": "not_applied"}


_SET_SETTLE_SECONDS = 1.6
_SET_ATTEMPTS = 3


def _tone_bands_match(values: list[float]):
    def matches(params: bytes) -> bool:
        if len(params) < 72:
            return False
        stored = struct.unpack("<15f3i", params[:72])[:9]   # the nine bands, -8 EV first, in EV
        return all(abs(a - b) < 0.01 for a, b in zip(stored, values))
    return matches


def _color_params_match(hue: str, saturation: float | None, brightness: float | None, hue_shift: float | None):
    index = list(controls.COLOR_HUES).index(hue)

    def matches(params: bytes) -> bool:
        if len(params) < 128:
            return False
        stored = struct.unpack("<6fi24ff", params[:128])   # 8 saturations, 8 hue shifts (degrees), 8 brightnesses
        return ((saturation is None or abs(stored[7 + index] - saturation) < 0.005)
                and (hue_shift is None or abs(stored[15 + index] - hue_shift) < 0.05)
                and (brightness is None or abs(stored[23 + index] - brightness) < 0.005))
    return matches
_TONE_FIT_ATTEMPTS = 4


def _tone_mask(fit: bool) -> dict[str, Any]:
    """The tone equalizer's mask sliders (as 0..1 positions), after running darktable's auto-adjust wands
    for mask exposure and then mask contrast when `fit`. A wand does nothing while the mask is still
    being computed, so each one is pressed again until its slider moves (it may not move if the mask
    was already centred; that is reported as not moved)."""
    if not fit:
        state = bridge.call("tone_mask_state")
        return state if isinstance(state, dict) else {"error": "unexpected reply from darktable"}
    steps = ("enable", "collapse", "expand", "page")
    result: dict[str, Any] = {}
    for attempt in range(2):
        # Measured: the first fit after a photo is opened can fail outright (the wands never act, most often
        # on raw); preparing again then works. A fit whose exposure wand moved its slider is not repeated.
        for step in steps if attempt == 0 else steps[1:]:  # one call each: darktable's window needs a turn between
            prepared = bridge.call("tone_mask_prepare", step)
            if _failed(prepared):
                return prepared if isinstance(prepared, dict) else {"error": "unexpected reply from darktable"}
            time.sleep(0.5)
        result = _press_tone_wands()
        if _failed(result) or result["exposure_moved"]:
            break
    return result


def _press_tone_wands() -> dict[str, Any]:
    time.sleep(2.0)  # let the mask preview and the graph draw
    state = bridge.call("tone_mask_state")
    if _failed(state):
        return state if isinstance(state, dict) else {"error": "unexpected reply from darktable"}
    moved = {}
    for kind in ("exposure", "contrast"):
        moved[kind] = False
        for _ in range(_TONE_FIT_ATTEMPTS):
            before = state[f"{kind}_position"]
            pressed = bridge.call("tone_mask_press", kind)
            if _failed(pressed):
                return pressed if isinstance(pressed, dict) else {"error": "unexpected reply from darktable"}
            time.sleep(2.2)
            state = bridge.call("tone_mask_state")
            if _failed(state):
                return state if isinstance(state, dict) else {"error": "unexpected reply from darktable"}
            if abs(state[f"{kind}_position"] - before) > 1e-4:
                moved[kind] = True
                break
    return {**state, "exposure_moved": moved["exposure"], "contrast_moved": moved["contrast"]}


@mcp.tool()
def tone_equalizer(shadows: float = 0.0, midtones: float = 0.0, highlights: float = 0.0,
                   auto_mask: bool = True) -> dict[str, Any]:
    """Lighten or darken the dark, middle or bright tones of the photo, with darktable's tone equalizer.

    Each argument is a change in EV (stops), -2 to +2, for one range of the photo's tones: positive
    brightens that range, negative darkens it. The three ranges fade into each other smoothly, so
    "lift the shadows 1 EV, pull the highlights 0.7 EV" is `tone_equalizer(shadows=1, highlights=-0.7)`.
    The tones are changed wherever they sit in the picture, with no mask, and local contrast is kept
    better than with `shadows` / `highlights` (the shadows_highlights module); it cannot pick a place or
    a colour (use `add_parametric_mask` / `add_mask` for that).

    Every call sets ALL ranges: one you leave out goes back to 0, so give the whole change each time;
    `tone_equalizer()` alone flattens the curve. `shadows` also moves the very darkest tones (the
    `tone_blacks` and `tone_deep_shadows` bands) and `highlights` the very brightest (`tone_whites`,
    `tone_speculars`). For finer work set the nine darktable bands with `set_control`:
    `tone_blacks` (-8 EV), `tone_deep_shadows` (-7), `tone_shadows` (-6), `tone_light_shadows` (-5),
    `tone_midtones` (-4), `tone_dark_highlights` (-3), `tone_highlights` (-2), `tone_whites` (-1),
    `tone_speculars` (0 EV); each is -2..2 EV.

    auto_mask (default true): the bands act on a blurred brightness map of the photo, and only do their
    job when that map is spread over the -8..0 EV scale with the photo's middle near -4 EV. This runs
    darktable's own auto-adjust for the map's exposure and contrast first (10 to 35 seconds): without
    it a bright photo's highlights, or a dark photo's shadows, sit outside the bands and the sliders
    seem to do nothing. Pass false to skip the fit on later calls for the same photo (the map stays
    where it was fitted) or to keep a map you set with `tone_mask_exposure` / `tone_mask_contrast`. The
    reply gives the map's `exposure_ev` / `contrast_ev` and whether the fit moved them.

    Lifting one range much more than its neighbour squeezes the tones between them together (they
    stop rising, or swap order). The tool estimates this and refuses such a request, and warns when
    it is close, so lift neighbouring ranges together (shadows and midtones) or by less; a photo
    whose tones are packed into few stops (a large `contrast_ev`) tolerates less. Works on raw and
    JPEG photos; call `get_preview` afterwards to judge the result.
    """
    zones = {"shadows": shadows, "midtones": midtones, "highlights": highlights}
    for name, value in zones.items():
        error = _bad_number(value, name, -controls.TONE_BAND_LIMIT, controls.TONE_BAND_LIMIT)
        if error:
            return error
    if not isinstance(auto_mask, bool):
        return {"ok": False, "error": "bad_auto_mask", "message": "auto_mask must be true or false"}
    values = controls.tone_band_values(zones)

    def run() -> dict[str, Any]:
        mask = _tone_mask(auto_mask)
        if "error" in mask:
            return mask
        exposure = _tone_mask_ev(mask.get("exposure_position"), "exposure")
        contrast = _tone_mask_ev(mask.get("contrast_position"), "contrast")
        position = mask.get("contrast_position")
        spread = contrast if contrast is not None else (  # at the end of the slider's range: assume its extreme
            _TONE_MASK_RANGES["contrast"][1] if isinstance(position, (int, float)) and position >= 1.0
            else _TONE_MASK_RANGES["contrast"][0] if isinstance(position, (int, float)) else 0.0)
        steepest = controls.tone_steepness(values, spread)
        if steepest >= 1.0:
            return {"error": "these values would squeeze the tones together or swap their order: a range is lifted "
                             "or lowered much more than its neighbour"
                             + (f" (the photo's tones are spread over a mask contrast of {contrast:+.1f} EV, "
                                "which makes this worse)" if contrast is not None and contrast > 0.3 else "")
                             + f". Estimated steepness {steepest:.2f}, limit 1. Use smaller values, or move the "
                               "neighbouring range the same way."
                             + (" The mask was fitted; no band was changed." if auto_mask else ""),
                    "code": "tone_curve_too_steep"}
        spec = ";".join(f"{name}={value!r}" for name, value in zip(controls.TONE_BANDS, values))
        done = _set_verified("tone_equalizer", (spec,), "toneequal", _tone_bands_match(values))
        if _failed(done):
            return done if isinstance(done, dict) else {"error": "unexpected reply from darktable"}
        applied = done.get("bands") or {}
        reply: dict[str, Any] = {
            "zones_ev": zones,
            "bands_ev": {name: round(applied[name], 3) for name in controls.TONE_BANDS if name in applied},
            "mask": {"exposure_ev": exposure, "contrast_ev": contrast, "fitted": bool(auto_mask),
                     "exposure_moved": mask.get("exposure_moved"), "contrast_moved": mask.get("contrast_moved")},
            "steepness": round(steepest, 2),
        }
        warnings = []
        if steepest >= 0.6:
            warnings.append("steep change between neighbouring ranges: tones in between are squeezed together "
                            "and may look flat or harsh; use smaller values or check with get_preview")
        if auto_mask and not (mask.get("exposure_moved") or mask.get("contrast_moved")):
            warnings.append("the auto-fit did not move the mask sliders: either the mask was already centred "
                            "or darktable was busy; check with get_preview")
        if warnings:
            reply["warnings"] = warnings
        return reply

    return _guard(run)


@mcp.tool()
def color_equalizer(hue: str, saturation: float | None = None, brightness: float | None = None,
                    hue_shift: float | None = None) -> dict[str, Any]:
    """Change one colour range of the photo (its saturation, brightness and/or hue), with darktable's
    color equalizer. Other colours and greys stay as they are.

    hue: the colour range: red, orange, yellow, green, cyan, blue, lavender or magenta. Plain names
    work too: skin (= orange), sky (= blue), foliage or grass (= green), teal (= cyan), purple or
    violet (= lavender), pink (= magenta).
    saturation: darktable's own percent scale for that colour's saturation, -100 to +100; 0 = unchanged.
    It is not a percent of the colour's chroma: measured on saturated test colours, -50 took the chroma of
    green down by about 80% (raw photo: 70%), of blue by 30% to 60%, and +50 raised red's by about 27%,
    so start with half of what you want and check with `get_preview`.
    brightness: the same scale for that colour's lightness, -100 to +100; 0 = unchanged.
    hue_shift: degrees to rotate that colour, -180 to +180; positive moves it towards the next hue in
    the list above (red -> orange -> yellow ... -> magenta), negative the other way. A saturated colour
    can turn by less than asked (blue +30 turned a test patch by 9 degrees, a blue in a raw photo by 21).
    Give at least one of the three; the ones left out are not touched. Call it once per colour
    range; earlier colours keep their settings. To undo one, pass 0 for each value you changed.
    The change fades smoothly into the neighbouring hues: the next hue on each side moves a good part
    of the way (measured: green -50 also took cyan's chroma down by 30% in a raw photo), hues two or more
    steps away by only a few percent. Greys do not change. Use `saturation` / `vibrance` for the whole
    picture, and `add_parametric_mask` (hue) when only part of the picture in that colour should change.
    The wide-range options of the module are `color_white_level`, `color_threshold`, `color_contrast`,
    `color_hue_curve` (set with `set_control`).

    darktable sometimes ignores a slider change made right after the darkroom was re-entered (each
    `get_preview` does that); this tool reads the edit back and repeats the change until it is kept, so
    it takes a few seconds, and reports `not_applied` if darktable never keeps it. Works on raw and JPEG
    photos; call `get_preview` afterwards.
    """
    if not isinstance(hue, str):
        return {"ok": False, "error": "bad_hue", "message": "hue must be text such as 'green'"}
    name = hue.strip().lower()
    name = controls.COLOR_ALIASES.get(name, name)
    if name not in controls.COLOR_HUES:
        return {"ok": False, "error": "unknown_hue",
                "message": f"'{hue}' is not a colour range. Valid: {list(controls.COLOR_HUES)}; "
                           f"also {sorted(controls.COLOR_ALIASES)}"}
    for label, value, limit in (("saturation", saturation, 100.0), ("brightness", brightness, 100.0),
                                ("hue_shift", hue_shift, 180.0)):
        if value is not None:
            error = _bad_number(value, label, -limit, limit)
            if error:
                return error
    if saturation is None and brightness is None and hue_shift is None:
        return {"ok": False, "error": "nothing_to_set",
                "message": "give at least one of saturation, brightness or hue_shift"}
    # darktable stores saturation and brightness as multipliers (1 = unchanged); its sliders show percent.
    stored_saturation = None if saturation is None else 1.0 + saturation / 100.0
    stored_brightness = None if brightness is None else 1.0 + brightness / 100.0

    def run() -> dict[str, Any]:
        shift = None if hue_shift is None else float(hue_shift)
        done = _set_verified("color_equalizer", (name, stored_saturation, stored_brightness, shift), "colorequal",
                             _color_params_match(name, stored_saturation, stored_brightness, shift))
        if _failed(done):
            return done if isinstance(done, dict) else {"error": "unexpected reply from darktable"}
        applied = done.get("applied") or {}
        reply: dict[str, Any] = {"hue": name}
        if "saturation" in applied:
            reply["saturation_percent"] = round((applied["saturation"] - 1.0) * 100.0, 2)
        if "brightness" in applied:
            reply["brightness_percent"] = round((applied["brightness"] - 1.0) * 100.0, 2)
        if "hue_shift" in applied:
            reply["hue_shift_degrees"] = round(applied["hue_shift"], 2)
        return reply

    return _guard(run)


MAX_RECIPE_STEPS = 50


def _validate_recipe_step(step: Any) -> tuple[str, str, str] | dict[str, Any]:
    if not isinstance(step, dict):
        return {"ok": False, "error": "bad_recipe_step", "message": "each step must be an object"}
    if set(step) == {"control", "value"}:
        name = str(step["control"]).lower()
        if name not in controls.CONTROLS:
            return {"ok": False, "error": "unknown_control", "message": f"unknown control: {name}"}
        try:
            if isinstance(step["value"], bool):
                raise ValueError("bool is not a number")
            value = float(step["value"])
        except (TypeError, ValueError):
            value = float("nan")
        if not controls.math.isfinite(value):
            return {"ok": False, "error": "bad_value", "message": "recipe control value must be finite"}
        return "control", name, repr(value)
    if set(step) == {"module", "enabled"}:
        name = str(step["module"]).lower()
        if name not in controls.MODULES or not isinstance(step["enabled"], bool):
            return {"ok": False, "error": "bad_recipe_step", "message": "module step needs a known module and boolean enabled"}
        return "module", name, "true" if step["enabled"] else "false"
    if "white_balance" in step and len(step) == 1:
        name = str(step["white_balance"]).lower()
        if name not in controls.WHITE_BALANCE_MODES:
            return {"ok": False, "error": "bad_recipe_step", "message": "unknown white balance mode"}
        return "white_balance", name, ""
    return {"ok": False, "error": "bad_recipe_step", "message": "step must be a control, module, or white_balance action"}


@mcp.tool()
def apply_recipe(recipe: str | list, reset: bool = True) -> dict[str, Any]:
    """Apply a named built-in recipe or validated exact steps to the current photo."""
    if isinstance(recipe, str):
        steps = controls.RECIPES.get(recipe.lower())
        if steps is None:
            return {"ok": False, "error": "unknown_recipe",
                    "message": f"'{recipe}' is not a known recipe. Valid: {sorted(controls.RECIPES)}"}
    elif isinstance(recipe, list):
        steps = recipe
    else:
        return {"ok": False, "error": "bad_recipe", "message": "recipe must be a name or a list of steps"}
    if len(steps) > MAX_RECIPE_STEPS:
        return {"ok": False, "error": "too_many_steps",
                "message": f"a recipe may have at most {MAX_RECIPE_STEPS} steps (got {len(steps)})"}
    encoded = []
    for step in steps:
        parsed = _validate_recipe_step(step)
        if isinstance(parsed, dict):
            return parsed
        encoded.append("|".join(parsed))
    if not isinstance(reset, bool):
        return {"ok": False, "error": "bad_reset", "message": "reset must be a boolean"}
    # ";"-separated, not newline: gdbus turns a "\n" escape into a raw newline, which breaks
    # the Lua string literal (seen live on 5.6.2). Step names/values never contain ";".
    # darktable pauses ~0.4 s per step, so scale the call timeout with the recipe length.
    timeout = max(config_module.default_timeout(), 30 + 1.0 * len(encoded))
    return _recipe_result(_guard(lambda: bridge.call("apply_recipe", ";".join(encoded), reset, timeout=timeout)))


@mcp.tool()
def list_recipes() -> dict[str, Any]:
    """List the built-in exact-value recipes available to `apply_recipe`."""
    return {"ok": True, "result": {"recipes": sorted(controls.RECIPES)}}


# ---- WP-B: Headless rendering & culling ----

def _headless_resolve(query_or_path: str) -> dict[str, str] | dict[str, Any]:
    direct = Path(query_or_path).expanduser()
    if direct.is_file():
        return {"filename": str(direct.resolve()), "path": str(direct.resolve().parent)}
    result = bridge.call("list_images", query_or_path, 1)
    images = result.get("images", []) if isinstance(result, dict) else []
    if images:
        return images[0]
    return {"ok": False, "error": "not_found", "message": f"No library image matches '{query_or_path}'."}


def _headless_image_path(image: dict[str, Any]) -> Path:
    filename = Path(str(image.get("filename") or "")).expanduser()
    if filename.is_file() or filename.is_absolute():
        return filename
    directory = Path(str(image.get("path") or "")).expanduser()
    return directory / filename


@mcp.tool()
def export_headless(query_or_path: str, out_path: str, max_size: int = 0,
                    edit_from: str | None = None, overwrite: bool = False) -> dict[str, Any]:
    """Render a library photo with darktable-cli; use edit_from to reuse another frame's XMP."""
    error = (_bad_text(query_or_path, "query_or_path", 4096, required=True)
             or _bad_text(out_path, "out_path", 4096, required=True)
             or _bad_int(max_size, "max_size", 0, 16384))
    if error:
        return error
    output = Path(out_path).expanduser()
    if len(output.name.encode("utf-8", "replace")) > 255:
        return {"ok": False, "error": "bad_out_path", "message": "output file name is longer than 255 bytes"}
    if output.exists() and not overwrite:
        return {"ok": False, "error": "exists", "message": f"output file already exists: {output}",
                "hint": "pass overwrite=True"}
    if output.parent != Path(".") and not output.parent.is_dir():
        return {"ok": False, "error": "bad_path", "message": f"output folder does not exist: {output.parent}",
                "hint": "Create the folder first, or choose an existing one."}
    try:
        raw = _headless_resolve(query_or_path)
        if raw.get("ok") is False:
            return raw
        raw_path = _headless_image_path(raw)
        # Best effort: if this photo is open in a live darkroom, flush its edit to the XMP first.
        # Headless rendering must still work when the GUI is closed or hung, so a bridge
        # failure here only means "nothing live to flush".
        try:
            current_result = bridge.call("get_current_image")
        except DarktableError:
            current_result = None
        current = current_result.get("image", {}) if isinstance(current_result, dict) else {}
        current_path = _headless_image_path(current) if current else None
        if current_path and current_path.resolve() == raw_path.resolve():
            flushed = bridge.call("flush_history")
            if isinstance(flushed, dict) and flushed.get("error"):
                return {"ok": False, "error": "darktable_error", "message": flushed["error"]}
        xmp = None
        if edit_from:
            edit_image = _headless_resolve(edit_from)
            if edit_image.get("ok") is False:
                return edit_image
            xmp = str(_headless_image_path(edit_image)) + ".xmp"
            if not Path(xmp).is_file():
                return {"ok": False, "error": "bad_path", "message": f"XMP sidecar does not exist: {xmp}"}
        from . import headless
        rendered = headless.render(raw_path, output, xmp=xmp, max_size=max_size, overwrite=overwrite)
        return {"ok": True, "result": rendered}
    except Exception as exc:  # noqa: BLE001 - MCP tools return structured failures
        return {"ok": False, "error": "render_error", "message": str(exc),
                "hint": getattr(exc, "output", "")}


@mcp.tool()
def render_proofs(folder: str, out_dir: str, size: int = 900) -> dict[str, Any]:
    """Create small as-shot JPEG proofs for raw photos in a folder, skipping existing proofs."""
    error = _bad_int(size, "size", 16, 16384)
    if error:
        return error
    try:
        from . import headless
        return {"ok": True, "result": headless.render_proofs(folder, out_dir, size=size)}
    except Exception as exc:  # noqa: BLE001 - MCP tools return structured failures
        return {"ok": False, "error": "render_error", "message": str(exc)}


@mcp.tool()
def contact_sheet(paths_or_folder: str | list[str], columns: int = 6) -> Image:
    """Create a labeled contact sheet from image paths or a folder so you can cull the set."""
    from . import headless
    try:
        if isinstance(paths_or_folder, str):
            folder = Path(paths_or_folder).expanduser()
            if not folder.is_dir():
                raise ValueError(f"folder does not exist: {folder}")
            supported = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp"}
            paths = sorted(str(p) for p in folder.iterdir() if p.is_file() and p.suffix.lower() in supported)
        else:
            paths = paths_or_folder
        data = headless.contact_sheet(paths, columns=columns)
        return Image(data=data, format="jpeg")
    except Exception as exc:  # noqa: BLE001 - Image tools must return an image payload
        from PIL import Image as PILImage, ImageDraw
        import io
        canvas = PILImage.new("RGB", (720, 120), "white")
        ImageDraw.Draw(canvas).text((12, 12), f"Contact sheet error: {exc}", fill="black")
        buffer = io.BytesIO()
        canvas.save(buffer, format="JPEG")
        return Image(data=buffer.getvalue(), format="jpeg")


# ---- drawn masks and retouch (sidecar round trip) -----------------------------------------

_OPERATION_NAME = re.compile(r"[a-z0-9_]{1,32}")


def _mask_error(exc: masks.MaskError) -> dict[str, Any]:
    payload = {"ok": False, "error": exc.code, "message": str(exc)}
    if exc.hint:
        payload["hint"] = exc.hint
    return payload


def _operation(module: Any) -> tuple[str | None, dict[str, Any] | None]:
    """Resolve a friendly module name (or darktable's internal one) to the internal name."""
    error = _bad_text(module, "module", 64, required=True)
    if error:
        return None, error
    name = module.strip().lower()
    name = controls.MODULES.get(name, name)
    if not _OPERATION_NAME.fullmatch(name):
        return None, {"ok": False, "error": "unknown_module",
                      "message": f"'{module}' is not a module name. Friendly names: {sorted(controls.MODULES)}; "
                                 "darktable's internal names (e.g. 'exposure', 'colorbalancergb') also work."}
    return name, None


_extra_instances: set[str] = set()   # modules that have extra instances on the photo last read


def _note_extra_instances(sidecar: masks.Sidecar) -> None:
    _extra_instances.clear()
    _extra_instances.update(item.operation for item in sidecar.active_history() if item.multi_priority > 0)


def _sidecar_edit(edit, write: bool = True, with_info: bool = False) -> dict[str, Any]:
    """Flush the open photo's edit to its sidecar, run `edit(sidecar, geometry)` on a copy and
    load the result back into darktable as one undoable step. With `with_info`, `edit` also
    receives darktable's report on the photo (id, filename, size, is_raw) as a third argument."""
    try:
        info = bridge.call("sidecar_info", timeout=90)
        if not isinstance(info, dict) or info.get("error"):
            message = info.get("error") if isinstance(info, dict) else "unexpected reply from darktable"
            return {"ok": False, "error": "darktable_error", "message": message}
        sidecar_path = Path(str(info.get("sidecar", "")))
        if not sidecar_path.is_file():
            return {"ok": False, "error": "no_sidecar", "message": f"no XMP sidecar found at {sidecar_path}",
                    "hint": "Masks are written through the sidecar. In darktable preferences > storage, set "
                            "'write sidecar file for each image' to 'on import' or 'after edit'."}
        sidecar = masks.Sidecar.parse(sidecar_path.read_text(encoding="utf-8"))
        width, height = int(info.get("width") or 0), int(info.get("height") or 0)
        if width <= 0 or height <= 0:
            return {"ok": False, "error": "darktable_error", "message": "darktable did not report the image size"}
        final_w, final_h = int(info.get("final_width") or 0), int(info.get("final_height") or 0)
        swapped = None
        if final_w > 0 and final_h > 0 and width != height and final_w != final_h:
            swapped = (final_w > final_h) != (width > height)
        image_path = Path(str(info.get("path", ""))) / str(info.get("filename", ""))
        geometry = sidecar.geometry(width, height, masks.read_exif_orientation(image_path), swapped)
        _note_extra_instances(sidecar)
        result = edit(sidecar, geometry, info) if with_info else edit(sidecar, geometry)
        _note_extra_instances(sidecar)
        if write:
            fd, tmp = tempfile.mkstemp(suffix=".xmp", prefix="dtmcp_masks_")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(sidecar.to_text())
                applied = bridge.call("apply_sidecar", Path(tmp).as_posix(), timeout=90)
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            if isinstance(applied, dict) and applied.get("error"):
                return {"ok": False, "error": "darktable_error", "message": applied["error"]}
        result["image"] = info.get("filename")
        return {"ok": True, "result": result}
    except masks.MaskError as exc:
        return _mask_error(exc)
    except Exception as exc:  # noqa: BLE001 - tools must never raise; report instead
        return _error_payload(exc)


def _bad_instance(instance: Any) -> dict[str, Any] | None:
    return _bad_int(instance, "instance", 0, masks.MAX_INSTANCE)


@mcp.tool()
def add_module_instance(module: str, name: str = "", settings: dict | None = None) -> dict[str, Any]:
    """Add a second (third, ...) instance of a module, so one module can do two local jobs.

    A module carries one mask, so "brighten the face AND darken the sky" needs two exposure
    instances: the first brightens the face, the second darkens the sky, each with its own mask.
    The new instance starts as a copy of the module's first instance (its current settings), switched
    on, with blending at its default (no mask, opacity 100), and runs right after the existing ones.
    The module must already be part of the edit (set one of its controls first). Returns the new
    `instance` number (1 for the first extra one); pass it as `instance=` to `add_mask`,
    `add_parametric_mask`, `set_blend`, `clear_mask` and `set_control`. (`adjust`, `apply_look` and
    recipes still act on one instance only, the one darktable last used: avoid them while a module
    has extra instances.)
    Not available for modules darktable runs once (white balance, input/output colour profile, crop,
    orientation, demosaic, ...) or that have no blending.
    - `name`: optional label shown in darktable's module header (default: the instance number).
    - `settings`: optional parameter overrides applied to the new instance. Supported for
      "exposure": {"exposure": EV -18..18, "black": -1..1}. For other modules leave it out and
      change the instance's controls with `set_control(control, value, instance=N)`.
    Example, bright face and darker sky: `set_control("exposure", 0.5)`; `add_mask("exposure",
    [face ellipse])`; `add_module_instance("exposure", settings={"exposure": -0.7})` -> instance 1;
    `add_mask("exposure", [{"type": "gradient", "x": 0.5, "y": 0.4, "rotation": 90}], instance=1)`.
    Check with `get_preview(show_masks=true)`. `remove_module_instance` switches an instance off.
    """
    operation, error = _operation(module)
    if error:
        return error
    error = _bad_text(name, "name", masks.INSTANCE_NAME_MAX)
    if error:
        return error
    return _sidecar_edit(lambda sidecar, _geometry: masks.add_instance(sidecar, operation, name, settings))


@mcp.tool()
def remove_module_instance(module: str, instance: int) -> dict[str, Any]:
    """Switch off an extra instance made with `add_module_instance`, so it no longer affects the photo.

    The instance is disabled rather than deleted (a sidecar edit cannot delete history), so its
    number stays taken; `list_masks` still shows it with `enabled: false`. Instance 0 is the module
    itself: use `set_module` to switch that off."""
    operation, error = _operation(module)
    if error:
        return error
    error = _bad_instance(instance)
    if error:
        return error
    return _sidecar_edit(lambda sidecar, _geometry: masks.remove_instance(sidecar, operation, instance))


@mcp.tool()
def add_mask(module: str, shapes: list[dict], invert: bool = False, replace: bool = False,
             instance: int = 0) -> dict[str, Any]:
    """Limit a module's effect to drawn shapes on the photo open in the darkroom (a local edit).

    Positions are fractions of the picture as shown by `get_preview` (with its frame, when
    `add_frame` put one around it): x 0 = left edge, 1 = right;
    y 0 = top, 1 = bottom. Sizes (radius, feather) are fractions of that picture's width.
    Each shape is an object:
    - {"type": "circle", "x": 0.5, "y": 0.4, "radius": 0.1}
    - {"type": "ellipse", "x": .., "y": .., "radius_x": 0.2, "radius_y": 0.1, "rotation": 0}
      (rotation in degrees, clockwise)
    - {"type": "polygon", "points": [[x, y], [x, y], [x, y], ...]}  (3+ points; straight edges, or
      with `"smooth": true` a closed smooth curve passing through every point, like darktable's own
      path tool: use it to trace a person, an animal or any rounded outline with 6-12 points)
    - {"type": "gradient", "x": 0.5, "y": 0.4, "rotation": 90, "softness": 0.5}
      The line passes through (x, y); the mask fades out towards `rotation` (0 = right,
      90 = down, 180 = left, 270 = up). 90 covers everything above the line (a sky);
      270 covers everything below it (a foreground).
    - {"type": "brush", "points": [[x, y], [x, y], ...], "width": 0.04, "hardness": 0.6}
      A painted stroke: an OPEN line through the 2+ points, `width` wide (fraction of the photo's
      width), curved smoothly through them (`"smooth": false` for straight segments). `hardness`
      (0.05..1) is the share of the width that is fully covered; the rest fades out, so 0.3 is a
      soft brush and 1 a hard edge (a brush has no "feather"). Use it for thin or winding things a
      polygon handles badly: a hairline, a river, a road, a horizon band, a branch, dodging along
      an edge.
    Optional on every shape: "feather" (soft edge width, default 0.02; not for a brush), "opacity"
    (0..1) and "combine" ("union" default, "intersection", "difference", "exclusion") for the 2nd+
    shape. To adjust one shape later use `edit_mask` instead of redrawing the whole mask.

    `module` is the module to restrict, e.g. "exposure", "color_balance", "shadows_highlights"
    (darktable's internal names also work). The module must already be part of the edit: set one
    of its controls first, then mask it. `invert=true` applies the module everywhere except the
    shapes. `replace=true` discards the module's existing mask instead of adding to it.
    `instance` picks which instance of the module is masked: 0 (default) is the module itself, 1, 2, ...
    are the extra instances made by `add_module_instance` (each carries its own mask).
    Always call `get_preview` afterwards to check the mask landed where intended.
    """
    operation, error = _operation(module)
    if error:
        return error
    if not isinstance(invert, bool) or not isinstance(replace, bool):
        return {"ok": False, "error": "bad_flag", "message": "invert and replace must be booleans"}
    error = _bad_instance(instance)
    if error:
        return error
    return _sidecar_edit(lambda sidecar, geometry: masks.add_mask(
        sidecar, operation, shapes, geometry, invert=invert, replace_existing=replace, instance=instance))


@mcp.tool()
def edit_mask(module: str, shape_id: int, changes: dict | None = None, move: list[float] | None = None,
              scale: float | None = None, remove: bool = False, instance: int = 0) -> dict[str, Any]:
    """Adjust or remove ONE shape of a mask without redrawing the rest: nudge it, resize it, soften
    its edge, or delete it. Use it after `get_preview(show_masks=true)` shows a shape slightly off.

    module / instance: whose mask (as for `add_mask`); module "retouch" edits a retouch spot.
    shape_id: the shape's `id` from `list_masks` (it stays the same after an edit).
    move: [dx, dy] to shift the shape, in the same 0..1 preview fractions as positions
    ([0.02, 0] = 2% of the width to the right, [0, -0.05] = 5% of the height up). A heal/clone
    spot's source moves with it.
    scale: a factor on the shape's size about its centre (1.2 = 20% larger, 0.8 = smaller): radius,
    ellipse radii, brush width, and the spread of polygon/brush points. Not for gradients.
    changes: new values for the shape's own keys, exactly as `list_masks` reports them and `add_mask`
    accepts them, e.g. {"radius": 0.12}, {"x": 0.4, "y": 0.3}, {"feather": 0.08}, {"rotation": 30},
    {"softness": 0.2}, {"points": [[...]]}, {"width": 0.05, "hardness": 0.3}, {"opacity": 0.6},
    {"combine": "difference"}; for a heal/clone spot also {"source_x": .., "source_y": ..}.
    `move` and `scale` are applied first, then `changes`. The shape's type cannot change.
    remove=true: delete just this shape (no other arguments); removing the last shape removes the
    mask, as `clear_mask(kind="drawn")` does. For retouch it removes that one spot.

    Every coordinate must stay inside the photo afterwards. A retouch spot's mode, blur radius and
    fill cannot be changed here: remove the spot and add it again with `retouch`. The reply has the
    shape as it is now; check with `get_preview(show_masks=true)`.
    """
    operation, error = _operation(module)
    if error:
        return error
    error = _bad_instance(instance)
    if error:
        return error
    if isinstance(shape_id, bool) or not isinstance(shape_id, int):
        return {"ok": False, "error": "bad_shape_id", "message": "shape_id must be an integer id from list_masks"}
    if not isinstance(remove, bool):
        return {"ok": False, "error": "bad_flag", "message": "remove must be true or false"}
    return _sidecar_edit(lambda sidecar, geometry: masks.edit_mask(
        sidecar, operation, shape_id, geometry, changes=changes, move=move, scale=scale, remove=remove,
        instance=instance))


@mcp.tool()
def clear_mask(module: str, kind: str = "all", instance: int = 0) -> dict[str, Any]:
    """Remove a module's mask so it affects the whole photo again.

    `kind` "all" (default) removes the drawn mask and the parametric (luminance/hue/chroma) mask;
    "drawn" or "parametric" removes just that one and keeps the other. Opacity and blend mode
    (`set_blend`) are kept. Use module "retouch" to remove every retouch spot. `instance` is the
    module instance whose mask is removed (0 = the module itself, see `add_module_instance`)."""
    operation, error = _operation(module)
    if error:
        return error
    if kind not in ("all", "drawn", "parametric"):
        return {"ok": False, "error": "bad_kind", "message": "kind must be 'all', 'drawn' or 'parametric'"}
    error = _bad_instance(instance)
    if error:
        return error
    return _sidecar_edit(lambda sidecar, _geometry: masks.clear_mask(
        sidecar, operation, instance=instance, kind=kind))


@mcp.tool()
def list_masks() -> dict[str, Any]:
    """List the modules on the open photo that carry masks, retouch spots or a changed opacity or
    blend mode. For each: its drawn shapes (positions in the same 0..1 preview coordinates
    `add_mask` uses), its `blend` settings (opacity, blend mode, mask mode, mask refinement) and
    its `parametric` ranges (channel, low, high, soft; a hue range with low > high wraps). Every
    entry has an `instance` number (0 = the module itself; extra instances from `add_module_instance`
    are always listed, with their `name`). A polygon reports `smooth` (true = curved outline). Each
    shape has an `id` (pass it to `edit_mask` to move, resize or remove just that shape), its
    `feather` (or a brush's `width` / `hardness`), `opacity` and `combine`."""
    return _sidecar_edit(masks.list_masks, write=False)


@mcp.tool()
def retouch(spots: list[dict], replace: bool = False) -> dict[str, Any]:
    """Remove blemishes, dust spots or distractions with darktable's retouch module.

    Each spot is a shape (same coordinates as `add_mask`: fractions of the `get_preview` image,
    sizes as fractions of its width) plus a mode:
    - {"x": 0.42, "y": 0.31, "radius": 0.015, "mode": "heal"}
    - {"x": .., "y": .., "radius": .., "mode": "clone", "source_x": 0.5, "source_y": 0.3}
    - {"type": "ellipse" | "polygon" | "brush", ...} work too (not gradient); a brush stroke suits
      a wire, a scratch or a stray hair. Polygon and brush heal/clone spots need source_x/source_y.
    Move, resize or delete a single spot later with `edit_mask("retouch", shape_id, ...)`.
    Modes: "heal" (default; copies texture from the source and blends tone and color to match
    the surroundings — best for skin, sky, dust), "clone" (exact copy of the source area),
    "blur" (softens; optional "blur_radius" 0.1-200), "fill" (flat fill; optional
    "fill_color": [r, g, b] 0..1 and "fill_brightness" -1..1).
    For heal and clone, `source_x`/`source_y` is where the replacement pixels come from: pick a
    clean area of similar texture and lighting close to the spot. If omitted, a point just
    beside the spot is used (reported back) — check it does not contain another object.
    Make the radius slightly larger than the defect. Spots add to existing ones unless
    `replace=true`. Call `get_preview` afterwards to check; `clear_mask("retouch")` removes all.
    """
    if not isinstance(replace, bool):
        return {"ok": False, "error": "bad_flag", "message": "replace must be a boolean"}
    return _sidecar_edit(lambda sidecar, geometry: masks.add_retouch(
        sidecar, spots, geometry, replace_existing=replace))


@mcp.tool()
def set_blend(module: str, opacity: float | None = None, blend_mode: str | None = None,
              mask_feather: float | None = None, mask_blur: float | None = None,
              mask_contrast: float | None = None, mask_brightness: float | None = None,
              instance: int = 0) -> dict[str, Any]:
    """Change how strongly a module's effect is mixed into the photo, and how it is mixed.

    Only the arguments you give change; everything else on the module stays as it is. The module
    must already be part of the edit (set one of its controls first), as for `add_mask`.
    - `opacity` 0-100 (%): 100 = full effect, 50 = half of it, 0 = none. Works with or without a
      mask; a quick way to tone an effect down without changing its control (the mix is done in
      linear light, so exposure +1 EV at 50% comes out near +0.6 EV). Opacity 100 with blend_mode
      "normal" and no mask switches blending off again.
    - `blend_mode`: "normal" (default), "multiply", "screen", "overlay", "softlight", "hardlight",
      "lighten", "darken", "difference", "average", "addition", "subtract". Not every mode exists in
      every module: in scene-referred RGB modules (exposure, color balance rgb, sigmoid, ...) only
      normal, multiply, difference, average, addition and subtract are offered; an unavailable mode
      is refused with the list of valid ones. Look at `get_preview` afterwards: modes other than
      "normal" can change the result drastically.
    - Mask refinement, only for a module that has a mask (`add_mask` / `add_parametric_mask`):
      `mask_feather` 0-250 px (edge-aware softening that follows the photo's edges), `mask_blur`
      0-100 px (plain blur of the mask, for a soft edge), `mask_contrast` -100..100 (positive makes
      the mask edge harder, negative softer), `mask_brightness` -100..100 (positive grows the
      masked area, negative shrinks it). Pixel sizes refer to the full-resolution photo.
    `instance` picks the module instance (0 = the module itself; see `add_module_instance`).
    Returns the module's resulting opacity, blend mode and mask settings.
    """
    operation, error = _operation(module)
    if error:
        return error
    error = _bad_instance(instance)
    if error:
        return error
    return _sidecar_edit(lambda sidecar, _geometry: masks.set_blend(
        sidecar, operation, opacity=opacity, blend_mode=blend_mode, mask_feather=mask_feather,
        mask_blur=mask_blur, mask_contrast=mask_contrast, mask_brightness=mask_brightness,
        instance=instance))


@mcp.tool()
def add_parametric_mask(module: str, channel: str, low: float, high: float, soft: float | None = None,
                        invert: bool = False, replace: bool = False, instance: int = 0) -> dict[str, Any]:
    """Limit a module to a range of tones or colours of the photo (a luminosity or colour mask).

    The mask looks at the module's INPUT picture, so it follows the photo's own tones: "shadows
    only" stays on the shadows wherever they are, with no shape to draw. `channel`:
    - "luminance": brightness 0-100 as an sRGB image shows it (0 black, ~46 mid grey, 100 white;
      anything brighter than white counts as 100). Shadows: low=0, high=30. Highlights: low=70,
      high=100. Midtones: low=35, high=65.
    - "hue": colour-wheel angle 0-360 (0 red, 30 orange/skin, 60 yellow, 120 green, 180 cyan,
      240 blue, 300 magenta). `low` > `high` wraps through red: low=330, high=30 is "the reds".
      Accurate to about 3 degrees for ordinary photographic colours, up to 10 for fully
      saturated ones. Neutral greys have no hue and are selected by ranges that contain cyan
      (~183); combine with a chroma mask (see below) to leave them out.
    - "chroma": colour strength 0-100 (0 neutral grey; ~40 a muted colour; 70+ very saturated).
    `low`..`high` is the fully selected range; `soft` is the width of the fade on each side
    (same units; defaults 10 for luminance and chroma, 15 for hue) so edges do not show.
    `invert=true` selects everything except the range. hue and chroma need a module that blends in
    scene-referred RGB (exposure, color balance rgb, sigmoid, filmic, ...); luminance also works in
    display RGB and Lab modules. Not for modules that work on raw data.
    Each call sets one channel; calls with different channels combine (hue AND chroma: only
    saturated greens), and the same channel again replaces its range. A drawn mask on the module
    is kept and combined: the module then affects only pixels inside the shapes AND in the range.
    `replace=true` first discards all of the module's existing masks, drawn and parametric.
    `instance` picks the module instance (0 = the module itself; see `add_module_instance`).
    Examples: darken only the sky's bright part: exposure -0.7, then
    add_parametric_mask("exposure", "luminance", 60, 100). Cool the shadows: set a colour
    control, then luminance 0..35. Always `get_preview` afterwards; `list_masks` shows the range.
    """
    operation, error = _operation(module)
    if error:
        return error
    if not isinstance(invert, bool) or not isinstance(replace, bool):
        return {"ok": False, "error": "bad_flag", "message": "invert and replace must be booleans"}
    error = _bad_instance(instance)
    if error:
        return error
    return _sidecar_edit(lambda sidecar, _geometry: masks.add_parametric_mask(
        sidecar, operation, channel, low, high, soft, invert=invert, replace_existing=replace,
        instance=instance))


@mcp.tool()
def diagnose() -> dict[str, Any]:
    """Troubleshoot the darktable connection: gdbus path, whether darktable is running, version,
    config directory, and any stale lock files. Call this first when other tools fail."""
    return {"ok": True, "result": bridge.diagnose()}


@mcp.tool()
def darktable_guide() -> str:
    """Return guidance on translating plain-language photo requests into darktable controls."""
    return controls.INTENT_GUIDE


@mcp.tool()
def list_playbooks() -> dict[str, Any]:
    """List the editing playbooks: tested step-by-step workflows (which tools, in what order, starting
    values, what to check in the preview, common mistakes). Read the matching one with `get_playbook`
    BEFORE a local edit, a retouch, a crop, a batch copy or a risky experiment."""
    return {"ok": True, "result": {"playbooks": [
        {"name": pb.name, "use_when": pb.use_when} for pb in playbooks.PLAYBOOKS.values()]}}


@mcp.tool()
def get_playbook(name: str) -> dict[str, Any]:
    """Return one editing playbook by name (see `list_playbooks`): numbered steps naming the exact
    tools and argument patterns, what to look at after each step, starting values and ranges, the
    tools' limits and the common mistakes. Start with `local-edit-basics` for any masked edit."""
    playbook = playbooks.get(name) if isinstance(name, str) else None
    if playbook is None:
        return {"ok": False, "error": "unknown_playbook",
                "message": f"{name!r} is not a playbook. Valid names: {playbooks.names()}"}
    return {"ok": True, "result": {"name": playbook.name, "use_when": playbook.use_when,
                                   "playbook": playbook.body}}


def _register_playbook_prompts() -> None:
    """Offer every playbook as an MCP prompt too (clients that surface prompts list them for the user)."""
    def make(playbook: playbooks.Playbook):
        def prompt() -> str:
            return f"Playbook {playbook.name}: {playbook.use_when}\n\n{playbook.body}"
        return prompt

    for playbook in playbooks.PLAYBOOKS.values():
        mcp.prompt(name=playbook.name, description=playbook.use_when)(make(playbook))


_register_playbook_prompts()


@mcp.resource("darktable://guide")
def guide_resource() -> str:
    """The intent->control guide, also available as a resource."""
    return controls.INTENT_GUIDE


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
