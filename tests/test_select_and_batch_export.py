"""select_images and export_images: argument checks and what is sent to darktable."""

from __future__ import annotations

from pathlib import Path

import pytest

from darktable_mcp import server
from darktable_mcp.bridge import DarktableNotRunning


class Fake:
    def __init__(self, replies=None, write=True):
        self.calls, self.replies, self.write = [], replies or {}, write

    def __call__(self, name, *args, **kwargs):
        self.calls.append((name, *args))
        if name == "export_one":
            if isinstance(self.replies.get(args[0]), Exception):
                raise self.replies[args[0]]
            if args[0] in self.replies:
                return self.replies[args[0]]
            if self.write:
                Path(args[1]).write_bytes(b"x")
            return {"exported": args[1]}
        return self.replies.get(name, {})


@pytest.fixture
def fake(monkeypatch):
    f = Fake()
    monkeypatch.setattr(server.bridge, "call", f)
    return f


def _photos(*items):
    return {"count": len(items), "images": [{"id": i, "filename": n, "folder": "/p", "version": v}
                                            for i, n, v in items]}


def test_select_images_sends_unique_ids_and_mode(fake):
    assert server.select_images([3, 4, 3], mode="add")["ok"] is True
    assert fake.calls == [("select_images", [3, 4], "add", False)]


def test_select_images_whole_collection_and_clear(fake):
    server.select_images(whole_collection=True)
    server.select_images(mode="clear")
    assert fake.calls == [("select_images", None, "replace", True), ("select_images", None, "clear", False)]


@pytest.mark.parametrize("kwargs,error", [
    ({}, "bad_request"),
    ({"image_ids": [1], "whole_collection": True}, "bad_request"),
    ({"image_ids": [1], "mode": "toggle"}, "bad_mode"),
    ({"image_ids": []}, "bad_image_ids"),
    ({"image_ids": [0]}, "bad_image_ids"),
    ({"image_ids": [True]}, "bad_image_ids"),
    ({"image_ids": "1,2"}, "bad_image_ids"),
    ({"image_ids": [1], "whole_collection": "yes"}, "bad_flag"),
])
def test_select_images_refuses_bad_arguments(fake, kwargs, error):
    assert server.select_images(**kwargs)["error"] == error
    assert fake.calls == []


def test_select_images_reports_unknown_ids(fake):
    fake.replies["select_images"] = {"error": "no photo with id 9", "code": "unknown_ids", "missing": [9]}
    assert server.select_images([9])["ok"] is False


def test_export_images_names_files_after_photos(fake, tmp_path):
    fake.replies["get_selection"] = _photos((1, "a.CR2", 0), (2, "a.CR2", 1), (3, "b.jpg", 0))
    reply = server.export_images(str(tmp_path), all_selected=True, max_size=800)
    assert reply["ok"] is True and reply["result"]["exported_count"] == 3
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.jpg", "a_v1.jpg", "b.jpg"]
    assert fake.calls[1] == ("export_one", 1, (tmp_path / "a.jpg").as_posix(), "jpeg", 800)


def test_export_images_by_ids_full_size_and_format(fake, tmp_path):
    fake.replies["select_images_lookup"] = _photos((5, "x.jpg", 0))
    reply = server.export_images(str(tmp_path), image_ids=[5, 5], format="tiff")
    assert fake.calls == [("select_images_lookup", [5]), ("export_one", 5, (tmp_path / "x.tif").as_posix(), "tiff", None)]
    assert reply["result"]["exported"][0]["path"].endswith("x.tif")


def test_export_images_same_name_from_two_folders_gets_the_id(fake, tmp_path):
    fake.replies["get_selection"] = _photos((1, "a.jpg", 0), (2, "a.jpg", 0))
    server.export_images(str(tmp_path), all_selected=True)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a_1.jpg", "a_2.jpg"]


def test_export_images_skips_existing_unless_overwrite(fake, tmp_path):
    (tmp_path / "a.jpg").write_bytes(b"old")
    fake.replies["get_selection"] = _photos((1, "a.jpg", 0), (2, "b.jpg", 0))
    reply = server.export_images(str(tmp_path), all_selected=True)
    assert [s["filename"] for s in reply["result"]["skipped"]] == ["a.jpg"]
    assert reply["result"]["exported_count"] == 1 and (tmp_path / "a.jpg").read_bytes() == b"old"
    reply = server.export_images(str(tmp_path), all_selected=True, overwrite=True)
    assert reply["result"]["exported_count"] == 2 and (tmp_path / "a.jpg").read_bytes() == b"x"


def test_export_images_one_failure_does_not_stop_the_batch(fake, tmp_path):
    fake.replies["get_selection"] = _photos((1, "a.jpg", 0), (2, "b.jpg", 0), (3, "c.jpg", 0))
    fake.replies[1] = {"error": "boom"}
    fake.replies[2] = RuntimeError("timeout")
    reply = server.export_images(str(tmp_path), all_selected=True)
    assert reply["ok"] is True and reply["result"]["exported_count"] == 1
    assert [f["filename"] for f in reply["result"]["failed"]] == ["a.jpg", "b.jpg"]


def test_export_images_all_failed_is_an_error(fake, tmp_path):
    fake.replies["get_selection"] = _photos((1, "a.jpg", 0))
    fake.write = False
    reply = server.export_images(str(tmp_path), all_selected=True)
    assert reply["ok"] is False and reply["error"] == "export_failed"


def test_export_images_stops_when_darktable_is_gone(fake, tmp_path):
    fake.replies["get_selection"] = _photos((1, "a.jpg", 0), (2, "b.jpg", 0))
    fake.replies[1] = DarktableNotRunning("gone")
    reply = server.export_images(str(tmp_path), all_selected=True)
    assert reply["ok"] is False and reply["error"] == "darktable_not_running"
    assert [c[0] for c in fake.calls] == ["get_selection", "export_one"]


@pytest.mark.parametrize("kwargs,error", [
    ({}, "bad_request"),
    ({"image_ids": [1], "all_selected": True}, "bad_request"),
    ({"image_ids": [1], "format": "gif"}, "bad_format"),
    ({"image_ids": [1], "max_size": -1}, "bad_size"),
    ({"image_ids": list(range(1, 202))}, "bad_image_ids"),
    ({"all_selected": True, "overwrite": 1}, "bad_flag"),
])
def test_export_images_refuses_bad_arguments(fake, tmp_path, kwargs, error):
    assert server.export_images(str(tmp_path), **kwargs)["error"] == error
    assert fake.calls == []


def test_export_images_needs_an_existing_folder_and_a_selection(fake, tmp_path):
    assert server.export_images(str(tmp_path / "missing"), all_selected=True)["error"] == "bad_path"
    fake.replies["get_selection"] = {"count": 0, "images": []}
    assert server.export_images(str(tmp_path), all_selected=True)["error"] == "no_selection"
