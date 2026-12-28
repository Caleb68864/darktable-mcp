"""Offline tests for get_edit and copy_modules (darktable_mcp/history.py and the server tools).

The behaviour asserted here was also measured with real darktable 5.6.0 renders: a copied module
renders identically to the same edit built natively, copied shapes land in the same place, and
colliding mask ids are renumbered without disturbing the target's own shapes.
"""

from __future__ import annotations

import shutil
import struct
import subprocess

import pytest
from PIL import Image

from darktable_mcp import history, masks, server
from tests.test_library import HELPER, LUA, STUB
from tests.test_masks import EXPOSURE, FLIP_AUTO, PLAIN, _entry, _xmp

COLORBALANCE = bytes(8)
SPOT = [{"x": 0.25, "y": 0.375, "radius": 0.03, "mode": "clone", "source_x": 0.35, "source_y": 0.375}]
CIRCLE = [{"type": "circle", "x": 0.75, "y": 0.75, "radius": 0.1}]


def exposure(ev: float) -> bytes:
    return struct.pack("<i4fi", 0, 0.0, ev, 50.0, -4.0, 0)


def photo(*extra: str, ev: float = 0.5, auto: bool = False) -> masks.Sidecar:
    """flip (automatic) + exposure, then whatever `extra` entries are given."""
    entries = [_entry(0, "colorin", bytes(8), 7), _entry(1, "flip", FLIP_AUTO, 2), _entry(2, "exposure", exposure(ev), 6),
               *extra]
    sidecar = masks.Sidecar.parse(_xmp(entries))
    if auto:
        sidecar.history_seq.findall(masks._RDF + "li")[1].set(masks._DT + "multi_name", "_builtin_auto")
    return sidecar


def reparse(sidecar: masks.Sidecar) -> masks.Sidecar:
    return masks.Sidecar.parse(sidecar.to_text())


def with_mask() -> masks.Sidecar:
    sidecar = photo(ev=1.0)
    masks.add_mask(sidecar, "exposure", CIRCLE, PLAIN)
    return reparse(sidecar)


def with_retouch(ev: float = -0.5) -> masks.Sidecar:
    sidecar = photo(ev=ev)
    masks.add_retouch(sidecar, SPOT, PLAIN)
    return reparse(sidecar)


def blend_of(sidecar: masks.Sidecar, operation: str) -> bytes:
    return sidecar.latest(operation).blendop


def mask_id(sidecar: masks.Sidecar, operation: str) -> int:
    return struct.unpack_from("<i", blend_of(sidecar, operation), masks._OFF_MASK_ID)[0]


def ev(sidecar: masks.Sidecar) -> float:
    return struct.unpack_from("<f", sidecar.latest("exposure").params, 8)[0]


# ---- get_edit: describe_edit ----------------------------------------------------------------

def test_describe_edit_marks_automatic_technical_masked_and_retouch():
    sidecar = photo(auto=True)
    masks.add_mask(sidecar, "exposure", CIRCLE, PLAIN)
    masks.add_retouch(sidecar, SPOT, PLAIN)
    edit = history.describe_edit(reparse(sidecar))
    rows = {row["module"]: row for row in edit["modules"]}
    assert edit["history_end"] == 5 and edit["history_length"] == 5 and edit["undone_steps"] == 0
    assert [row["module"] for row in edit["modules"]] == ["colorin", "flip", "exposure", "retouch"]   # stack order
    assert rows["flip"]["automatic"] is True and rows["flip"]["preset"] == "auto"
    assert rows["exposure"]["automatic"] is False and rows["exposure"]["name"] == "exposure"
    assert rows["colorin"]["technical"] is True and rows["exposure"]["technical"] is False
    assert rows["exposure"]["drawn_mask"] is True and rows["exposure"]["parametric_mask"] is False
    assert rows["retouch"]["drawn_mask"] is True and rows["retouch"]["spots"] == 1 and rows["retouch"]["name"] is None
    assert rows["exposure"]["history_item"] == 3     # the newest entry that defines it, not the first


def test_describe_edit_reports_only_the_active_history_and_parametric_masks():
    sidecar = photo()
    masks.add_parametric_mask(sidecar, "exposure", "luminance", 20, 80)
    parametric = history.describe_edit(reparse(sidecar))
    assert next(r for r in parametric["modules"] if r["module"] == "exposure")["parametric_mask"] is True
    undone = reparse(sidecar)
    undone.description.set(masks._DT + "history_end", "2")        # the exposure steps were undone
    edit = history.describe_edit(undone)
    assert [row["module"] for row in edit["modules"]] == ["colorin", "flip"]
    assert edit["history_end"] == 2 and edit["undone_steps"] == 2


def test_describe_edit_survives_unreadable_masks_and_blends():
    old = masks.Sidecar.parse(_xmp([_entry(0, "exposure", exposure(0.0), 6, blendop_version=11)]))
    row = history.describe_edit(old)["modules"][0]
    assert row["drawn_mask"] is None and row["parametric_mask"] is None
    stale = with_mask()
    for el in stale.masks_seq.findall(masks._RDF + "li"):
        el.set(masks._DT + "mask_version", "5")
    edit = history.describe_edit(reparse(stale))
    assert edit["mask_forms_readable"] is False and len(edit["modules"]) == 3


def test_describe_edit_names_a_user_label_and_friendly_names():
    sidecar = photo(_entry(3, "colorbalancergb", COLORBALANCE, 5))
    sidecar.history_seq.findall(masks._RDF + "li")[-1].set(masks._DT + "multi_name", "skin tones")
    row = next(r for r in history.describe_edit(reparse(sidecar))["modules"] if r["module"] == "colorbalancergb")
    assert row["label"] == "skin tones" and row["name"] == "color_balance" and row["automatic"] is False


# ---- copy_modules: the plain case -----------------------------------------------------------

def test_copy_appends_the_sources_entry_verbatim_and_leaves_other_modules_alone():
    source = photo(ev=1.0)
    target = photo(_entry(3, "colorbalancergb", COLORBALANCE, 5), ev=-0.5)
    before = {op: target.latest(op).element.attrib.copy() for op in target.operations()}
    report = history.copy_modules(source, target, ["exposure"])
    assert report["copied"] == [{"module": "exposure", "instance": 0, "history_item": 4, "enabled": True}]
    assert report["replaced_on_target"] == ["exposure"] and report["shapes_copied"] == 0 and report["warnings"] == []
    assert target.history_end == 5 and ev(target) == pytest.approx(1.0)
    copied = target.latest("exposure")
    original = source.latest("exposure")
    for key in ("operation", "modversion", "params", "blendop_version", "blendop_params", "enabled", "multi_name"):
        assert copied.element.get(masks._DT + key) == original.element.get(masks._DT + key)
    assert copied.num == 4                                         # appended, not edited in place
    assert target.latest("colorbalancergb").element.attrib == before["colorbalancergb"]
    assert target.latest("flip").element.attrib == before["flip"]
    assert source.history_end == 3                                  # the source is read-only


def test_copy_adds_a_module_the_target_never_had():
    source = photo(_entry(3, "colorbalancergb", COLORBALANCE, 5))
    target = photo()
    report = history.copy_modules(source, target, ["colorbalancergb"])
    assert report["replaced_on_target"] == [] and target.latest("colorbalancergb").modversion == 5


def test_copy_several_modules_in_source_history_order_and_drops_duplicates_of_a_disabled_state():
    source = photo(_entry(3, "colorbalancergb", COLORBALANCE, 5, enabled=0), ev=2.0)
    target = photo()
    report = history.copy_modules(source, target, ["colorbalancergb", "exposure"])
    assert [c["module"] for c in report["copied"]] == ["exposure", "colorbalancergb"]
    assert target.latest("colorbalancergb").enabled is False        # a disabled module is copied as disabled


def test_copy_uses_the_active_history_not_undone_steps():
    source = photo(_entry(3, "exposure", exposure(3.0), 6))
    source.description.set(masks._DT + "history_end", "3")          # the +3 EV step is undone
    target = photo(ev=0.0)
    history.copy_modules(source, target, ["exposure"])
    assert ev(target) == pytest.approx(0.5)


def test_failed_copy_leaves_the_target_untouched():
    target = photo()
    text = target.to_text()
    for bad in (["sigmoid"], ["rawprepare"], []):
        with pytest.raises(masks.MaskError):
            history.copy_modules(photo(), target, bad)
    assert target.to_text() == text


# ---- masks and id collisions ----------------------------------------------------------------

def test_masked_module_brings_its_shapes_and_renumbers_colliding_ids():
    source, target = with_mask(), with_retouch()
    source_ids = sorted(f.id for f in source.forms())
    target_forms = target.forms()
    assert sorted(f.id for f in target_forms) == source_ids         # the id generator starts alike: collision is normal
    report = history.copy_modules(source, target, ["exposure"])
    target = reparse(target)
    forms = target.forms()
    assert report["shapes_copied"] == 1 and report["shape_ids_renumbered"] == 2
    assert len({f.id for f in forms}) == 4
    for kept in target_forms:                                       # the target's own forms are preserved exactly
        now = next(f for f in forms if f.id == kept.id)
        assert (now.type, now.name, now.points, now.count, now.source) == (kept.type, kept.name, kept.points, kept.count,
                                                                           kept.source)
    group = next(f for f in forms if f.id == mask_id(target, "exposure"))
    assert group.is_group and group.id not in source_ids
    (shape_id, parent_id, _state, _opacity), = group.members()
    assert parent_id == group.id and shape_id not in source_ids
    shape = next(f for f in forms if f.id == shape_id)
    original = next(f for f in source.forms() if not f.is_group)
    assert shape.points == original.points and shape.type == original.type
    assert mask_id(target, "retouch") == next(f.id for f in target_forms if f.is_group)   # retouch still points at its own
    listing = masks.list_masks(target, PLAIN)
    assert [m["module"] for m in listing["modules"]] == ["exposure", "retouch"]


def test_every_appended_entry_carries_the_complete_forms_list():
    source, target = with_mask(), with_retouch()
    history.copy_modules(source, target, ["exposure"])
    target = reparse(target)
    per_entry: dict[int, set[int]] = {}
    for el in target.masks_seq.findall(masks._RDF + "li"):
        per_entry.setdefault(int(el.get(masks._DT + "mask_num")), set()).add(int(el.get(masks._DT + "mask_id")))
    assert len(per_entry[max(per_entry)]) == 4 and len(target.forms()) == 4


def test_ids_that_do_not_collide_are_kept():
    source = with_mask()
    target = photo()
    report = history.copy_modules(source, target, ["exposure"])
    assert report["shape_ids_renumbered"] == 0
    assert sorted(f.id for f in reparse(target).forms()) == sorted(f.id for f in source.forms())


def test_copying_the_same_masked_module_twice_never_reuses_an_id():
    source, target = with_mask(), photo()
    for _ in range(3):
        history.copy_modules(source, target, ["exposure"])
        target = reparse(target)
    ids = [f.id for f in target.forms()]
    assert len(ids) == len(set(ids)) == 6 and all(0 < i < 2**31 for i in ids)
    group = next(f for f in target.forms() if f.id == mask_id(target, "exposure"))
    assert all(member[0] in ids for member in group.members())


def test_retouch_copy_remaps_its_own_shape_table():
    source = with_retouch(ev=0.5)
    target = photo(ev=1.0)
    masks.add_mask(target, "exposure", CIRCLE, PLAIN)
    target = reparse(target)
    target_ids = {f.id for f in target.forms()}
    assert {f.id for f in source.forms()} == target_ids             # collision
    report = history.copy_modules(source, target, ["retouch"])
    target = reparse(target)
    rows, _tail = masks._retouch_unpack(target.latest("retouch"))
    assert report["shapes_copied"] == 1 and report["shape_ids_renumbered"] == 2 and len(rows) == 1
    group = next(f for f in target.forms() if f.id == mask_id(target, "retouch"))
    assert group.id not in target_ids and rows[0][0] == group.members()[0][0] and rows[0][0] not in target_ids
    original_rows, _ = masks._retouch_unpack(source.latest("retouch"))
    assert rows[0][1:] == original_rows[0][1:]                      # algorithm, radius, fill: all verbatim
    spot = next(f for f in target.forms() if f.id == rows[0][0])
    assert spot.type & masks.TYPE_CLONE and spot.source == next(f for f in source.forms() if not f.is_group).source
    assert mask_id(target, "exposure") in target_ids                # the target's own mask is untouched


def test_retouch_copy_without_collision_keeps_the_params_blob_verbatim():
    source, target = with_retouch(), photo()
    history.copy_modules(source, target, ["retouch"])
    assert target.latest("retouch").element.get(masks._DT + "params") == \
        source.latest("retouch").element.get(masks._DT + "params")


def test_include_masks_false_copies_the_module_without_its_drawn_mask():
    source, target = with_mask(), with_retouch()
    report = history.copy_modules(source, target, ["exposure"], include_masks=False)
    target = reparse(target)
    assert report["shapes_copied"] == 0 and len(target.forms()) == 2        # only the target's own forms
    assert mask_id(target, "exposure") == 0
    blend = blend_of(target, "exposure")
    assert struct.unpack_from("<I", blend, masks._OFF_MASK_MODE)[0] == 0 and ev(target) == pytest.approx(1.0)
    assert [m["module"] for m in masks.list_masks(target, PLAIN)["modules"]] == ["retouch"]


def test_include_masks_false_keeps_a_parametric_mask_and_opacity():
    source = photo(ev=1.0)
    masks.add_mask(source, "exposure", CIRCLE, PLAIN)
    masks.set_blend(source, "exposure", opacity=40)
    source = reparse(source)
    target = photo()
    history.copy_modules(source, target, ["exposure"], include_masks=False)
    blend = blend_of(target, "exposure")
    assert struct.unpack_from("<f", blend, masks._OFF_OPACITY)[0] == pytest.approx(40.0)
    mode = struct.unpack_from("<I", blend, masks._OFF_MASK_MODE)[0]
    assert mode & masks.MASK_ENABLED and not mode & masks.MASK_DRAWN and mask_id(target, "exposure") == 0


def test_retouch_is_refused_without_its_masks():
    with pytest.raises(masks.MaskError) as info:
        history.copy_modules(with_retouch(), photo(), ["retouch"], include_masks=False)
    assert info.value.code == "retouch_needs_masks"


def test_a_stale_mask_id_without_a_drawn_mask_is_not_carried_over():
    source = with_mask()
    entry = source.latest("exposure")
    blend = bytearray(entry.blendop)
    struct.pack_into("<I", blend, masks._OFF_MASK_MODE, masks.MASK_ENABLED)      # drawn bit off, id left behind
    entry.element.set(masks._DT + "blendop_params", masks.encode_blob(bytes(blend)))
    target = with_retouch()
    report = history.copy_modules(source, target, ["exposure"])
    assert mask_id(target, "exposure") == 0 and report["shapes_copied"] == 0


def test_raster_masks_are_refused():
    source = photo()
    entry = source.latest("exposure")
    blend = bytearray(entry.blendop)
    struct.pack_into("<I", blend, masks._OFF_MASK_MODE, masks.MASK_ENABLED | masks.MASK_RASTER)
    entry.element.set(masks._DT + "blendop_params", masks.encode_blob(bytes(blend)))
    with pytest.raises(masks.MaskError) as info:
        history.copy_modules(source, photo(), ["exposure"])
    assert info.value.code == "raster_mask"


def test_missing_shapes_are_refused_not_guessed():
    source = with_mask()
    for el in list(source.masks_seq.findall(masks._RDF + "li")):
        if int(el.get(masks._DT + "mask_type")) != masks.TYPE_GROUP:
            source.masks_seq.remove(el)                              # the group stays, its shape is gone
    with pytest.raises(masks.MaskError) as info:
        history.copy_modules(reparse(source), photo(), ["exposure"])
    assert info.value.code == "missing_shape"


# ---- version safety -------------------------------------------------------------------------

def test_source_masks_in_another_version_are_refused_and_nothing_changes():
    source = with_mask()
    for el in source.masks_seq.findall(masks._RDF + "li"):
        el.set(masks._DT + "mask_version", "5")
    target = photo()
    text = target.to_text()
    with pytest.raises(masks.MaskError) as info:
        history.copy_modules(reparse(source), target, ["exposure"])
    assert info.value.code == "unsupported_version" and "source photo" in str(info.value)
    assert target.to_text() == text


def test_target_masks_in_another_version_are_refused_with_the_target_named():
    target = with_retouch()
    for el in target.masks_seq.findall(masks._RDF + "li"):
        el.set(masks._DT + "mask_version", "5")
    with pytest.raises(masks.MaskError) as info:
        history.copy_modules(photo(), reparse(target), ["exposure"])
    assert info.value.code == "unsupported_version" and "target photo" in str(info.value)


@pytest.mark.parametrize("version,size", [(11, 420), (14, 380)])
def test_unsupported_blend_blobs_are_refused(version, size):
    source = masks.Sidecar.parse(_xmp([_entry(0, "exposure", exposure(1.0), 6, blend=bytes(size), blendop_version=version)]))
    with pytest.raises(masks.MaskError) as info:
        history.copy_modules(source, photo(), ["exposure"])
    assert info.value.code == "unsupported_version" and "source photo" in str(info.value)


def test_old_module_versions_are_copied_verbatim_for_darktable_to_upgrade():
    source = masks.Sidecar.parse(_xmp([_entry(0, "exposure", exposure(1.0)[:20], modversion=3)]))
    target = photo()
    history.copy_modules(source, target, ["exposure"])
    assert target.latest("exposure").modversion == 3 and len(target.latest("exposure").params) == 20


# ---- modules that must be named, instances, errors ------------------------------------------

@pytest.mark.parametrize("module", sorted(history.TECHNICAL))
def test_technical_modules_need_allow_technical(module):
    source = masks.Sidecar.parse(_xmp([_entry(0, module, bytes(8), 1)]))
    with pytest.raises(masks.MaskError) as info:
        history.copy_modules(source, photo(), [module])
    assert info.value.code == "technical_module" and "allow_technical" in info.value.hint
    target = photo()
    history.copy_modules(source, target, [module], allow_technical=True)
    assert target.latest(module) is not None


def test_technical_modules_are_only_copied_between_like_photos():
    history.check_technical_fit(["exposure"], True, (True, 10, 10), (False, 99, 99))           # not technical: fine
    history.check_technical_fit(["colorin"], False, (True, 10, 10), (False, 99, 99))           # refused earlier anyway
    history.check_technical_fit(["colorin"], True, (True, 10, 10), (True, 10, 10))
    for target in ((False, 10, 10), (True, 12, 10)):
        with pytest.raises(masks.MaskError) as info:
            history.check_technical_fit(["colorin"], True, (True, 10, 10), target)
        assert info.value.code == "technical_mismatch"


def test_geometry_modules_are_allowed_when_named_and_automatic_ones_too():
    crop = struct.pack("<4f2i", 0.1, 0.1, 0.9, 0.9, -1, -1)
    source = photo(_entry(3, "crop", crop, 3), auto=True)
    target = photo()
    history.copy_modules(source, target, ["crop", "flip"])
    assert target.latest("crop").params == crop and target.latest("flip").element.get(masks._DT + "multi_name") == "_builtin_auto"


def test_missing_modules_are_listed_without_the_technical_ones():
    with pytest.raises(masks.MaskError) as info:
        history.copy_modules(photo(), photo(), ["sigmoid"])
    assert info.value.code == "module_not_in_source" and "exposure" in info.value.hint and "colorin" not in info.value.hint
    with pytest.raises(masks.MaskError) as info:
        history.select_items(photo(), [])
    assert info.value.code == "no_modules"


# ---- extra module instances ----------------------------------------------------------------
# Rendered with real darktable 5.6.0: a source with exposure +1 EV and an instance 1 of -1 EV masked to a
# circle, copied by name onto a second photo, renders the same as the source; onto a target with its own
# instance 1 the copy becomes instance 2 and both survive.

def v7(ev: float, *extra: str) -> masks.Sidecar:
    """Like `photo` but with darktable 5.6's exposure (version 7) and its built-in JPEG module order."""
    entries = [_entry(0, "colorin", bytes(8), 7), _entry(1, "flip", FLIP_AUTO, 2),
               _entry(2, "exposure", struct.pack("<i4f2i", 0, 0.0, ev, 50.0, -4.0, 0, 1), 7), *extra]
    sidecar = masks.Sidecar.parse(_xmp(entries))
    sidecar.description.set(masks._DT + "iop_order_version", "5")
    return reparse(sidecar)


def with_instance(ev1: float = -1.0, masked: bool = True, base: float = 1.0, name: str = "") -> masks.Sidecar:
    sidecar = v7(base)
    masks.add_instance(sidecar, "exposure", name, {"exposure": ev1})
    if masked:
        masks.add_mask(sidecar, "exposure", CIRCLE, PLAIN, instance=1)
    return reparse(sidecar)


def instance_numbers(sidecar: masks.Sidecar) -> list[int]:
    return [number for op, number in sidecar.iop_order_list() if op == "exposure"]


def ev_of(sidecar: masks.Sidecar, instance: int) -> float:
    return struct.unpack_from("<f", sidecar.latest("exposure", instance).params, 8)[0]


def test_a_bare_name_copies_the_base_and_every_enabled_extra_instance_with_its_mask():
    source, target = with_instance(), v7(-0.25)
    report = history.copy_modules(source, target, ["exposure"])
    result = reparse(target)
    assert [c["instance"] for c in report["copied"]] == [0, 1] and "source_instance" not in report["copied"][1]
    assert instance_numbers(result) == [0, 1]
    assert ev_of(result, 0) == pytest.approx(1.0) and ev_of(result, 1) == pytest.approx(-1.0)
    assert result.latest("exposure", 1).multi_name == "1" and report["replaced_on_target"] == ["exposure"]
    group = struct.unpack_from("<i", result.latest("exposure", 1).blendop, masks._OFF_MASK_ID)[0]
    assert any(form.id == group and form.is_group for form in result.forms())
    # the order list is explicit now, and the module order around the instances is unchanged
    assert [name for name, _n in result.iop_order_list() if name != "exposure"] == \
        [name for name in masks.BUILTIN_ORDERS[5] if name != "exposure"]


def test_the_targets_own_extra_instance_is_never_overwritten_by_a_bare_name():
    source = with_instance(ev1=-1.0)
    target = with_instance(ev1=-0.3, masked=False, base=0.0)
    own = target.latest("exposure", 1).params
    report = history.copy_modules(source, target, ["exposure"])
    result = reparse(target)
    assert [(c["instance"], c.get("source_instance")) for c in report["copied"]] == [(0, None), (2, 1)]
    assert instance_numbers(result) == [0, 1, 2]                                  # placed after the target's own
    assert result.latest("exposure", 1).params == own and ev_of(result, 2) == pytest.approx(-1.0)
    assert result.latest("exposure", 2).multi_name == "2" and result.latest("exposure", 2).multi_priority == 2
    again = history.copy_modules(source, target, ["exposure"])                    # adds again: documented
    assert [c["instance"] for c in again["copied"]] == [0, 3]


def test_name_colon_number_replaces_that_instance_and_leaves_the_others():
    source = with_instance(ev1=-1.0)
    target = with_instance(ev1=-0.3, masked=False, base=0.0)
    masks.add_instance(target, "exposure", "mine", {"exposure": 0.2})
    target = reparse(target)
    own_two = target.latest("exposure", 2).params
    report = history.copy_modules(source, target, ["exposure:1"])
    result = reparse(target)
    assert [(c["module"], c["instance"]) for c in report["copied"]] == [("exposure", 1)]
    assert ev_of(result, 0) == pytest.approx(0.0) and ev_of(result, 1) == pytest.approx(-1.0)   # base untouched
    assert result.latest("exposure", 2).params == own_two and instance_numbers(result) == [0, 1, 2]
    assert report["replaced_on_target"] == ["exposure"]
    plain = v7(0.0)                      # instance 0 alone is the old behaviour: no order list
    history.copy_modules(source, plain, ["exposure:0"])
    assert masks._DT + "iop_order_list" not in plain.description.attrib and ev_of(plain, 0) == pytest.approx(1.0)


def test_instances_are_created_in_the_sources_relative_order_with_their_own_numbers():
    source = with_instance()
    masks.add_instance(source, "exposure", "third", {"exposure": 0.5})
    source = reparse(source)
    target = v7(0.5)
    report = history.copy_modules(source, target, ["exposure"])
    assert [c["instance"] for c in report["copied"]] == [0, 1, 2] and instance_numbers(reparse(target)) == [0, 1, 2]
    assert reparse(target).latest("exposure", 2).multi_name == "third"
    explicit = v7(0.5)                                                          # name:N creates it when missing
    history.copy_modules(source, explicit, ["exposure:0", "exposure:2"])
    assert instance_numbers(reparse(explicit)) == [0, 2]


def test_switched_off_extra_instances_stay_behind_unless_named():
    source = with_instance(masked=False)
    masks.remove_instance(source, "exposure", 1)
    source = reparse(source)
    target = v7(0.5)
    report = history.copy_modules(source, target, ["exposure"])
    assert [c["instance"] for c in report["copied"]] == [0] and masks._DT + "iop_order_list" not in target.description.attrib
    named = history.copy_modules(source, target, ["exposure:1"])
    assert named["copied"][0]["instance"] == 1 and named["copied"][0]["enabled"] is False


def test_unprovable_instance_copies_are_refused_and_change_nothing():
    source = with_instance()
    for bad in ("exposure:7", "exposure:x", "exposure:10"):
        with pytest.raises(masks.MaskError) as info:
            history.copy_modules(source, v7(0.5), [bad])
        assert info.value.code in ("module_not_in_source", "bad_instance")
    bare = v7(0.5, _entry(3, "colorbalancergb", COLORBALANCE, 5))                   # no exposure entry on the target
    for element in [li for li in bare.history_seq.findall(masks._RDF + "li")
                    if li.get(masks._DT + "operation") == "exposure"]:
        bare.history_seq.remove(element)
    with pytest.raises(masks.MaskError) as info:                                    # name:N without the base on the target
        history.copy_modules(source, bare, ["exposure:1"])
    assert info.value.code == "target_needs_base" and "exposure:0" in info.value.hint
    legacy = photo()                                                                 # no known module order
    with pytest.raises(masks.MaskError) as info:
        history.copy_modules(source, legacy, ["exposure"])
    assert info.value.code == "unsupported_order" and ev(legacy) == pytest.approx(0.5)
    crowded = v7(0.5)
    for _ in range(9):
        masks.add_instance(crowded, "exposure")
    with pytest.raises(masks.MaskError) as info:
        history.copy_modules(source, crowded, ["exposure"])
    assert info.value.code == "too_many_instances"


def test_modules_that_cannot_have_instances_are_still_refused():
    source = photo(_entry(3, "crop", struct.pack("<4f2i", 0.1, 0.1, 0.9, 0.9, -1, -1), 3))
    extra = masks._entry_attributes(source.latest("crop"))
    extra.update(multi_priority="1")
    source.append_history(extra, [])
    with pytest.raises(masks.MaskError) as info:
        history.copy_modules(reparse(source), v7(0.5), ["crop"])
    assert info.value.code == "multiple_instances" and "copy_edit" in info.value.hint


def test_get_edit_lists_instances_as_separate_rows_with_a_selector():
    rows = [r for r in history.describe_edit(with_instance(name="sky"))["modules"] if r["module"] == "exposure"]
    assert [(r["instance"], r["selector"]) for r in rows] == [(0, "exposure"), (1, "exposure:1")]
    assert rows[1]["label"] == "sky" and rows[1]["drawn_mask"] is True and rows[0]["drawn_mask"] is False


# ---- warnings -------------------------------------------------------------------------------

def test_shapes_between_different_sized_or_oriented_frames_warn_without_remapping():
    source, target = with_mask(), photo()
    big = masks.Geometry(3000, 2000)
    report = history.copy_modules(source, target, ["exposure"], source_geometry=PLAIN, target_geometry=big)
    assert "differ in size (1200x800 vs 3000x2000)" in report["warnings"][0] and "not remapped" in report["warnings"][0]
    assert reparse(target).forms()[0].points == source.forms()[0].points             # untouched
    turned = masks.Geometry(1200, 800, 5)
    report = history.copy_modules(source, photo(), ["exposure"], source_geometry=PLAIN, target_geometry=turned)
    assert any("orientation" in w for w in report["warnings"])
    same = history.copy_modules(source, photo(), ["exposure"], source_geometry=PLAIN, target_geometry=PLAIN)
    assert same["warnings"] == []


def test_geometry_modules_warn_on_size_difference_but_plain_modules_do_not():
    crop = struct.pack("<4f2i", 0.1, 0.1, 0.9, 0.9, -1, -1)
    source = photo(_entry(3, "crop", crop, 3))
    big = masks.Geometry(3000, 2000)
    warned = history.copy_modules(source, photo(), ["crop"], source_geometry=PLAIN, target_geometry=big)
    assert "crop" in warned["warnings"][0]
    quiet = history.copy_modules(source, photo(), ["exposure"], source_geometry=PLAIN, target_geometry=big)
    assert quiet["warnings"] == []
    unknown = history.copy_modules(with_mask(), photo(), ["exposure"], source_geometry=None, target_geometry=big)
    assert "could not compare" in unknown["warnings"][0]


def test_target_geometry_trouble_is_reported_when_shapes_are_copied():
    target = photo(_entry(3, "ashift", bytes(8), 5))
    geometry = target.geometry(1200, 800, None)
    report = history.copy_modules(with_mask(), target, ["exposure"], source_geometry=PLAIN, target_geometry=geometry)
    assert any("approximate" in w for w in report["warnings"]) and not any("could not be read" in w for w in report["warnings"])


# ---- the tools ------------------------------------------------------------------------------

class Library:
    """A bridge stand-in with a few photos, each with a sidecar on disk."""

    def __init__(self, tmp_path):
        self.dir = tmp_path
        self.photos: dict[int, dict] = {}
        self.applied: list[tuple[int, masks.Sidecar]] = []
        self.calls: list[str] = []
        self.selection: list[int] = []
        self.fail_apply: set[int] = set()
        self.open_id: int | None = None

    def add(self, photo_id: int, name: str, sidecar: masks.Sidecar | None, **info) -> None:
        image = self.dir / name
        Image.new("RGB", (12, 8)).save(image)
        xmp = self.dir / f"{name}.xmp"
        if sidecar is not None:
            xmp.write_text(sidecar.to_text(), encoding="utf-8")
        self.photos[photo_id] = {"id": photo_id, "filename": name, "path": str(self.dir), "sidecar": str(xmp),
                                 "width": 1200, "height": 800, "is_raw": False, "version": 0, **info}

    def info(self, photo_id: int) -> dict:
        return {**self.photos[photo_id], "open_in_darkroom": photo_id == self.open_id}

    def call(self, name, *args, **kwargs):
        self.calls.append(name)
        if name == "edit_source":
            query, image_id = args[0] if args else None, args[1] if len(args) > 1 else None
            matches = [p for p in self.photos if (p == image_id if image_id else query in self.photos[p]["filename"])]
            if not matches:
                return {"error": "no photo matching"}
            if len(matches) > 1:
                return {"error": "2 photos match", "code": "ambiguous_source", "match_count": len(matches),
                        "candidates": [{"id": m} for m in matches]}
            return self.info(matches[0])
        if name == "sidecar_info":
            return self.info(self.open_id) if self.open_id else {"error": "no image open in the darkroom"}
        if name == "selected_edit_targets":
            if not self.selection:
                return {"error": "no photos are selected", "code": "no_selection"}
            return {"count": len(self.selection), "images": [self.info(p) for p in self.selection]}
        if name in ("apply_sidecar", "apply_sidecar_to"):
            photo_id, path = (self.open_id, args[0]) if name == "apply_sidecar" else args
            if photo_id in self.fail_apply:
                return {"error": "darktable could not read the sidecar"}
            parsed = masks.Sidecar.parse(open(path, encoding="utf-8").read())
            self.applied.append((photo_id, parsed))
            self.photos[photo_id]["_applied_path"] = path
            return {"applied": self.photos[photo_id]["filename"]}
        raise AssertionError(name)


@pytest.fixture
def lib(tmp_path, monkeypatch):
    library = Library(tmp_path)
    library.add(1, "src.jpg", with_mask())
    library.add(2, "b.jpg", with_retouch())
    library.add(3, "c.jpg", photo())
    library.add(4, "d.jpg", photo(ev=2.0))
    monkeypatch.setattr(server, "bridge", library)
    return library


def test_get_edit_for_the_open_photo_and_for_an_id(lib):
    lib.open_id = 2
    current = server.get_edit()
    assert current["ok"] and current["result"]["image"] == "b.jpg" and current["result"]["image_id"] == 2
    assert [m["module"] for m in current["result"]["modules"]][-1] == "retouch" and lib.calls == ["sidecar_info"]
    other = server.get_edit(image_id=1)
    assert other["result"]["image"] == "src.jpg" and lib.calls[-1] == "edit_source"
    assert next(m for m in other["result"]["modules"] if m["module"] == "exposure")["drawn_mask"] is True
    assert lib.applied == []                                             # read-only


def test_get_edit_errors_are_structured(lib):
    assert server.get_edit()["error"] == "darktable_error"                  # nothing open
    assert server.get_edit(image_id=0)["error"] == "bad_image_id"
    assert server.get_edit(image_id=True)["error"] == "bad_image_id"
    assert server.get_edit(image_id=99)["ok"] is False
    lib.add(5, "nosidecar.jpg", None)
    missing = server.get_edit(image_id=5)
    assert missing["error"] == "no_sidecar" and "sidecar" in missing["hint"]
    lib.photos[5]["sidecar"] = str(lib.dir / "b.jpg")                   # not XML at all
    assert server.get_edit(image_id=5)["error"] == "bad_sidecar"


def test_copy_modules_onto_the_open_photo(lib):
    lib.open_id = 2
    on_disk = (lib.dir / "b.jpg.xmp").read_text()
    result = server.copy_modules(from_image_id=1, modules=["Exposure"])
    assert result["ok"], result
    assert lib.calls == ["edit_source", "sidecar_info", "apply_sidecar"]
    report = result["result"]
    assert report["source"] == "src.jpg" and report["image"] == "b.jpg" and report["shape_ids_renumbered"] == 2
    (photo_id, applied), = lib.applied
    assert photo_id == 2 and len(applied.forms()) == 4 and ev(applied) == pytest.approx(1.0)
    assert applied.latest("retouch") is not None                           # the target's other modules survive
    import os
    assert not os.path.exists(lib.photos[2]["_applied_path"])               # temp file removed
    assert (lib.dir / "b.jpg.xmp").read_text() == on_disk                   # darktable's own sidecar is left to darktable


def test_copy_modules_by_query_and_friendly_module_names(lib):
    lib.open_id = 3
    lib.photos[3]["sidecar"] = str(lib.dir / "c.jpg.xmp")
    (lib.dir / "src.jpg.xmp").write_text(photo(_entry(3, "colorbalancergb", COLORBALANCE, 5)).to_text(), encoding="utf-8")
    result = server.copy_modules("src.jpg", ["color_balance", "colorbalancergb", "exposure"])
    assert result["ok"] and [c["module"] for c in result["result"]["copied"]] == ["exposure", "colorbalancergb"]


def test_copy_modules_refuses_the_same_photo_and_technical_modules_before_touching_anything(lib):
    lib.open_id = 1
    assert server.copy_modules(from_image_id=1, modules=["exposure"])["error"] == "same_photo"
    lib.open_id = 2
    technical = server.copy_modules(from_image_id=1, modules=["colorin"])
    assert technical["error"] == "technical_module" and "allow_technical" in technical["hint"]
    assert lib.calls.count("sidecar_info") == 1 and lib.applied == []        # only the same_photo attempt reached a target
    assert server.copy_modules(from_image_id=1, modules=["retouch"])["error"] == "module_not_in_source"
    assert lib.applied == []


def test_copy_modules_ambiguous_source_keeps_candidates(lib):
    result = server.copy_modules(".jpg", ["exposure"])
    assert result["ok"] is False and result["error"] == "ambiguous_source" and result["match_count"] == 4
    assert result["candidates"] and lib.applied == []


def test_copy_modules_validates_its_arguments(lib):
    assert server.copy_modules("x")["error"] == "bad_modules"
    assert server.copy_modules("x", [])["error"] == "bad_modules"
    assert server.copy_modules("x", "exposure")["error"] == "bad_modules"
    assert server.copy_modules("x", [5])["error"] == "bad_module"
    assert server.copy_modules("x", ["../etc"])["error"] == "unknown_module"
    assert server.copy_modules("", ["exposure"])["error"] == "bad_query"
    assert server.copy_modules(from_image_id=0, modules=["exposure"])["error"] == "bad_from_image_id"
    for flag in ("all_selected", "include_masks", "allow_technical"):
        assert server.copy_modules("x", ["exposure"], **{flag: "yes"})["error"] == "bad_flag"
    assert server.copy_modules(["x"], ["exposure"])["error"] == "bad_from_query"
    assert lib.calls == []


def test_copy_modules_takes_instance_selectors(lib):
    assert server.copy_modules("x", ["exposure:x"])["error"] == "bad_instance"
    assert server.copy_modules("x", ["exposure:10"])["error"] == "bad_instance"
    assert server.copy_modules("x", ["exposure:-1"])["error"] == "bad_instance"
    lib.add(5, "inst.jpg", with_instance())
    lib.add(6, "empty.jpg", v7(0.0))
    lib.open_id = 6
    result = server.copy_modules(from_image_id=5, modules=["Exposure"])
    assert result["ok"], result
    assert [c["instance"] for c in result["result"]["copied"]] == [0, 1]
    assert instance_numbers(lib.applied[-1][1]) == [0, 1]
    only = server.copy_modules(from_image_id=5, modules=["exposure:1"])
    assert only["ok"] and [c["instance"] for c in only["result"]["copied"]] == [1]
    edit = server.get_edit(image_id=5)["result"]["modules"]
    assert [row["selector"] for row in edit if row["module"] == "exposure"] == ["exposure", "exposure:1"]


def test_copy_modules_to_the_selection_reports_every_photo(lib):
    lib.selection = [1, 2, 3, 4]                                             # the source is skipped
    result = server.copy_modules(from_image_id=1, modules=["exposure"], all_selected=True)
    assert result["ok"], result
    summary = result["result"]
    assert (summary["applied"], summary["failed"]) == (3, 0)
    rows = {r["image"]: r for r in summary["results"]}
    assert rows["src.jpg"]["skipped"] == "this is the source" and all(r["ok"] for r in rows.values())
    assert rows["b.jpg"]["shape_ids_renumbered"] == 2 and rows["c.jpg"]["shape_ids_renumbered"] == 0
    assert [pid for pid, _ in lib.applied] == [2, 3, 4]
    assert all(ev(sidecar) == pytest.approx(1.0) for _pid, sidecar in lib.applied)
    assert lib.calls == ["edit_source", "selected_edit_targets", "apply_sidecar_to", "apply_sidecar_to", "apply_sidecar_to"]


def test_batch_with_a_photo_that_cannot_take_the_edit_applies_nothing(lib):
    lib.selection = [3, 2]
    lib.add(5, "broken.jpg", None)
    lib.selection.append(5)
    result = server.copy_modules(from_image_id=1, modules=["exposure"], all_selected=True)
    assert result["ok"] is False and result["error"] == "no_sidecar" and result["nothing_applied"] is True
    assert result["image"] == "broken.jpg" and "broken.jpg" in result["message"]
    assert lib.applied == []
    old = _xmp([_entry(0, "exposure", exposure(0.0), 6)], version="3")
    (lib.dir / "c.jpg.xmp").write_text(old, encoding="utf-8")
    lib.selection = [2, 3]
    refused = server.copy_modules(from_image_id=1, modules=["exposure"], all_selected=True)
    assert refused["error"] == "unsupported_version" and refused["image"] == "c.jpg" and lib.applied == []


def test_batch_apply_failure_is_reported_per_photo_and_the_rest_still_applied(lib):
    lib.selection = [2, 3, 4]
    lib.fail_apply = {3}
    result = server.copy_modules(from_image_id=1, modules=["exposure"], all_selected=True)
    assert result["ok"] is False and result["error"] == "partial_apply"
    rows = {r["image"]: r for r in result["result"]["results"]}
    assert (result["result"]["applied"], result["result"]["failed"]) == (2, 1)
    assert rows["c.jpg"]["ok"] is False and "could not read" in rows["c.jpg"]["error"]
    assert rows["b.jpg"]["ok"] and rows["d.jpg"]["ok"] and [pid for pid, _ in lib.applied] == [2, 4]


def test_batch_needs_a_selection_and_a_target_other_than_the_source(lib):
    assert server.copy_modules(from_image_id=1, modules=["exposure"], all_selected=True)["error"] == "no_selection"
    lib.selection = [1]
    assert server.copy_modules(from_image_id=1, modules=["exposure"], all_selected=True)["error"] == "no_target"
    assert lib.applied == []


def test_technical_modules_still_need_matching_photos_with_allow_technical(lib):
    source = masks.Sidecar.parse(_xmp([_entry(0, "colorin", bytes(8), 7), _entry(1, "exposure", exposure(1.0), 6)]))
    (lib.dir / "src.jpg.xmp").write_text(source.to_text(), encoding="utf-8")
    lib.photos[3]["is_raw"] = True
    lib.selection = [3, 4]
    mismatch = server.copy_modules(from_image_id=1, modules=["colorin"], all_selected=True, allow_technical=True)
    assert mismatch["error"] == "technical_mismatch" and lib.applied == []
    lib.selection = [4]
    ok = server.copy_modules(from_image_id=1, modules=["colorin"], all_selected=True, allow_technical=True)
    assert ok["ok"] and lib.applied[0][1].latest("colorin") is not None


def test_warnings_reach_the_tool_result_for_a_differently_sized_target(lib):
    lib.selection = [3]
    lib.photos[3].update(width=3000, height=2000)
    result = server.copy_modules(from_image_id=1, modules=["exposure"], all_selected=True)
    assert "differ in size (1200x800 vs 3000x2000)" in result["result"]["results"][0]["warnings"][0]


# ---- the Lua helpers, run under lua5.4 against the stub darktable of test_library ------------

PRELUDE = r"""
local dt = require "darktable"
for _, img in ipairs(dt.database) do
  img.sidecar = img.path .. "/" .. img.filename .. ".xmp"
  img.apply_sidecar = function(self, path) APPLIED[#APPLIED + 1] = self.id .. ":" .. path; return not FAIL_APPLY end
end
APPLIED, FAIL_APPLY = {}, false
dt.gui.views.lighttable = { id = "lighttable" }
"""


def run_lua(tmp_path, call: str, before: str = "", after: str = ""):
    if not LUA:
        pytest.skip("Lua interpreter is not installed")
    import json
    script = tmp_path / "case.lua"
    script.write_text(STUB + PRELUDE + before + f'\ndofile("{HELPER.as_posix()}")\n' + after + f'\nio.write({call})\n', encoding="utf-8")
    done = subprocess.run([LUA, str(script)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


# the photo `index` is open in the darkroom; flushing is recorded instead of switching views
def darkroom(index: int) -> tuple[str, str]:
    return (f'local dt = require "darktable"; FLUSHED = {{}}; DARKROOM_CURRENT = dt.database[{index}]\n'
            "dt.gui.current_view(dt.gui.views.darkroom)",
            "dtmcp._current = DARKROOM_CURRENT\n"
            "dtmcp._with_flushed_history = function(img, fn) FLUSHED[#FLUSHED + 1] = img.id; return fn() end")



pytestmark_lua = pytest.mark.skipif(not LUA, reason="Lua interpreter is not installed")


@pytestmark_lua
def test_lua_edit_source_resolves_one_photo_or_reports_ambiguity(tmp_path):
    exact = run_lua(tmp_path, 'dtmcp._call("edit_source", "b.cr2")')
    assert exact["id"] == 2 and exact["sidecar"] == "/p/b/b.cr2.xmp" and exact["width"] == 100 and exact["height"] == 50
    assert exact["open_in_darkroom"] is False and exact["is_raw"] is False
    assert run_lua(tmp_path, 'dtmcp._call("edit_source", nil, 3)')["filename"] == "c.jpg"
    many = run_lua(tmp_path, 'dtmcp._call("edit_source", ".jpg")')
    assert many["code"] == "ambiguous_source" and many["match_count"] == 3 and "nothing was changed" in many["error"]
    assert [c["id"] for c in many["candidates"]] == [1, 3, 4]
    assert run_lua(tmp_path, 'dtmcp._call("edit_source", "a.jpg", nil, "/p/b")')["id"] == 4
    missing = run_lua(tmp_path, 'dtmcp._call("edit_source", "zzz")')
    assert missing["code"] == "not_found" and "zzz" in missing["error"]


@pytestmark_lua
def test_lua_edit_source_flushes_a_photo_that_is_open_in_the_darkroom(tmp_path):
    before, after = darkroom(2)
    out = run_lua(tmp_path, 'dtmcp._encode({ r = dtmcp._call("edit_source", "b.cr2"), flushed = FLUSHED })', before, after)
    assert out["flushed"] == [2] and '"open_in_darkroom":true' in out["r"]
    other = run_lua(tmp_path, 'dtmcp._encode({ r = dtmcp._call("edit_source", "c.jpg"), flushed = FLUSHED })', before, after)
    assert other["flushed"] == [] and '"open_in_darkroom":false' in other["r"]


@pytestmark_lua
def test_lua_selected_edit_targets_needs_a_selection(tmp_path):
    assert run_lua(tmp_path, 'dtmcp._call("selected_edit_targets")')["code"] == "no_selection"
    chosen = run_lua(tmp_path, 'dtmcp._call("selected_edit_targets")', 'dt.gui.selection({dt.database[3], dt.database[1]})')
    assert chosen["count"] == 2 and [i["id"] for i in chosen["images"]] == [3, 1]
    assert chosen["images"][0]["sidecar"] == "/p/a/c.jpg.xmp"


@pytestmark_lua
def test_lua_apply_sidecar_to_applies_by_id_and_rewrites_the_photos_own_sidecar(tmp_path):
    done = run_lua(tmp_path, 'dtmcp._encode({ r = dtmcp._call("apply_sidecar_to", 3, "/tmp/x.xmp"), applied = APPLIED })')
    assert done["applied"] == ["3:/tmp/x.xmp"] and '"applied":"c.jpg"' in done["r"]
    failed = run_lua(tmp_path, 'dtmcp._call("apply_sidecar_to", 3, "/tmp/x.xmp")', 'FAIL_APPLY = true')
    assert "could not read" in failed["error"]
    assert "no photo with id 99" in run_lua(tmp_path, 'dtmcp._call("apply_sidecar_to", 99, "/tmp/x.xmp")')["error"]
    assert run_lua(tmp_path, 'dtmcp._call("apply_sidecar_to", 3, "")')["error"] == "path required"


@pytestmark_lua
def test_lua_apply_sidecar_to_a_darkroom_photo_goes_through_a_flush(tmp_path):
    before, after = darkroom(3)
    out = run_lua(tmp_path, 'dtmcp._encode({ r = dtmcp._call("apply_sidecar_to", 3, "/tmp/x.xmp"), flushed = FLUSHED })',
                  before, after)
    assert out["flushed"] == [3] and '"applied":"c.jpg"' in out["r"]


def test_copy_edit_refuses_a_source_with_masks_or_instances(monkeypatch):
    from darktable_mcp import server

    calls = []
    monkeypatch.setattr(server, "_local_edit_modules", lambda *a: ["exposure", "exposure:1"])
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: calls.append(a) or {})
    reply = server.copy_edit("a.jpg")
    assert reply["ok"] is False and reply["error"] == "has_local_edits"
    assert reply["modules"] == ["exposure", "exposure:1"] and "copy_modules" in reply["hint"]
    assert calls == []


def test_copy_edit_still_copies_when_the_source_cannot_be_read(monkeypatch):
    from darktable_mcp import server

    calls = []

    def call(name, *args, **kwargs):
        calls.append(name)
        return {"error": "nope"} if name == "edit_source" else {"copied": 1}

    monkeypatch.setattr(server.bridge, "call", call)
    assert server.copy_edit("a.jpg")["ok"] is True
    assert calls == ["edit_source", "copy_edit"]


def test_create_style_warns_when_the_edit_has_masks_or_instances(monkeypatch):
    from darktable_mcp import server

    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: {"created": "Look"})
    monkeypatch.setattr(server, "_current_local_edit_modules", lambda: ["exposure:1", "retouch"])
    reply = server.create_style_from_current("Look")
    assert reply["ok"] is True and reply["not_carried"] == ["exposure:1", "retouch"]
    assert "copy_modules" in reply["warning"]


def test_create_style_is_quiet_for_a_plain_edit_and_when_the_check_fails(monkeypatch):
    from darktable_mcp import server

    calls = []

    def call(name, *args, **kwargs):
        calls.append(name)
        if name == "sidecar_info":
            raise RuntimeError("no sidecar")
        return {"created": "Look"}

    monkeypatch.setattr(server.bridge, "call", call)
    reply = server.create_style_from_current("Look")
    assert reply["ok"] is True and "warning" not in reply and calls == ["create_style_from_current", "sidecar_info"]


def test_create_style_failure_skips_the_check(monkeypatch):
    from darktable_mcp import server

    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: {"error": "no photo open"})
    monkeypatch.setattr(server, "_current_local_edit_modules", lambda: pytest.fail("checked"))
    assert server.create_style_from_current("Look")["ok"] is False
