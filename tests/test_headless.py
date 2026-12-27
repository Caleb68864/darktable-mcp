from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from PIL import Image as PILImage

from darktable_mcp import headless, server


def test_find_cli_prefers_bin_dir(monkeypatch, tmp_path):
    cli = tmp_path / "darktable-cli"
    cli.touch()
    monkeypatch.setenv("DARKTABLE_BIN_DIR", str(tmp_path))
    monkeypatch.setattr(headless.shutil, "which", lambda _: None)
    assert headless.find_cli() == str(cli)


def test_render_argv_copies_xmp_caps_and_cleans_temp(monkeypatch, tmp_path):
    raw = tmp_path / "frame.cr3"
    raw.touch()
    sidecar = Path(str(raw) + ".xmp")
    sidecar.write_text("real sidecar")
    out = tmp_path / "out.jpg"
    seen = {}
    monkeypatch.setattr(headless, "find_cli", lambda: "/bin/darktable-cli")

    def run(cmd, **kwargs):
        seen.update(cmd=cmd, kwargs=kwargs)
        configdir = Path(cmd[cmd.index("--configdir") + 1])
        copied = Path(cmd[2])
        assert copied != sidecar and copied.parent == configdir
        assert copied.read_text() == "real sidecar"
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(headless.subprocess, "run", run)
    result = headless.render(raw, out, max_size=1280)
    cmd = seen["cmd"]
    assert cmd[0:2] == ["/bin/darktable-cli", str(raw)]
    assert ":memory:" in cmd and "--hq" in cmd and "true" in cmd
    assert "--apply-custom-presets" in cmd and "false" in cmd
    assert "--width" in cmd and cmd[cmd.index("--height") + 1] == "1280"
    # darktable-cli rejects its own options after --core (prints usage, exit 1).
    assert cmd.index("--width") < cmd.index("--core") and cmd.index("--height") < cmd.index("--core")
    assert "plugins/imageio/format/jpeg/quality=95" in cmd
    assert not Path(cmd[cmd.index("--configdir") + 1]).exists()
    assert result["out"] == str(out)


def test_render_no_sidecar_and_uncapped_has_no_dimensions(monkeypatch, tmp_path):
    raw, out = tmp_path / "x.nef", tmp_path / "out.jpg"
    raw.touch()
    seen = {}
    monkeypatch.setattr(headless, "find_cli", lambda: "dt-cli")
    monkeypatch.setattr(headless.subprocess, "run", lambda cmd, **kw: (seen.update(cmd=cmd) or subprocess.CompletedProcess(cmd, 0, "", "")))
    headless.render(raw, out)
    assert "--width" not in seen["cmd"] and "--height" not in seen["cmd"]
    assert seen["cmd"][2] == str(out)


def test_render_without_the_edit_hands_darktable_an_empty_history(monkeypatch, tmp_path):
    # darktable-cli loads `<photo>.xmp` on its own; apply_xmp=False must override that.
    raw, out = tmp_path / "x.nef", tmp_path / "out.jpg"
    raw.touch()
    (tmp_path / "x.nef.xmp").write_text("<edited/>", encoding="utf-8")
    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, xmp=Path(cmd[2]).read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(headless, "find_cli", lambda: "dt-cli")
    monkeypatch.setattr(headless.subprocess, "run", run)
    headless.render(raw, out, apply_xmp=False)
    assert seen["cmd"][3] == str(out)
    assert 'darktable:history_end="0"' in seen["xmp"] and "<edited/>" not in seen["xmp"]


def test_render_overwrite_refusal_and_nonzero_output(monkeypatch, tmp_path):
    raw, out = tmp_path / "x.cr2", tmp_path / "out.jpg"
    raw.touch()
    out.touch()
    with pytest.raises(FileExistsError):
        headless.render(raw, out)
    out.unlink()
    monkeypatch.setattr(headless, "find_cli", lambda: "dt-cli")
    monkeypatch.setattr(headless.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 7, "one\ntwo", "three\nfour"))
    with pytest.raises(headless.RenderError, match="status 7") as exc:
        headless.render(raw, out)
    assert "four" in exc.value.output


def test_render_proofs_skips_existing_and_reports_failures(monkeypatch, tmp_path):
    source, destination = tmp_path / "raws", tmp_path / "proofs"
    source.mkdir()
    destination.mkdir()
    for name in ("a.cr3", "b.nef", "ignore.jpg"):
        (source / name).touch()
    (destination / "a.jpg").touch()
    calls = []

    def render(raw, out, **kwargs):
        calls.append((Path(raw).name, Path(out).name, kwargs))
        if Path(raw).name == "b.nef":
            raise RuntimeError("broken raw")

    monkeypatch.setattr(headless, "render", render)
    result = headless.render_proofs(source, destination)
    assert result["total"] == 2 and result["skipped"] == 1
    assert result["rendered"] == 0 and result["failed"] == 1
    assert result["failures"][0]["raw"].endswith("b.nef")
    assert calls == [("b.nef", "b.jpg", {"max_size": 900, "apply_xmp": False})]


def test_contact_sheet_preserves_order_orientation_and_size(tmp_path):
    first, second = tmp_path / "first.jpg", tmp_path / "second.jpg"
    PILImage.new("RGB", (100, 50), (255, 0, 0)).save(first)
    PILImage.new("RGB", (50, 100), (0, 0, 255)).save(second)
    data = headless.contact_sheet([first, second], columns=2, max_size=800)
    out = tmp_path / "sheet.jpg"
    out.write_bytes(data)
    with PILImage.open(out) as sheet:
        assert sheet.size == (640, 344)
        assert sheet.getpixel((160, 160))[0] > 180  # first input is the red tile at top-left
        assert sheet.getpixel((480, 160))[2] > 180  # second input is blue at top-right


def test_export_headless_flushes_open_image_and_uses_edit_xmp(monkeypatch, tmp_path):
    raw, edited, output = tmp_path / "raw.cr3", tmp_path / "edit.cr3", tmp_path / "out.jpg"
    raw.touch()
    edited.touch()
    Path(str(edited) + ".xmp").write_text("edit")
    calls = []

    def bridge_call(name, *args, **kwargs):
        calls.append((name, args))
        if name == "get_current_image":
            return {"image": {"filename": str(raw), "path": str(tmp_path)}}
        if name == "flush_history":
            return {"flushed": str(raw)}
        raise AssertionError(name)

    monkeypatch.setattr(server.bridge, "call", bridge_call)
    monkeypatch.setattr(headless, "render", lambda *args, **kwargs: {"out": str(args[1]), "seconds": 1})
    result = server.export_headless(str(raw), str(output), edit_from=str(edited))
    assert result["ok"] is True
    assert [c[0] for c in calls] == ["get_current_image", "flush_history"]


def test_export_headless_works_when_darktable_is_down(monkeypatch, tmp_path):
    # Headless export is the escape hatch when the GUI has crashed or hung,
    # so a failing bridge must not block rendering a raw given by path.
    from darktable_mcp.bridge import DarktableNotRunning

    raw, output = tmp_path / "raw.cr3", tmp_path / "out.jpg"
    raw.touch()

    def bridge_call(name, *args, **kwargs):
        raise DarktableNotRunning("darktable is not running.")

    monkeypatch.setattr(server.bridge, "call", bridge_call)
    monkeypatch.setattr(headless, "render", lambda *args, **kwargs: {"out": str(args[1]), "seconds": 1})
    result = server.export_headless(str(raw), str(output))
    assert result["ok"] is True and result["result"]["out"] == str(output)


def test_export_headless_bad_path_and_contact_sheet_errors(tmp_path):
    result = server.export_headless("missing", str(tmp_path / "missing" / "out.jpg"))
    assert result["ok"] is False and result["error"] == "bad_path"
    sheet = server.contact_sheet(str(tmp_path / "no-folder"))
    assert isinstance(sheet, server.Image)


def test_tool_render_proofs_and_headless_render_error(monkeypatch, tmp_path):
    source, destination = tmp_path / "raws", tmp_path / "proofs"
    source.mkdir()
    monkeypatch.setattr(headless, "render_proofs", lambda *args, **kwargs: {"total": 0, "rendered": 0})
    result = server.render_proofs(str(source), str(destination))
    assert result == {"ok": True, "result": {"total": 0, "rendered": 0}}

    raw = tmp_path / "single.cr3"
    raw.touch()
    monkeypatch.setattr(server.bridge, "call", lambda name, *args, **kwargs: {"image": {}})
    monkeypatch.setattr(headless, "render", lambda *args, **kwargs: (_ for _ in ()).throw(headless.RenderError("cli failed", "last output")))
    failed = server.export_headless(str(raw), str(tmp_path / "out.jpg"))
    assert failed["ok"] is False and failed["error"] == "render_error"
    assert failed["message"] == "cli failed" and failed["hint"] == "last output"


def test_export_headless_missing_edit_xmp(monkeypatch, tmp_path):
    raw, edited = tmp_path / "raw.cr3", tmp_path / "edit.cr3"
    raw.touch()
    edited.touch()
    monkeypatch.setattr(server.bridge, "call", lambda name, *args, **kwargs: {"image": {}})
    result = server.export_headless(str(raw), str(tmp_path / "out.jpg"), edit_from=str(edited))
    assert result["ok"] is False and result["error"] == "bad_path"
