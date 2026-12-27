"""Describe a photo's edit and copy chosen modules from one photo's edit onto another's.

Both work on XMP sidecars parsed by `masks.Sidecar` (darktable's own "selective paste" is a modal
dialog that cannot be scripted). A copy appends one history entry per module to the target, the way
darktable's paste in append mode does: the module's newest active entry on the source is copied
verbatim (params, modversion, blend settings) and, being later in the history, supersedes whatever
the target had for that module. Drawn shapes come along with fresh ids wherever the target already
uses the same ids (ids are not unique across photos, so collisions are the normal case).
"""

from __future__ import annotations

import struct
from typing import Any

from . import controls, masks
from .masks import MaskError

# Pipeline plumbing that is tied to one file's sensor, profile or output stage. Copying these to
# another photo is almost never what anyone means, so they need `allow_technical`.
TECHNICAL = {
    "rawprepare": "sensor black/white levels and crop of the sensor border",
    "demosaic": "raw demosaicing",
    "colorin": "input colour profile",
    "colorout": "output colour profile",
    "gamma": "display encoding",
    "finalscale": "final scaling",
}
# Modules whose result is tied to the frame (pixel size, orientation, lens); allowed when named, with
# a warning when the two photos differ.
GEOMETRY = ("flip", "crop", "clipping", "ashift", "lens", "liquify", "rotatepixels", "scalepixels",
            "enlargecanvas", "borders")

_FRIENDLY = {internal: friendly for friendly, internal in controls.MODULES.items()}
_BUILTIN = "_builtin_"
_INT_MAX = 2**31 - 1


# ---- describing an edit ---------------------------------------------------------------------

def _latest_entries(sidecar: masks.Sidecar) -> dict[tuple[str, int], masks.HistoryItem]:
    latest: dict[tuple[str, int], masks.HistoryItem] = {}
    for item in sidecar.active_history():
        latest[(item.operation, item.multi_priority)] = item
    return latest


def _blend_summary(item: masks.HistoryItem, shape_ids: set[int]) -> tuple[bool | None, bool | None]:
    """(has drawn mask, has parametric mask) for an entry; None when its blend blob is unreadable."""
    if item.blendop_version != masks.BLENDOP_VERSION:
        return None, None
    blend = item.blendop
    if len(blend) != masks._BLEND_SIZE:
        return None, None
    mode = struct.unpack_from("<I", blend, masks._OFF_MASK_MODE)[0]
    group_id = struct.unpack_from("<i", blend, masks._OFF_MASK_ID)[0]
    drawn = bool(mode & masks.MASK_DRAWN) and group_id in shape_ids
    return drawn, bool(mode & masks.MASK_PARAMETRIC)


def _retouch_spots(item: masks.HistoryItem) -> int | None:
    try:
        return len(masks._retouch_unpack(item)[0])
    except MaskError:
        return None


def describe_edit(sidecar: masks.Sidecar) -> dict[str, Any]:
    """The modules of the active history, one row per module instance, in stack order.

    `automatic` marks entries darktable added itself (its `multi_name` starts with `_builtin_`, e.g.
    `_builtin_auto` or `_builtin_scene-referred default`); `technical` marks plumbing modules that
    `copy_modules` refuses without `allow_technical`.
    """
    try:
        shape_ids = {form.id for form in sidecar.forms() if form.is_group}
        forms_known = True
    except MaskError:
        shape_ids, forms_known = set(), False
    rows = []
    for (operation, instance), item in sorted(_latest_entries(sidecar).items(), key=lambda kv: kv[1].num):
        label = item.element.get(masks._DT + "multi_name", "")
        automatic = label.startswith(_BUILTIN)
        drawn, parametric = _blend_summary(item, shape_ids)
        row: dict[str, Any] = {
            "module": operation, "name": _FRIENDLY.get(operation), "instance": instance,
            "selector": f"{operation}:{instance}" if instance else operation,
            "enabled": item.enabled, "drawn_mask": drawn, "parametric_mask": parametric,
            "automatic": automatic, "technical": operation in TECHNICAL, "history_item": item.num}
        if automatic:
            row["preset"] = label[len(_BUILTIN):]
        elif label:
            row["label"] = label
        if operation == "retouch":
            spots = _retouch_spots(item)
            row["spots"] = spots
            row["drawn_mask"] = bool(spots) if spots is not None else drawn
        rows.append(row)
    all_items = sidecar.history_seq.findall(masks._RDF + "li")
    return {"history_end": sidecar.history_end, "history_length": len(all_items),
            "undone_steps": max(0, len(all_items) - sidecar.history_end),
            "modules": rows, "mask_forms_readable": forms_known}


# ---- picking what to copy -------------------------------------------------------------------

def parse_spec(spec: str) -> tuple[str, int | None]:
    """'exposure' -> ('exposure', None): the module with all its enabled instances;
    'exposure:1' -> ('exposure', 1): that one instance (0 is the base instance)."""
    operation, separator, number = str(spec).partition(":")
    if not separator:
        return operation, None
    if not number.isdigit() or int(number) > masks.MAX_INSTANCE:
        raise MaskError("bad_instance", f"'{spec}': after the colon give an instance number from 0 to "
                        f"{masks.MAX_INSTANCE} (0 = the base instance), e.g. 'exposure:1'")
    return operation, int(number)


def plan_items(source: masks.Sidecar, operations: list[str], allow_technical: bool = False
               ) -> list[tuple[masks.HistoryItem, bool]]:
    """What a copy takes from the source: (newest active entry, explicit) pairs in history order.

    A bare module name takes its base instance (even when switched off) and every ENABLED extra
    instance; switched-off extra instances are left behind. `module:N` takes exactly instance N
    (even when switched off) and is `explicit`: on the target it replaces instance N.
    """
    if not operations:
        raise MaskError("no_modules", "name at least one module to copy")
    latest = _latest_entries(source)
    chosen: dict[tuple[str, int], tuple[masks.HistoryItem, bool]] = {}
    for spec in operations:
        operation, only = parse_spec(spec)
        if operation in TECHNICAL and not allow_technical:
            raise MaskError(
                "technical_module", f"'{operation}' ({TECHNICAL[operation]}) is tied to one file and is not "
                "copied between photos by default",
                hint="Pass allow_technical=true only when both photos come from the same camera and you "
                     "mean it. Nothing was changed.")
        found = {instance: item for (op, instance), item in latest.items() if op == operation}
        if not found:
            available = sorted({op for op, _instance in latest} - set(TECHNICAL))
            raise MaskError("module_not_in_source", f"'{operation}' has no entry in the source photo's edit",
                            hint=f"Modules in the source's edit: {available}")
        if only is not None:
            if only not in found:
                raise MaskError("module_not_in_source", f"'{operation}' has no instance {only} in the source "
                                "photo's edit", hint=f"Instances of '{operation}' in the source: {sorted(found)}")
            picks = {only: (found[only], True)}
        else:
            picks = {instance: (item, False) for instance, item in found.items()
                     if instance == 0 or item.enabled}
        if any(instance for instance in picks) and operation in masks.NO_INSTANCES:
            raise MaskError("multiple_instances", f"'{operation}' has extra instances in the source photo, "
                            "which cannot be copied for this module",
                            hint="Use copy_edit to copy the whole edit.")
        for instance, (item, explicit) in picks.items():
            key = (operation, instance)
            chosen[key] = (item, explicit or (key in chosen and chosen[key][1]))
    return sorted(chosen.values(), key=lambda pair: pair[0].num)


def select_items(source: masks.Sidecar, operations: list[str], allow_technical: bool = False
                 ) -> list[masks.HistoryItem]:
    """The source's newest active entries for the named modules, in history order (see `plan_items`)."""
    return [item for item, _explicit in plan_items(source, operations, allow_technical)]


def _forms_or_refuse(sidecar: masks.Sidecar, who: str) -> list[masks.Form]:
    try:
        return sidecar.forms()
    except MaskError as exc:
        raise MaskError(exc.code, f"{who}: {exc}", exc.hint) from exc


def _closure(forms: list[masks.Form], root_ids: list[int], operation: str) -> list[masks.Form]:
    """The forms reachable from `root_ids` (groups and, recursively, their members), source order."""
    by_id = {form.id: form for form in forms}
    wanted: set[int] = set()
    todo = list(root_ids)
    while todo:
        form_id = todo.pop()
        if form_id in wanted:
            continue
        form = by_id.get(form_id)
        if form is None:
            raise MaskError("missing_shape", f"the source's '{operation}' refers to mask shape {form_id}, "
                            "which is not in its sidecar", hint="Open the source photo in darktable and "
                            "touch the mask so the edit is saved again.")
        wanted.add(form_id)
        if form.is_group:
            todo.extend(member[0] for member in form.members())
    return [form for form in forms if form.id in wanted]


def check_technical_fit(operations: list[str], allow_technical: bool,
                        source: tuple[bool, int, int], target: tuple[bool, int, int]) -> None:
    """Even with `allow_technical`, plumbing modules are only copied between like photos.

    `source` and `target` are (is_raw, width, height). Raw and non-raw photos, or different sensor
    sizes, do not share black levels, demosaicing or profiles.
    """
    technical = sorted({parse_spec(op)[0] for op in operations} & set(TECHNICAL))
    if technical and allow_technical and source != target:
        raise MaskError("technical_mismatch", f"{technical} describe one file's sensor or profile, and the two "
                        "photos differ in kind or size",
                        hint="Technical modules are only copied between photos of the same type and size.")


# ---- warnings -------------------------------------------------------------------------------

def frame_warnings(source: masks.Geometry | None, target: masks.Geometry | None,
                   copied: list[masks.HistoryItem], shapes_copied: int) -> list[str]:
    """Warn when frame-bound content is copied between photos of different size or orientation."""
    bound = sorted({item.operation for item in copied if item.operation in GEOMETRY})
    if not shapes_copied and not bound:
        return []
    what = []
    if shapes_copied:
        what.append("drawn shapes")
    if bound:
        what.append("/".join(bound))
    label = " and ".join(what)
    warnings = []
    if source is None or target is None:
        return [f"could not compare the two photos' size and orientation; check {label} with get_preview"]
    if (source.width, source.height) != (target.width, target.height):
        warnings.append(f"the photos differ in size ({source.width}x{source.height} vs "
                        f"{target.width}x{target.height}); {label} are not remapped, so they may land "
                        "in the wrong place. Check with get_preview")
    if source.orientation != target.orientation:
        warnings.append(f"the photos differ in orientation; {label} are not remapped. Check with get_preview")
    if shapes_copied:
        # (an unreadable EXIF orientation is not worth a warning: both photos are then compared as stored)
        warnings.extend(f"target photo: {w}" for w in target.warnings if "could not be read" not in w)
    return warnings


# ---- the copy -------------------------------------------------------------------------------

def _remap_group(form: masks.Form, new_ids: dict[int, int]) -> bytes:
    points = b""
    for shape_id, parent_id, state, opacity in form.members():
        points += masks._group_entry(new_ids.get(shape_id, shape_id), new_ids.get(parent_id, parent_id),
                                     state, opacity)
    return points


def _place_instances(source: masks.Sidecar, target: masks.Sidecar, picks: list[tuple[masks.HistoryItem, bool]]
                     ) -> tuple[list[int], list[tuple[str, int]] | None]:
    """The instance number each picked entry gets on the target, and the target's new module order.

    The base instance (0) always lands on the target's base instance. An extra instance picked by a
    bare module name is ADDED: it keeps its number when the target has no instance with that number,
    else it takes the next free one, so the target's own extra instances are never overwritten. A
    `module:N` pick is explicit and REPLACES the target's instance N (creating it when missing). New
    instances go into the module order right after the module's previous instance, in the order the
    source has them. The order is returned (not None) only when instances were created.
    """
    numbers = [0] * len(picks)
    extras = [i for i, (item, _explicit) in enumerate(picks) if item.multi_priority]
    if not extras:
        return numbers, None
    target_latest = _latest_entries(target)
    order = target.iop_order_list()          # refuses (unsupported_order) a custom or legacy module order
    try:
        source_order = source.iop_order_list()
    except MaskError:
        source_order = []
    position = {pair: index for index, pair in enumerate(source_order)}
    created = False
    for operation in dict.fromkeys(picks[i][0].operation for i in extras):
        if not any(op == operation for op, _n in order):
            raise MaskError("bad_sidecar", f"target photo: '{operation}' is not part of the module order")
        copies_base = any(item.operation == operation and not item.multi_priority for item, _e in picks)
        if not copies_base and (operation, 0) not in target_latest:
            raise MaskError("target_needs_base", f"the target photo has no settings of its own for '{operation}', "
                            "and its base instance is not part of this copy",
                            hint=f"Name '{operation}' (all instances) or '{operation}:0' as well, or change the "
                                 "module on the target first.")
        mine = sorted((i for i in extras if picks[i][0].operation == operation),
                      key=lambda i: (position.get((operation, picks[i][0].multi_priority), 10**6),
                                     picks[i][0].multi_priority))
        taken = {n for (op, n) in target_latest if op == operation} | {n for op, n in order if op == operation} | {0}
        wanted = {picks[i][0].multi_priority for i in mine}
        for i in sorted(mine, key=lambda i: not picks[i][1]):         # explicit picks claim their numbers first
            item, explicit = picks[i]
            number = item.multi_priority
            if not explicit and number in taken:
                number = max(taken | wanted) + 1
            if number > masks.MAX_INSTANCE:
                raise MaskError("too_many_instances", f"the target would need more than {masks.MAX_INSTANCE} "
                                f"instances of '{operation}'", hint="Remove or reuse some of the target's instances.")
            numbers[i] = number
            taken.add(number)
        previous = None
        for i in mine:
            pair = (operation, numbers[i])
            if pair not in order:
                anchor = previous if previous in order else None
                last = max(k for k, entry in enumerate(order) if entry == anchor or (anchor is None and entry[0] == operation))
                order.insert(last + 1, pair)
                created = True
            previous = pair
    return numbers, order if created else None


def copy_modules(source: masks.Sidecar, target: masks.Sidecar, operations: list[str], *,
                 include_masks: bool = True, allow_technical: bool = False,
                 source_geometry: masks.Geometry | None = None,
                 target_geometry: masks.Geometry | None = None) -> dict[str, Any]:
    """Append the named modules' current settings from `source` to `target` (which is modified).

    Raises `MaskError` (and leaves `target` untouched) when a request cannot be honoured.
    """
    picks = plan_items(source, operations, allow_technical)
    items = [item for item, _explicit in picks]
    numbers, new_order = _place_instances(source, target, picks)
    source_forms: list[masks.Form] | None = None
    target_forms = _forms_or_refuse(target, "target photo")

    plans = []                      # (item, blend, retouch rows/tail or None, shapes the entry needs)
    needed: dict[int, masks.Form] = {}
    for item in items:
        try:
            blend = masks._require_blend(item)
        except MaskError as exc:
            raise MaskError(exc.code, f"source photo: {exc}", exc.hint) from exc
        mode = struct.unpack_from("<I", blend, masks._OFF_MASK_MODE)[0]
        group_id = struct.unpack_from("<i", blend, masks._OFF_MASK_ID)[0]
        if mode & masks.MASK_RASTER:
            raise MaskError("raster_mask", f"'{item.operation}' uses a raster mask from another module, which "
                            "cannot be copied on its own", hint="Copy it together with its mask source in "
                            "darktable, or reset its mask first. Nothing was changed.")
        retouch = None
        wants_shapes = False
        if item.operation == "retouch":
            if not include_masks:
                raise MaskError("retouch_needs_masks", "retouch is its drawn spots; it cannot be copied "
                                "without them", hint="Use include_masks=true, or leave retouch out.")
            retouch = masks._retouch_unpack(item)
            wants_shapes = bool(group_id) or bool(retouch[0])
        elif mode & masks.MASK_DRAWN and group_id:
            if include_masks:
                wants_shapes = True
            else:
                combine = struct.unpack_from("<I", blend, masks._OFF_MASK_COMBINE)[0] & ~masks.COMBINE_INVERT_DRAWN
                struct.pack_into("<I", blend, masks._OFF_MASK_MODE, mode & ~masks.MASK_DRAWN)
                struct.pack_into("<I", blend, masks._OFF_MASK_COMBINE, combine)
                struct.pack_into("<i", blend, masks._OFF_MASK_ID, 0)
                masks._collapse_uniform(blend)
        elif group_id:                       # a stale id without a drawn mask must not point at a target shape
            struct.pack_into("<i", blend, masks._OFF_MASK_ID, 0)
        entry_shapes: list[masks.Form] = []
        if wants_shapes:
            if source_forms is None:
                source_forms = _forms_or_refuse(source, "source photo")
            entry_shapes = _closure(source_forms, [group_id] if group_id else [], item.operation)
            if retouch and not {row[0] for row in retouch[0]} <= {form.id for form in entry_shapes}:
                raise MaskError("missing_shape", "the source's retouch spots refer to shapes outside its retouch "
                                "mask group", hint="Open the source photo in darktable and touch a spot so the "
                                "edit is saved again.")
            needed.update((form.id, form) for form in entry_shapes)
        plans.append((item, blend, retouch, entry_shapes))

    shipped = [form for form in (source_forms or []) if form.id in needed]

    # Fresh ids only where the target already uses the id (or an earlier fresh id took it).
    taken = {form.id for form in target_forms}
    new_ids: dict[int, int] = {}
    everything = [*target_forms, *shipped]
    for form in shipped:
        if form.id in taken:
            fresh = target.new_form_id(everything)
            if fresh > _INT_MAX:
                raise MaskError("id_overflow", "no free mask id is available on the target photo")
            new_ids[form.id] = fresh
            everything.append(masks.Form(fresh, form.type, form.name, b"", 0))
    added = [masks.Form(id=new_ids.get(form.id, form.id), type=form.type, name=form.name,
                        points=_remap_group(form, new_ids) if form.is_group else form.points,
                        count=form.count, source=form.source, version=form.version) for form in shipped]
    final_forms = [*target_forms, *added]

    on_target = set(_latest_entries(target))
    replaced = sorted({item.operation for item, number in zip(items, numbers) if (item.operation, number) in on_target})
    copied = []
    for (item, blend, retouch, entry_shapes), number in zip(plans, numbers):
        attributes = masks._entry_attributes(item)
        if number != item.multi_priority:
            attributes["multi_priority"] = str(number)
            if attributes.get("multi_name") == str(item.multi_priority) \
                    and attributes.get("multi_name_hand_edited") != "1":
                attributes["multi_name"] = str(number)           # darktable's automatic label follows the number
        group_id = struct.unpack_from("<i", blend, masks._OFF_MASK_ID)[0]
        if group_id in new_ids:
            struct.pack_into("<i", blend, masks._OFF_MASK_ID, new_ids[group_id])
        if retouch is not None:
            rows, tail = retouch
            if any(row[0] in new_ids for row in rows):
                rows = [(new_ids.get(row[0], row[0]), *row[1:]) for row in rows]
                attributes["params"] = masks.encode_blob(masks._retouch_pack(rows, tail))
        attributes["blendop_params"] = masks.encode_blob(bytes(blend))
        num = target.append_history(attributes, final_forms)
        entry = {"module": item.operation, "instance": number, "history_item": num, "enabled": item.enabled}
        if number != item.multi_priority:
            entry["source_instance"] = item.multi_priority
        if entry_shapes:
            entry["shapes"] = sum(1 for form in entry_shapes if not form.is_group)
        copied.append(entry)

    if new_order is not None:
        target.set_iop_order_list(new_order)
    shapes = sum(1 for form in shipped if not form.is_group)
    warnings = frame_warnings(source_geometry, target_geometry, items, shapes)
    return {"copied": copied, "replaced_on_target": replaced, "shapes_copied": shapes,
            "shape_ids_renumbered": len(new_ids), "include_masks": include_masks, "warnings": warnings}
