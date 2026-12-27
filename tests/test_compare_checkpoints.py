"""Offline tests for compare_preview, mark_checkpoint and restore_checkpoint (fake bridge, no darktable)."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image

from darktable_mcp import compare, headless, server


def _solid(width: int, height: int, colour: tuple[int, int, int]) -> Image.Image:
    return Image.new("RGB", (width, height), colour)


def _open(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data)).convert("RGB")


def _pixels(image: Image.Image):
    return list(zip(*[iter(image.convert("RGB").tobytes())] * 3))


def _near(pixel: tuple[int, ...], colour: tuple[int, int, int], tolerance: int = 24) -> bool:
    return all(abs(a - b) <= tolerance for a, b in zip(pixel, colour))


RED, BLUE = (200, 30, 30), (30, 60, 200)


# ---- composition ----------------------------------------------------------------------------

def test_side_by_side_puts_before_left_and_after_right_with_label_bars():
    image = compare.compose(_solid(300, 200, RED), _solid(300, 200, BLUE), "BEFORE: original", "AFTER: edit")
    bar = image.height - 200
    assert bar >= 22
    assert image.size == (300 + compare._GAP + 300, 200 + bar)
    assert _near(image.getpixel((150, bar + 100)), RED)                          # left half = before
    assert _near(image.getpixel((300 + compare._GAP + 150, bar + 100)), BLUE)    # right half = after
    # the label bars hold white text and sit above the photos (the photo area has none)
    left_bar = image.crop((0, 0, 300, bar))
    assert any(min(p) > 200 for p in _pixels(left_bar))
    assert not any(min(p) > 200 for p in _pixels(image.crop((0, bar, 300, image.height))))


def test_stacked_puts_before_on_top():
    image = compare.compose(_solid(300, 200, RED), _solid(300, 200, BLUE), layout="stacked")
    bar = (image.height - compare._GAP - 400) // 2
    assert image.size == (300, 400 + compare._GAP + 2 * bar)
    assert _near(image.getpixel((150, bar + 100)), RED)
    assert _near(image.getpixel((150, image.height - 100)), BLUE)


def test_before_is_scaled_to_the_after_when_the_edit_changes_the_framing():
    # the edit cropped the photo to a square: the uncropped "before" is scaled to the same height
    image = compare.compose(_solid(600, 400, RED), _solid(200, 200, BLUE), layout="side_by_side")
    bar = image.height - 200
    assert image.width == 300 + compare._GAP + 200
    assert _near(image.getpixel((150, bar + 100)), RED)
    assert _near(image.getpixel((300 + compare._GAP + 100, bar + 100)), BLUE)


def test_compose_leaves_its_inputs_alone_and_rejects_unknown_layouts():
    before, after = _solid(80, 60, RED), _solid(80, 60, BLUE)
    compare.compose(before, after)
    assert before.size == after.size == (80, 60) and before.getpixel((0, 0)) == RED
    with pytest.raises(ValueError, match="layout must be one of"):
        compare.compose(before, after, layout="diagonal")


def test_the_blank_sidecar_is_valid_xml_with_an_empty_history():
    import xml.etree.ElementTree as ET

    root = ET.fromstring(compare.BLANK_XMP)
    description = next(root.iter("{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Description"))
    attributes = {key.rsplit("}", 1)[-1]: value for key, value in description.attrib.items()}
    assert attributes["history_end"] == "0" and "history" not in compare.BLANK_XMP.replace("history_end", "")


# ---- checkpoint bookkeeping -----------------------------------------------------------------

@pytest.fixture
def store(tmp_path):
    return compare.CheckpointStore(root=tmp_path / "cp")


def test_names_are_trimmed_and_validated():
    assert compare.clean_name("  warm  ") == "warm"
    assert compare.clean_name("") == ""
    for bad in (None, 5, "x" * 61, "a\nb", "a\x00b"):
        with pytest.raises(compare.CheckpointError):
            compare.clean_name(bad)


def test_save_and_find_by_name_or_latest(store):
    store.save(7, "warm", "<xmp one/>")
    store.save(7, "cool", "<xmp two/>")
    assert store.find(7).name == "cool"
    assert store.find(7, "warm").path.read_text(encoding="utf-8") == "<xmp one/>"
    assert store.find(7, " WARM ").name == "warm"                  # trimmed, case-insensitive
    assert [c.name for c in store.list(7)] == ["warm", "cool"]


def test_empty_name_gets_the_next_number_and_numbers_are_not_reused(store):
    first, second = store.save(1, "", "a"), store.save(1, "", "b")
    assert (first.name, second.name) == ("checkpoint 1", "checkpoint 2")
    store.save(1, "keep", "c")
    assert store.save(1, "", "d").name == "checkpoint 4"


def test_marking_an_existing_name_replaces_it_and_moves_it_to_latest(store):
    old = store.save(1, "a", "old")
    store.save(1, "b", "b")
    new = store.save(1, "a", "new")
    assert [c.name for c in store.list(1)] == ["b", "a"]
    assert not old.path.exists() and new.path.read_text(encoding="utf-8") == "new"
    assert store.find(1).path.read_text(encoding="utf-8") == "new"


def test_only_the_last_ten_per_photo_are_kept_and_old_files_are_deleted(store):
    entries = [store.save(1, f"n{i}", str(i)) for i in range(13)]
    kept = store.list(1)
    assert [c.name for c in kept] == [f"n{i}" for i in range(3, 13)]
    assert len(kept) == compare.MAX_CHECKPOINTS
    assert not any(e.path.exists() for e in entries[:3])
    assert all(e.path.exists() for e in entries[3:])
    assert sorted(p.name for p in store._root.iterdir()) == sorted(e.path.name for e in entries[3:])


def test_photos_do_not_share_checkpoints(store):
    store.save(1, "same", "one")
    store.save(2, "same", "two")
    assert store.find(1, "same").path.read_text(encoding="utf-8") == "one"
    assert store.find(2, "same").path.read_text(encoding="utf-8") == "two"
    with pytest.raises(compare.CheckpointError, match="no checkpoints yet"):
        store.find(3)


def test_unknown_name_lists_what_exists(store):
    store.save(1, "warm", "x")
    with pytest.raises(compare.CheckpointError, match="no checkpoint named 'nope'.*'warm'"):
        store.find(1, "nope")


def test_close_removes_the_files_of_a_store_that_owns_its_folder():
    owned = compare.CheckpointStore()
    entry = owned.save(1, "a", "x")
    folder = entry.path.parent
    assert folder.is_dir() and folder.name.startswith("dtmcp_checkpoints_")
    owned.close()
    assert not folder.exists() and owned.list(1) == []


def test_a_folder_that_was_handed_in_is_never_deleted(tmp_path):
    mine = compare.CheckpointStore(root=tmp_path / "keep")
    mine.save(1, "a", "x")
    mine.close()
    assert (tmp_path / "keep").is_dir()


# ---- the tools, with a fake bridge ----------------------------------------------------------

class FakeBridge:
    """Answers the Lua helpers the new tools use; `photo` is what darktable says is open."""

    def __init__(self, tmp_path: Path, native=(1500, 1000), open_photo=True):
        self.tmp, self.native, self.calls, self.sizes = tmp_path, native, [], []
        self.open_photo = open_photo
        self.sidecar = tmp_path / "photo.jpg.xmp"
        self.sidecar.write_text("<xmp state='one'/>", encoding="utf-8")
        self.applied: list[str] = []

    def call(self, func, *args, timeout=None):
        self.calls.append(func)
        if func == "get_current_image":
            if not self.open_photo:
                return {"error": "no image open in the darkroom"}
            return {"image": {"id": 4, "path": str(self.tmp), "filename": "photo.jpg"}}
        if func == "sidecar_info":
            return {"sidecar": str(self.sidecar), "path": str(self.tmp), "filename": "photo.jpg", "id": 4}
        if func == "restore_edit":
            self.applied.append(Path(args[0]).read_text(encoding="utf-8"))
            return {"applied": "photo.jpg"}
        if func == "export_preview":
            path, size = args
            self.sizes.append(size)
            _picture(self.native, BLUE, size).save(path, format="JPEG", quality=95)
            return {"path": path}
        raise AssertionError(f"unexpected bridge call {func}")


def _picture(native, colour, size):
    """A photo of colour `colour` scaled so its long edge is `size`, with a red mark at its centre."""
    scale = min(1.0, size / max(native))
    width, height = round(native[0] * scale), round(native[1] * scale)
    image = _solid(width, height, colour)
    image.paste(_solid(max(4, width // 10), max(4, height // 10), RED), (width // 2 - width // 20, height // 2 - height // 20))
    return image


@pytest.fixture
def fake(tmp_path, monkeypatch):
    bridge = FakeBridge(tmp_path)
    monkeypatch.setattr(server.bridge, "call", bridge.call)
    monkeypatch.setattr(server, "_CHECKPOINTS", compare.CheckpointStore(root=tmp_path / "cp"))
    return bridge


@pytest.fixture
def renders(monkeypatch):
    """Replace darktable-cli: records each request and writes a plain green photo."""
    seen = []

    def render(raw, out, xmp=None, max_size=0, quality=95, timeout=600, overwrite=False, apply_xmp=True):
        seen.append({"raw": Path(raw), "xmp": xmp, "max_size": max_size, "apply_xmp": apply_xmp,
                     "xmp_text": Path(xmp).read_text(encoding="utf-8") if xmp else None, "quality": quality})
        _picture((1500, 1000), (40, 160, 40), max_size).save(out, format="JPEG", quality=95)
        return {"out": str(out), "seconds": 0.0}

    monkeypatch.setattr(headless, "render", render)
    return seen


def test_mark_and_restore_round_trip(fake):
    marked = server.mark_checkpoint("start")
    assert marked["ok"] and marked["result"]["saved"] == "start"
    assert [c["name"] for c in marked["result"]["checkpoints"]] == ["start"]
    fake.sidecar.write_text("<xmp state='two'/>", encoding="utf-8")          # the edit moves on
    server.mark_checkpoint()
    restored = server.restore_checkpoint("start")
    assert restored["ok"] and restored["result"]["restored"] == "start"
    assert fake.applied == ["<xmp state='one'/>"]
    assert [c["name"] for c in restored["result"]["checkpoints"]] == ["start", "checkpoint 2"]
    assert server.restore_checkpoint()["ok"] and fake.applied[-1] == "<xmp state='two'/>"      # latest


def test_restore_without_checkpoints_or_with_a_wrong_name_fails_without_touching_darktable(fake):
    nothing = server.restore_checkpoint()
    assert not nothing["ok"] and nothing["error"] == "bad_checkpoint" and "mark_checkpoint" in nothing["message"]
    server.mark_checkpoint("a")
    wrong = server.restore_checkpoint("b")
    assert not wrong["ok"] and "'a'" in wrong["message"]
    assert fake.applied == []


def test_bad_names_are_refused_before_any_darktable_call(fake):
    for call in (server.mark_checkpoint, server.restore_checkpoint):
        reply = call("x" * 100)
        assert not reply["ok"]
    assert fake.calls == []


def test_mark_reports_a_missing_sidecar(fake):
    fake.sidecar.unlink()
    reply = server.mark_checkpoint("x")
    assert not reply["ok"] and reply["error"] == "no_sidecar" and "sidecar" in reply["hint"]


def test_restore_reports_a_checkpoint_file_that_vanished(fake):
    server.mark_checkpoint("x")
    server._CHECKPOINTS.find(4, "x").path.unlink()
    reply = server.restore_checkpoint("x")
    assert not reply["ok"] and reply["error"] == "checkpoint_missing" and fake.applied == []


def test_restore_reports_darktable_refusing_the_sidecar(fake, monkeypatch):
    server.mark_checkpoint("x")
    original = fake.call
    monkeypatch.setattr(server.bridge, "call", lambda func, *a, **k: (
        {"error": "darktable could not read the sidecar"} if func == "restore_edit" else original(func, *a, **k)))
    reply = server.restore_checkpoint("x")
    assert not reply["ok"] and "could not read" in reply["message"]


def test_checkpoints_need_a_photo_in_the_darkroom(fake):
    fake.open_photo = False
    reply = server.restore_checkpoint("x")
    assert not reply["ok"] and "no photo is open" in reply["message"]


def test_compare_against_the_original_renders_with_no_edit_and_never_touches_the_edit(fake, renders):
    data = server.compare_preview(max_size=600).data
    assert len(renders) == 1
    # darktable-cli would pick up the live sidecar next to the photo, so it is handed an empty edit
    assert renders[0]["xmp_text"] == compare.BLANK_XMP and renders[0]["quality"] == 88
    assert renders[0]["raw"] == fake.tmp / "photo.jpg" and renders[0]["max_size"] == 600
    assert fake.sizes == [600]
    assert not {"apply_sidecar", "restore_edit", "reset_current"} & set(fake.calls)              # the live edit is left alone
    image = _open(data)
    bar = image.height - 400
    assert image.size[0] == 600 + compare._GAP + 600
    assert _near(image.getpixel((20, bar + 20)), (40, 160, 40), 30)              # left: the headless original
    assert _near(image.getpixel((600 + compare._GAP + 20, bar + 20)), BLUE, 30)  # right: the live edit


def test_compare_against_a_checkpoint_uses_its_saved_edit(fake, renders):
    server.mark_checkpoint("warm")
    server.mark_checkpoint("cool")
    server.compare_preview("checkpoint", checkpoint="warm", max_size=500)
    server.compare_preview("checkpoint", max_size=500)
    assert renders[0]["xmp"] == server._CHECKPOINTS.find(4, "warm").path
    assert renders[1]["xmp"] == server._CHECKPOINTS.find(4, "cool").path


def test_compare_against_a_missing_checkpoint_raises_before_rendering(fake, renders):
    with pytest.raises(RuntimeError, match="no checkpoints yet"):
        server.compare_preview("checkpoint")
    assert renders == [] and fake.sizes == []


def test_stacked_layout_and_region_zoom_both_halves(fake, renders):
    fake.native = (6000, 4000)
    region = [0.4, 0.4, 0.6, 0.6]
    image = _open(server.compare_preview(max_size=400, layout="stacked", region=region).data)
    assert image.width == pytest.approx(400, abs=2) and image.height > 2 * 260
    assert min(fake.sizes) >= 400 / 0.2 - 1 and renders[0]["max_size"] == fake.sizes[-1]   # zoomed render
    # both halves show the red centre mark (it sits in the region)
    top, bottom = image.crop((0, 0, image.width, image.height // 2)), image.crop((0, image.height // 2, image.width, image.height))
    assert any(_near(p, RED, 30) for p in _pixels(top)) and any(_near(p, RED, 30) for p in _pixels(bottom))


@pytest.mark.parametrize("kwargs", [{"against": "yesterday"}, {"layout": "diagonal"}, {"max_size": "big"},
                                    {"region": [0.5, 0.5, 0.5, 0.9]}, {"checkpoint": "x" * 99}])
def test_bad_compare_arguments_raise_before_rendering(kwargs, fake, renders):
    with pytest.raises(ValueError):
        server.compare_preview(**kwargs)
    assert renders == [] and fake.calls == []


def test_compare_max_size_is_clamped(fake, renders):
    server.compare_preview(max_size=99999)
    assert fake.sizes == [server.MAX_COMPARE_SIZE]
    server.compare_preview(max_size=1)
    assert fake.sizes[-1] == 64


def test_compare_needs_an_open_photo_and_a_darktable_cli(fake, renders, monkeypatch):
    fake.open_photo = False
    with pytest.raises(RuntimeError, match="no photo is open"):
        server.compare_preview()
    fake.open_photo = True

    def missing(*args, **kwargs):
        raise FileNotFoundError("darktable-cli was not found. Set DARKTABLE_BIN_DIR")

    monkeypatch.setattr(headless, "render", missing)
    with pytest.raises(RuntimeError, match="cannot render the before image.*DARKTABLE_BIN_DIR"):
        server.compare_preview()


def test_a_failed_render_reports_darktable_clis_output(fake, monkeypatch):
    def failing(*args, **kwargs):
        raise headless.RenderError("darktable-cli exited with status 1", "no such file")

    monkeypatch.setattr(headless, "render", failing)
    with pytest.raises(RuntimeError, match="exited with status 1.*no such file"):
        server.compare_preview()


def test_the_new_tools_are_registered_and_documented():
    for name in ("compare_preview", "mark_checkpoint", "restore_checkpoint"):
        assert getattr(server, name).__doc__ and "`" in getattr(server, name).__doc__


# ---- the Lua helper the tools rely on -------------------------------------------------------

LUA = (Path(server.__file__).parent / "lua" / "dtmcp.lua").read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["get_current_image", "sidecar_info", "restore_edit", "export_preview", "events"])
def test_lua_helper_defines_what_the_tools_call(name):
    assert f"function dtmcp.{name}(" in LUA


def test_event_registration_is_idempotent_and_not_done_at_load():
    # darktable errors on a second registration with the same id: destroy first, guard by version
    assert "pcall(dt.destroy_event, id, name)" in LUA
    assert "E.version == EVENTS_VERSION and E.live" in LUA
    # lazy: only dtmcp.events() registers, so a normal session never runs the callbacks
    top_level = [line for line in LUA.splitlines() if line.startswith("pcall(") or line.startswith("dtmcp._register")]
    assert top_level == []
    assert "darktable_mcp_events = darktable_mcp_events or" in LUA     # counters survive a reload
