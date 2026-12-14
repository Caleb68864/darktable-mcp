from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor as RealExecutor
from pathlib import Path

import pytest
from PIL import Image

from darktable_mcp import headless


def test_01_render_proofs_reports_stem_collisions(monkeypatch, tmp_path):
    source, destination = tmp_path / "raws", tmp_path / "proofs"
    source.mkdir()
    destination.mkdir()
    for name in ("a.cr3", "a.dng"):
        (source / name).touch()
    calls = []
    monkeypatch.setattr(headless, "render", lambda raw, out, **kw: calls.append((Path(raw).name, Path(out).name)))

    result = headless.render_proofs(source, destination)

    assert len(calls) == 1
    assert result["failed"] == 1
    assert result["rendered"] == 1
    assert result["failures"] == [{"raw": str(source / "a.dng"), "error": f"output name collides with {source / 'a.cr3'}"}]


@pytest.mark.parametrize(("jobs", "expected"), [(0, 1), (999, 16)])
def test_02_render_proofs_clamps_workers(monkeypatch, tmp_path, jobs, expected):
    source, destination = tmp_path / "raws", tmp_path / "proofs"
    source.mkdir()
    (source / "a.cr3").touch()
    workers = []

    class Executor:
        def __init__(self, max_workers):
            workers.append(max_workers)
            self.executor = RealExecutor(max_workers=max_workers)

        def __enter__(self):
            self.executor.__enter__()
            return self

        def __exit__(self, *args):
            return self.executor.__exit__(*args)

        def submit(self, *args, **kwargs):
            return self.executor.submit(*args, **kwargs)

    monkeypatch.setattr(headless, "ThreadPoolExecutor", Executor)
    monkeypatch.setattr(headless, "render", lambda *args, **kwargs: None)
    headless.render_proofs(source, destination, jobs=jobs)
    assert workers == [expected]


def test_03_render_missing_raw_fails_before_subprocess(monkeypatch, tmp_path):
    raw = tmp_path / "missing.cr3"
    called = []
    monkeypatch.setattr(headless.subprocess, "run", lambda *a, **k: called.append(True))
    with pytest.raises(FileNotFoundError, match=str(raw)):
        headless.render(raw, tmp_path / "out.jpg")
    assert called == []


def test_04_render_missing_output_parent_fails(monkeypatch, tmp_path):
    raw = tmp_path / "raw.cr3"
    raw.touch()
    monkeypatch.setattr(headless, "find_cli", lambda: "unused")
    with pytest.raises(FileNotFoundError, match="output folder does not exist"):
        headless.render(raw, tmp_path / "absent" / "out.jpg")


def test_05_contact_sheet_keeps_unreadable_tile_in_order(tmp_path):
    good, corrupt, good2 = (tmp_path / name for name in ("good.jpg", "corrupt.jpg", "good2.jpg"))
    Image.new("RGB", (20, 20), "red").save(good)
    corrupt.write_bytes(b"not an image")
    Image.new("RGB", (20, 20), "blue").save(good2)
    mixed = headless.contact_sheet([good, corrupt, good2], columns=3, max_size=960)
    all_good = tmp_path / "other.jpg"
    Image.new("RGB", (20, 20), "green").save(all_good)
    control = headless.contact_sheet([good, all_good, good2], columns=3, max_size=960)
    with Image.open(__import__("io").BytesIO(mixed)) as mixed_image, Image.open(__import__("io").BytesIO(control)) as control_image:
        assert mixed_image.format == "JPEG"
        assert mixed_image.size == control_image.size == (960, 344)


def test_06_contact_sheet_all_unreadable_raises(tmp_path):
    corrupt = tmp_path / "corrupt.jpg"
    corrupt.write_text("not an image")
    with pytest.raises(ValueError, match="no readable images"):
        headless.contact_sheet([corrupt])
