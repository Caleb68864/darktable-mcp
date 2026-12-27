"""Library tools: search_images, set_collection, list_folders, group_images, same-name disambiguation,
duplicate_image(with_edit) and the Lua literals / Lua helpers behind them.

The Python side is tested with a fake bridge (exact bridge calls, validation, result shaping). The
Lua side runs the real `dtmcp.lua` under lua5.4 against a small stub of darktable's Lua API, so the
search logic is checked offline; the live behaviour is checked separately against darktable 5.6.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from darktable_mcp import server
from darktable_mcp.bridge import DarktableNotRunning, _lua_literal

HELPER = Path(server.__file__).parent / "lua" / "dtmcp.lua"
LUA = shutil.which("lua5.4") or shutil.which("lua")


@pytest.fixture
def calls(monkeypatch):
    recorded = []
    monkeypatch.setattr(server.bridge, "call", lambda *a: recorded.append(a) or {"images": []})
    return recorded


def _must_not_call(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *a, **k: pytest.fail("bridge must not be called"))


# --- _lua_literal: tables --------------------------------------------------------------------

def test_lua_literal_lists_and_dicts_text_form():
    assert _lua_literal([1, "a", None, True]) == '{1, "a", nil, true}'
    assert _lua_literal({"k": 2.5, "s": "x"}) == '{["k"]=2.5, ["s"]="x"}'
    assert _lua_literal({}) == "{}" and _lua_literal([]) == "{}"
    assert _lua_literal({"a": [{"b": 1}]}) == '{["a"]={{["b"]=1}}}'


def test_lua_literal_rejects_non_text_keys_and_non_finite_numbers():
    with pytest.raises(ValueError):
        _lua_literal({1: "x"})
    with pytest.raises(ValueError):
        _lua_literal({"a": [float("nan")]})


@pytest.mark.skipif(not LUA, reason="Lua interpreter is not installed")
def test_lua_literal_tables_round_trip_through_lua():
    value = {"text": 'Café "q" \\ \n', "n": 3, "f": 2.5, "flag": False, "list": ["a", "b"], "nested": {"x": [1, 2]}}
    code = (f"local t = {_lua_literal(value)}\n"
            "io.write(t.text, '|', t.n, '|', t.f, '|', tostring(t.flag), '|', #t.list, t.list[2], '|', t.nested.x[2])")
    out = subprocess.run([LUA, "-e", code], capture_output=True, check=True)
    assert out.stdout.decode("utf-8") == 'Café "q" \\ \n|3|2.5|false|2b|2'


# --- search_images ---------------------------------------------------------------------------

def test_search_images_sends_only_the_criteria_given(calls):
    result = server.search_images(tag="Portrait", min_rating=3, color="RED", camera="canon", limit=20)
    criteria = {"tag": "Portrait", "tag_match": "exact", "min_rating": 3, "color": "red", "camera": "canon"}
    assert calls == [("search_images", criteria, 20, True)]
    assert result == {"ok": True, "result": {"images": [], "criteria": criteria}}


def test_search_images_without_criteria_and_with_every_criterion(calls):
    server.search_images()
    assert calls[-1] == ("search_images", {}, 50, True)
    server.search_images(
        filename="IMG", folder="2024", min_rating=1, max_rating=5, rejected=False, color="blue", tag="a|",
        tag_match="prefix", camera="Nikon", lens="50mm", iso_min=100, iso_max=800, focal_min=24.5,
        focal_max=70, date_from="2024-01-31", date_to="2024-02-29", edited=True, limit=500, include_tags=False)
    assert calls[-1] == ("search_images", {
        "filename": "IMG", "folder": "2024", "min_rating": 1, "max_rating": 5, "rejected": False,
        "color": "blue", "tag": "a|", "tag_match": "prefix", "camera": "Nikon", "lens": "50mm",
        "iso_min": 100, "iso_max": 800, "focal_min": 24.5, "focal_max": 70, "date_from": "2024-01-31",
        "date_to": "2024-02-29", "edited": True}, 500, False)


def test_search_images_clamps_limit_but_rejects_non_integers(calls):
    server.search_images(limit=10_000)
    assert calls[-1][2] == 500
    server.search_images(limit=-5)
    assert calls[-1][2] == 1
    for bad in (None, "many", 2.5, True):
        assert server.search_images(limit=bad)["error"] == "bad_limit"
    assert len(calls) == 2


@pytest.mark.parametrize("kwargs,error", [
    ({"min_rating": 6}, "bad_min_rating"), ({"max_rating": -1}, "bad_max_rating"),
    ({"min_rating": 2.5}, "bad_min_rating"), ({"min_rating": True}, "bad_min_rating"),
    ({"min_rating": 4, "max_rating": 2}, "bad_range"),
    ({"rejected": True, "min_rating": 1}, "conflicting_criteria"),
    ({"rejected": "yes"}, "bad_rejected"), ({"edited": 1}, "bad_edited"), ({"include_tags": "no"}, "bad_include_tags"),
    ({"color": "pink"}, "bad_color"), ({"color": 5}, "bad_color"),
    ({"tag_match": "regex"}, "bad_tag_match"), ({"tag": 5}, "bad_tag"), ({"filename": ["x"]}, "bad_filename"),
    ({"folder": "x" * 2000}, "bad_folder"), ({"camera": None}, "bad_camera"),
    ({"iso_min": -1}, "bad_iso_min"), ({"iso_max": "400"}, "bad_iso_max"), ({"iso_min": 800, "iso_max": 100}, "bad_range"),
    ({"focal_min": -1}, "bad_focal_min"), ({"focal_max": float("nan")}, "bad_focal_max"),
    ({"focal_min": float("inf")}, "bad_focal_min"), ({"focal_min": 70, "focal_max": 24}, "bad_range"),
    ({"date_from": "2024-13-01"}, "bad_date_from"), ({"date_to": "24-1-1"}, "bad_date_to"),
    ({"date_from": "2024-02-30"}, "bad_date_from"), ({"date_from": "2024-06-02", "date_to": "2024-06-01"}, "bad_range"),
])
def test_search_images_rejects_bad_arguments_without_calling_darktable(monkeypatch, kwargs, error):
    _must_not_call(monkeypatch)
    result = server.search_images(**kwargs)
    assert result["ok"] is False and result["error"] == error


def test_search_images_reports_darktable_not_running(monkeypatch):
    def down(*a):
        raise DarktableNotRunning("darktable is not running", hint="Open darktable.")

    monkeypatch.setattr(server.bridge, "call", down)
    result = server.search_images(tag="x")
    assert result["ok"] is False and result["error"] == "darktable_not_running" and result["hint"]


def test_search_images_lua_error_is_a_structured_failure(monkeypatch):
    monkeypatch.setattr(server.bridge, "call", lambda *a: {"error": "boom"})
    result = server.search_images()
    assert result["ok"] is False and result["message"] == "boom"


# --- set_collection --------------------------------------------------------------------------

def test_set_collection_translates_values_for_darktable(calls):
    rules = [
        {"field": "folder", "value": " /photos/2024* "},
        {"field": "date", "value": "[2024-06-01;2024-06-30]", "mode": "and"},
        {"field": "camera", "value": "Canon", "mode": "or"},
        {"field": "lens", "value": "%50%", "mode": "except"},
        {"field": "color_label", "value": "RED"},
        {"field": "rating", "value": ">=3"},
        {"field": "iso", "value": "[100;800]"},
        {"field": "tag", "value": "places|%"},
        {"field": "filename", "value": "IMG_"},
        {"field": "film_roll", "value": "/photos/a"},
    ]
    server.set_collection(rules)
    assert calls == [("set_collection", [
        {"field": "folder", "value": "/photos/2024*", "mode": "and"},
        {"field": "date", "value": "[2024:06:01;2024:06:30]", "mode": "and"},
        {"field": "camera", "value": "%Canon%", "mode": "or"},
        {"field": "lens", "value": "%50%", "mode": "except"},
        {"field": "color_label", "value": "red", "mode": "and"},
        {"field": "rating", "value": ">=3", "mode": "and"},
        {"field": "iso", "value": "[100;800]", "mode": "and"},
        {"field": "tag", "value": "places|%", "mode": "and"},
        {"field": "filename", "value": "IMG_", "mode": "and"},
        {"field": "film_roll", "value": "/photos/a", "mode": "and"},
    ])]


def test_set_collection_reset_sends_reset_flag_only(calls):
    assert server.set_collection(reset=True)["ok"] is True
    assert calls == [("set_collection", None, True)]


@pytest.mark.parametrize("args", [
    {}, {"rules": []}, {"rules": "folder"}, {"rules": [{"field": "folder"}]},
    {"rules": [{"field": "bogus", "value": "x"}]}, {"rules": [{"field": "tag", "value": "x", "mode": "xor"}]},
    {"rules": [{"field": "tag", "value": "x", "extra": 1}]}, {"rules": ["tag"]},
    {"rules": [{"field": "tag", "value": ""}]}, {"rules": [{"field": "tag", "value": 5}]},
    {"rules": [{"field": "tag", "value": "x" * 300}]},
    {"rules": [{"field": "rating", "value": "9"}]}, {"rules": [{"field": "rating", "value": ">3"}]},
    {"rules": [{"field": "rating", "value": "3 OR 1=1"}]},
    {"rules": [{"field": "iso", "value": "fast"}]}, {"rules": [{"field": "iso", "value": "[100;]"}]},
    {"rules": [{"field": "date", "value": "2024-06"}]}, {"rules": [{"field": "date", "value": "2024-02-30"}]},
    {"rules": [{"field": "color_label", "value": "pink"}]},
    {"rules": [{"field": "tag", "value": "x"}] * 11},
    {"rules": [{"field": "tag", "value": "x"}], "reset": True}, {"reset": "yes"},
])
def test_set_collection_rejects_bad_rules_without_calling_darktable(monkeypatch, args):
    _must_not_call(monkeypatch)
    result = server.set_collection(**args)
    assert result["ok"] is False and result["error"] in {"bad_rules", "bad_reset"}


def test_set_collection_error_names_the_failing_rule(monkeypatch):
    _must_not_call(monkeypatch)
    result = server.set_collection([{"field": "tag", "value": "ok"}, {"field": "rating", "value": "nine"}])
    assert result["error"] == "bad_rules" and result["message"].startswith("rule 2:")


# --- list_folders / group_images -------------------------------------------------------------

def test_list_folders_passthrough(calls):
    assert server.list_folders()["ok"] is True
    assert calls == [("list_folders",)]


def test_group_images_calls(calls):
    server.group_images("group", image_ids=[5, 6, 5, 7])
    server.group_images("get", all_selected=True)
    server.group_images("ungroup")
    server.group_images("set_leader", image_ids=[9])
    assert calls == [("group_images", "group", [5, 6, 7], False), ("group_images", "get", None, True),
                     ("group_images", "ungroup", None, False), ("group_images", "set_leader", [9], False)]


@pytest.mark.parametrize("args", [
    {"action": "merge"}, {"action": 5}, {"action": "group", "image_ids": []}, {"action": "group", "image_ids": "1,2"},
    {"action": "group", "image_ids": [1, "2"]}, {"action": "group", "image_ids": [0, 1]},
    {"action": "group", "image_ids": [True, 2]}, {"action": "group", "image_ids": list(range(1, 502))},
    {"action": "group", "all_selected": "yes"},
])
def test_group_images_rejects_bad_arguments(monkeypatch, args):
    _must_not_call(monkeypatch)
    assert server.group_images(**args)["ok"] is False


# --- disambiguation and variants -------------------------------------------------------------

def test_open_in_darkroom_only_sends_the_extra_arguments_it_was_given(calls):
    server.open_in_darkroom("t.jpg")
    server.open_in_darkroom("t.jpg", folder="wedding")
    server.open_in_darkroom(image_id=42)
    server.open_in_darkroom("", 7, "x")
    assert calls == [("open_in_darkroom", "t.jpg"), ("open_in_darkroom", "t.jpg", None, "wedding"),
                     ("open_in_darkroom", "", 42), ("open_in_darkroom", "", 7, "x")]


@pytest.mark.parametrize("kwargs,error", [
    ({"image_id": 0}, "bad_image_id"), ({"image_id": "7"}, "bad_image_id"), ({"image_id": True}, "bad_image_id"),
    ({"query": "a", "image_id": 2**31}, "bad_image_id"), ({"query": "  "}, "bad_query"), ({}, "bad_query"),
    ({"query": "a", "folder": 5}, "bad_folder"),
])
def test_open_in_darkroom_validation(monkeypatch, kwargs, error):
    _must_not_call(monkeypatch)
    assert server.open_in_darkroom(**kwargs)["error"] == error


def test_open_in_darkroom_reports_ambiguity_from_lua(monkeypatch):
    reply = {"opened": {"id": 7}, "match_count": 3, "ambiguous": True,
             "other_candidates": [{"id": 8, "filename": "t.jpg", "folder": "/b", "version": 0}]}
    monkeypatch.setattr(server.bridge, "call", lambda *a: reply)
    assert server.open_in_darkroom("t.jpg") == {"ok": True, "result": reply}


def test_copy_edit_extra_arguments_and_validation(monkeypatch, calls):
    server.copy_edit("IMG_1", True)
    server.copy_edit("IMG_1", False, from_folder="a")
    server.copy_edit(from_image_id=9)
    assert calls == [("copy_edit", "IMG_1", True), ("copy_edit", "IMG_1", False, None, "a"),
                     ("copy_edit", "", False, 9)]
    _must_not_call(monkeypatch)
    assert server.copy_edit("x", from_image_id=0)["error"] == "bad_from_image_id"
    assert server.copy_edit("")["error"] == "bad_query"


def test_copy_edit_ambiguous_source_keeps_candidates_and_error_code(monkeypatch):
    candidates = [{"id": 1, "filename": "t.jpg", "folder": "/a", "version": 0}]
    monkeypatch.setattr(server.bridge, "call", lambda *a: {
        "error": "2 photos match", "code": "ambiguous_source", "match_count": 2, "candidates": candidates})
    result = server.copy_edit("t.jpg")
    assert result["ok"] is False and result["error"] == "ambiguous_source"
    assert result["match_count"] == 2 and result["candidates"] == candidates


def test_duplicate_image_with_edit(calls):
    server.duplicate_image()
    server.duplicate_image(with_edit=True)
    assert calls == [("duplicate_image",), ("duplicate_image", True)]
    assert server.duplicate_image(with_edit="yes")["error"] == "bad_with_edit"


# --- the Lua helpers, run for real under lua5.4 against a stub darktable ---------------------

STUB = r"""
local function image(t)
  t.exif_maker = t.exif_maker or ""; t.exif_model = t.exif_model or ""; t.exif_lens = t.exif_lens or ""
  t.exif_iso = t.exif_iso or 0; t.exif_aperture = t.exif_aperture or 0; t.exif_exposure = t.exif_exposure or 0
  t.exif_focal_length = t.exif_focal_length or 0; t.exif_datetime_taken = t.exif_datetime_taken or ""
  t.duplicate_index = t.duplicate_index or 0; t.is_altered = t.is_altered or false
  t.width = 100; t.height = 50; t.is_raw = false
  t.get_tags = function(self)
    local out = {}
    for _, name in ipairs(self.tag_names or {}) do out[#out + 1] = { name = name } end
    return out
  end
  t.group_with = function(self, other) GROUP_CALLS[#GROUP_CALLS + 1] = self.id .. "->" .. tostring(other and other.id) end
  return t
end
GROUP_CALLS = {}
local images = {
  image{ id = 1, filename = "a.jpg", path = "/p/a", rating = 3, red = true, tag_names = { "portrait", "darktable|format|jpg" },
         exif_maker = "Canon", exif_model = "Canon EOS R5", exif_lens = "RF 50mm", exif_iso = 100, exif_aperture = 1.8,
         exif_exposure = 0.004, exif_focal_length = 50, exif_datetime_taken = "2024:06:01 10:00:00" },
  image{ id = 2, filename = "b.cr2", path = "/p/b", rating = -1, exif_maker = "Nikon", exif_model = "Z6", exif_iso = 3200,
         exif_exposure = 2, exif_focal_length = 200, exif_datetime_taken = "2023:01:02 09:30:00.000", is_altered = true },
  image{ id = 3, filename = "c.jpg", path = "/p/a", rating = 5, blue = true, tag_names = { "places|fr|paris" }, is_altered = true },
  image{ id = 4, filename = "A.JPG", path = "/p/b", rating = 0, duplicate_index = 1, tag_names = { "portrait" } },
}
local function tag(name, ...) local t = { name = name, ... } return t end
local dt = {
  database = images,
  tags = { tag("portrait", images[1], images[4]), tag("places|fr|paris", images[3]) },
  collection = { n = 0 },
  films = { { id = 1, path = "/p/b", images[2], images[4] }, { id = 2, path = "/p/a", images[1], images[3] } },
  control = { sleep = function() end },
  configuration = {},
}
local current, selection = nil, {}
local darkroom = { id = "darkroom", display_image = function(img) OPENED = img end }
dt.gui = {
  views = { darkroom = darkroom }, selection = function(t) if t then selection = t end return selection end,
  current_view = function(v) if v then current = v end return current or { id = "lighttable" } end,
  action = function() return 1.0 end,
}
local rules
dt.gui.libs = { collect = {
  new_rule = function() return {} end,
  filter = function(list) if list then rules = list end return rules or {} end } }
package.preload["darktable"] = function() return dt end
setmetatable(dt.collection, { __len = function() return 7 end })
"""


def run_lua(tmp_path, call: str):
    if not LUA:
        pytest.skip("Lua interpreter is not installed")
    script = tmp_path / "case.lua"
    script.write_text(STUB + f'\ndofile("{HELPER.as_posix()}")\nio.write({call})\n', encoding="utf-8")
    done = subprocess.run([LUA, str(script)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def search(tmp_path, criteria, limit=50, include_tags=True):
    return run_lua(tmp_path, f'dtmcp._call("search_images", {_lua_literal(criteria)}, {limit}, '
                             f'{_lua_literal(include_tags)})')


def ids(result):
    return [entry["id"] for entry in result["images"]]


@pytest.mark.skipif(not LUA, reason="Lua interpreter is not installed")
@pytest.mark.parametrize("criteria,expected", [
    ({}, [1, 2, 3, 4]),
    ({"filename": "A."}, [1, 4]),
    ({"folder": "/P/B"}, [2, 4]),
    ({"min_rating": 3}, [1, 3]),
    ({"max_rating": 3}, [1, 4]),                       # rejected photos stay out of a star range
    ({"min_rating": 0, "max_rating": 0}, [4]),
    ({"rejected": True}, [2]),
    ({"rejected": False}, [1, 3, 4]),
    ({"color": "red"}, [1]),
    ({"tag": "PORTRAIT"}, [1, 4]),
    ({"tag": "places", "tag_match": "exact"}, []),
    ({"tag": "places|", "tag_match": "prefix"}, [3]),
    ({"tag": "portrait", "folder": "/p/b"}, [4]),
    ({"camera": "eos r5"}, [1]),
    ({"camera": "nikon z6"}, [2]),
    ({"lens": "50mm"}, [1]),
    ({"iso_min": 200}, [2]),                           # photos without an ISO never match an ISO range
    ({"iso_max": 200}, [1]),
    ({"iso_min": 100, "iso_max": 3200}, [1, 2]),
    ({"focal_min": 100}, [2]),
    ({"focal_min": 24, "focal_max": 50}, [1]),
    ({"date_from": "2024-06-01"}, [1]),
    ({"date_to": "2023-01-02"}, [2]),                  # inclusive, and a fractional-second stamp still parses
    ({"date_from": "2023-01-03", "date_to": "2024-05-31"}, []),
    ({"edited": True}, [2, 3]),
    ({"edited": False}, [1, 4]),
    ({"edited": True, "min_rating": 4}, [3]),
])
def test_lua_search_criteria(tmp_path, criteria, expected):
    assert ids(search(tmp_path, criteria)) == expected


@pytest.mark.skipif(not LUA, reason="Lua interpreter is not installed")
def test_lua_search_limit_truncation_and_entry_shape(tmp_path):
    first = search(tmp_path, {}, limit=2)
    assert (first["matched"], first["truncated"], first["scanned"], first["total"]) == (2, True, 3, 4)
    exact = search(tmp_path, {}, limit=4)
    assert (exact["matched"], exact["truncated"], exact["scanned"]) == (4, False, 4)
    entry = search(tmp_path, {"filename": "a.jpg", "folder": "/p/a"})["images"][0]
    assert entry["id"] == 1 and entry["folder"] == "/p/a" and entry["version"] == 0 and entry["rating"] == 3
    assert entry["labels"] == ["red"] and entry["is_altered"] is False
    assert entry["tags"] == ["portrait"]           # darktable's own bookkeeping tags are hidden
    assert entry["exif"] == {"maker": "Canon", "model": "Canon EOS R5", "lens": "RF 50mm", "iso": 100,
                             "aperture": 1.8, "exposure": 0.004, "shutter": "1/250s", "focal_length": 50,
                             "datetime": "2024-06-01T10:00:00"}
    slow = search(tmp_path, {"iso_min": 3000})["images"][0]["exif"]
    assert slow["shutter"] == "2s" and slow["datetime"] == "2023-01-02T09:30:00" and "lens" not in slow
    assert "tags" not in search(tmp_path, {}, include_tags=False)["images"][0]


@pytest.mark.skipif(not LUA, reason="Lua interpreter is not installed")
def test_lua_open_in_darkroom_reports_ambiguity(tmp_path):
    unique = run_lua(tmp_path, 'dtmcp._call("open_in_darkroom", "b.cr2")')
    assert unique["opened"]["id"] == 2 and unique["match_count"] == 1 and "ambiguous" not in unique
    many = run_lua(tmp_path, 'dtmcp._call("open_in_darkroom", ".jpg")')
    assert many["opened"]["id"] == 1 and many["match_count"] == 3     # no exact name: library order
    assert [c["id"] for c in many["other_candidates"]] == [3, 4]
    # exact (case-insensitive) filename matches are listed first, then the rest in library order
    exact = run_lua(tmp_path, 'dtmcp._call("open_in_darkroom", "a.jpg")')
    assert exact["match_count"] == 2 and exact["ambiguous"] is True
    assert [c["id"] for c in exact["other_candidates"]] == [4] and exact["opened"]["id"] == 1
    assert exact["other_candidates"][0] == {"id": 4, "filename": "A.JPG", "folder": "/p/b", "version": 1}
    assert "image_id" in exact["hint"]
    narrowed = run_lua(tmp_path, 'dtmcp._call("open_in_darkroom", "a.jpg", nil, "/p/b")')
    assert narrowed["opened"]["id"] == 4 and narrowed["match_count"] == 1
    by_id = run_lua(tmp_path, 'dtmcp._call("open_in_darkroom", "", 3)')
    assert by_id["opened"]["id"] == 3 and by_id["match_count"] == 1
    assert "no image with id 99" in run_lua(tmp_path, 'dtmcp._call("open_in_darkroom", "", 99)')["error"]
    assert run_lua(tmp_path, 'dtmcp._call("open_in_darkroom", "zzz")')["error"] == "no image matching 'zzz'"


@pytest.mark.skipif(not LUA, reason="Lua interpreter is not installed")
def test_lua_copy_edit_refuses_an_ambiguous_source(tmp_path):
    refused = run_lua(tmp_path, 'dtmcp._call("copy_edit", "a.jpg", false)')
    assert refused["code"] == "ambiguous_source" and refused["match_count"] == 2
    assert [c["id"] for c in refused["candidates"]] == [1, 4] and "nothing was changed" in refused["error"]
    assert "no source image matching 'zzz'" == run_lua(tmp_path, 'dtmcp._call("copy_edit", "zzz")')["error"]


@pytest.mark.skipif(not LUA, reason="Lua interpreter is not installed")
def test_lua_set_collection_and_folders(tmp_path):
    rules = [{"field": "rating", "value": ">=3", "mode": "and"}, {"field": "tag", "value": "x", "mode": "except"}]
    done = run_lua(tmp_path, f'dtmcp._call("set_collection", {_lua_literal(rules)})')
    assert done["count"] == 7 and done["rules"] == [
        {"field": "rating", "value": ">=3", "mode": "and"}, {"field": "tag", "value": "x", "mode": "except"}]
    reset = run_lua(tmp_path, 'dtmcp._call("set_collection", nil, true)')
    assert reset["rules"] == [{"field": "film_roll", "value": "%", "mode": "and"}]
    assert "unknown collection field" in run_lua(
        tmp_path, f'dtmcp._call("set_collection", {_lua_literal([{"field": "x", "value": "y"}])})')["error"]
    folders = run_lua(tmp_path, 'dtmcp._call("list_folders")')
    assert folders["folders"] == [{"id": 2, "path": "/p/a", "count": 2}, {"id": 1, "path": "/p/b", "count": 2}]


@pytest.mark.skipif(not LUA, reason="Lua interpreter is not installed")
def test_lua_group_images_uses_the_first_photo_as_anchor(tmp_path):
    out = run_lua(tmp_path, 'dtmcp._call("group_images", "ungroup", {3, 1}, false)')
    assert out == {"action": "ungroup", "ungrouped": 2}
    assert run_lua(tmp_path, 'dtmcp._call("group_images", "group", {1}, false)')["error"].startswith("grouping needs")
    assert "no image with id 9" in run_lua(tmp_path, 'dtmcp._call("group_images", "get", {9}, false)')["error"]
    assert "unknown group action" in run_lua(tmp_path, 'dtmcp._call("group_images", "merge", {1, 2}, false)')["error"]
