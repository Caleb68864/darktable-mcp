"""Headless darktable-cli rendering and proof contact sheets."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Iterable

from PIL import Image, ImageDraw, ImageFont, ImageOps


DEFAULT_EXTS = (".cr3", ".cr2", ".nef", ".arw", ".raf", ".dng", ".orf", ".rw2")


class RenderError(RuntimeError):
    """A darktable-cli render failed; includes the command's final output lines."""

    def __init__(self, message: str, output: str = "") -> None:
        super().__init__(message)
        self.output = output


def find_cli() -> str:
    """Find darktable-cli, preferring the configured darktable binary directory."""
    name = "darktable-cli.exe" if os.name == "nt" else "darktable-cli"
    bin_dir = os.environ.get("DARKTABLE_BIN_DIR")
    if bin_dir:
        candidate = Path(bin_dir) / name
        if candidate.is_file():
            return str(candidate)
        # Accept either executable spelling in a configured directory.
        other = Path(bin_dir) / ("darktable-cli" if name.endswith(".exe") else "darktable-cli.exe")
        if other.is_file():
            return str(other)
    found = shutil.which(name) or shutil.which("darktable-cli") or shutil.which("darktable-cli.exe")
    if found:
        return found
    raise FileNotFoundError(
        "darktable-cli was not found. Set DARKTABLE_BIN_DIR to darktable's bin directory "
        "or add darktable-cli to PATH."
    )


MAX_EDGE = 16384
MAX_SHEET_IMAGES = 500


# An XMP sidecar with an empty history (see `render`, apply_xmp=False).
BLANK_XMP = """<?xml version="1.0" encoding="UTF-8"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="XMP Core 4.4.0-Exiv2">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
    xmlns:darktable="http://darktable.sf.net/"
   darktable:xmp_version="5"
   darktable:history_end="0"/>
 </rdf:RDF>
</x:xmpmeta>
"""


def render(
    raw: str | os.PathLike[str],
    out: str | os.PathLike[str],
    xmp: str | os.PathLike[str] | None = None,
    max_size: int = 0,
    quality: int = 95,
    timeout: float = 600,
    overwrite: bool = False,
    apply_xmp: bool = True,
) -> dict[str, str | float]:
    """Render a raw with darktable-cli, optionally applying a copied XMP sidecar."""
    raw_path, out_path = Path(raw), Path(out)
    if out_path.exists() and not overwrite:
        raise FileExistsError(f"output already exists: {out_path}")
    if not raw_path.is_file():
        raise FileNotFoundError(f"raw file does not exist: {raw_path}")
    if not out_path.parent.is_dir():
        raise FileNotFoundError(f"output folder does not exist: {out_path.parent}")
    if max_size < 0 or max_size > MAX_EDGE:
        raise ValueError(f"max_size must be between 0 and {MAX_EDGE}")
    quality = max(1, min(int(quality), 100))
    selected_xmp = Path(xmp) if xmp is not None else Path(str(raw_path) + ".xmp")
    if apply_xmp and xmp is None and not selected_xmp.is_file():
        selected_xmp = None  # no edit on disk: darktable-cli renders its defaults
    cli = find_cli()
    started = time.monotonic()
    temp_dir = tempfile.mkdtemp(prefix="dtmcp_render_")
    try:
        cmd = [cli, str(raw_path)]
        if not apply_xmp:
            # darktable-cli silently loads the sidecar sitting next to the photo unless it is
            # handed one; an empty history is the only way to get the unedited rendering.
            blank_xmp = Path(temp_dir) / "blank.xmp"
            blank_xmp.write_text(BLANK_XMP, encoding="utf-8")
            cmd.append(str(blank_xmp))
        elif selected_xmp is not None:
            copied_xmp = Path(temp_dir) / "edit.xmp"
            shutil.copy2(selected_xmp, copied_xmp)
            cmd.append(str(copied_xmp))
            # this render runs with a fresh configuration folder: without the user's own watermark
            # files in it, darktable would silently leave an own logo out of the picture
            from . import config
            own_marks = Path(config.config_dir()) / "watermarks"
            if own_marks.is_dir():
                shutil.copytree(own_marks, Path(temp_dir) / "watermarks")
        cmd.extend([str(out_path), "--hq", "true", "--apply-custom-presets", "false"])
        # darktable-cli's own options (incl. --width/--height) must precede --core; everything
        # after --core goes to the darktable core, which rejects them and prints usage.
        if max_size > 0:
            cmd.extend(["--width", str(max_size), "--height", str(max_size)])
        cmd.extend([
            "--core", "--configdir", temp_dir, "--library", ":memory:",
            "--conf", f"plugins/imageio/format/jpeg/quality={quality}",
        ])
        # this render runs with a fresh configuration, which would not know where the LUT files are
        from . import luts
        lut_dir, _source = luts.lut_folder()
        if lut_dir is not None:
            cmd.extend(["--conf", f"{luts.CONF_KEY}={lut_dir}"])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        output = "\n".join((proc.stdout or "", proc.stderr or "")).strip()
        if proc.returncode != 0:
            lines = output.splitlines()[-8:]
            raise RenderError(f"darktable-cli exited with status {proc.returncode}", "\n".join(lines))
        return {"out": str(out_path), "seconds": time.monotonic() - started}
    except subprocess.TimeoutExpired as exc:
        output = "\n".join(str(getattr(exc, key, "") or "") for key in ("stdout", "stderr"))
        raise RenderError(f"darktable-cli timed out after {timeout:g}s", "\n".join(output.splitlines()[-8:])) from exc
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def render_proofs(
    folder: str | os.PathLike[str],
    out_dir: str | os.PathLike[str],
    size: int = 900,
    jobs: int = 6,
    exts: Iterable[str] = DEFAULT_EXTS,
) -> dict[str, object]:
    """Render as-shot JPEG proofs for raw files in one folder, skipping existing proofs."""
    if not 16 <= size <= MAX_EDGE:
        raise ValueError(f"size must be between 16 and {MAX_EDGE} pixels")
    source, destination = Path(folder).expanduser(), Path(out_dir).expanduser()
    if not source.is_dir():
        raise NotADirectoryError(f"source folder does not exist: {source}")
    destination.mkdir(parents=True, exist_ok=True)
    allowed = {e.lower() if e.startswith(".") else "." + e.lower() for e in exts}
    files = sorted(p for p in source.iterdir() if p.is_file() and p.suffix.lower() in allowed)
    skipped = [p for p in files if (destination / f"{p.stem}.jpg").exists()]
    pending = [p for p in files if p not in skipped]
    failures: list[dict[str, str]] = []
    first_by_output: dict[str, Path] = {}
    renderable: list[Path] = []
    for raw in pending:
        output_name = f"{raw.stem}.jpg"
        first = first_by_output.get(output_name)
        if first is None:
            first_by_output[output_name] = raw
            renderable.append(raw)
        else:
            failures.append({"raw": str(raw), "error": f"output name collides with {first}"})

    def one(raw: Path) -> None:
        render(raw, destination / f"{raw.stem}.jpg", max_size=size, apply_xmp=False)

    with ThreadPoolExecutor(max_workers=max(1, min(16, int(jobs)))) as pool:
        futures = {pool.submit(one, p): p for p in renderable}
        rendered = 0
        for future in as_completed(futures):
            raw = futures[future]
            try:
                future.result()
                rendered += 1
            except Exception as exc:  # report per-file errors and continue the batch
                failures.append({"raw": str(raw), "error": str(exc)})
    return {
        "total": len(files), "rendered": rendered,
        "skipped": len(skipped), "failed": len(failures), "failures": failures,
    }


def contact_sheet(
    images: Iterable[str | os.PathLike[str]],
    out: str | os.PathLike[str] | None = None,
    columns: int = 6,
    max_size: int = 2400,
    label: bool = True,
) -> bytes:
    """Build a labeled JPEG grid, keeping input order and honoring EXIF orientation."""
    paths = [Path(p).expanduser() for p in images]
    if not paths:
        raise ValueError("at least one image is required")
    if len(paths) > MAX_SHEET_IMAGES:
        raise ValueError(f"too many images for one contact sheet ({len(paths)}); the limit is {MAX_SHEET_IMAGES}")
    if isinstance(columns, bool) or not isinstance(columns, int):
        raise ValueError("columns must be an integer")
    columns = min(len(paths), max(1, min(columns, 30)))
    max_size = max(1, int(max_size))
    tile = max(1, min(320, max_size // columns))
    label_h = 24 if label else 0
    rows = (len(paths) + columns - 1) // columns
    sheet = Image.new("RGB", (columns * tile, rows * (tile + label_h)), "white")
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()
    readable = 0
    for index, path in enumerate(paths):
        col, row = index % columns, index // columns
        x, y = col * tile, row * (tile + label_h)
        try:
            with Image.open(path) as opened:
                image = ImageOps.exif_transpose(opened).convert("RGB")
                image.thumbnail((tile, tile), Image.Resampling.LANCZOS)
            sheet.paste(image, (x + (tile - image.width) // 2, y + (tile - image.height) // 2))
            readable += 1
            if label:
                draw.text((x + 4, y + tile + 4), path.stem, fill="black", font=font)
        except Exception:
            draw.rectangle((x, y, x + tile - 1, y + tile - 1), fill=(220, 220, 220))
            draw.text((x + 4, y + tile // 2 - 12), path.stem, fill=(40, 40, 40), font=font)
            draw.text((x + 4, y + tile // 2 + 2), "unreadable", fill=(40, 40, 40), font=font)
    if not readable:
        raise ValueError("no readable images")
    # Scale the full canvas down if labels/rows exceed the requested longest edge.
    if max(sheet.size) > max_size:
        sheet.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
    import io

    buffer = io.BytesIO()
    sheet.save(buffer, format="JPEG", quality=90)
    data = buffer.getvalue()
    if out is not None:
        Path(out).write_bytes(data)
    return data
