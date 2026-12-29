# dark-table-mcp

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](#license)
[![darktable 5.6.0](https://img.shields.io/badge/darktable-5.6.0%20(Lua%209.7.0)-orange.svg)](https://www.darktable.org/)

> **Tell Claude how you want a photo to look — and watch darktable change it live.**

**dark-table-mcp** is a [Model Context Protocol](https://modelcontextprotocol.io) server that turns
Claude into a hands-on photo-editing and library assistant for [darktable](https://www.darktable.org/).
You describe the look you're after in plain language — *"open the barn photo, make it warmer and
moodier, and lift the shadows"* — and Claude drives the real sliders in your **live** darktable
darkroom. The image re-renders in front of you as it works. You never have to know which module or
slider does what; that knowledge lives in the server.

Beyond editing, Claude can browse and organize your library: rate and label photos, add tags and
metadata, geotag, apply and save styles, batch a look across a whole selection, and export finished
files.

Validated against **darktable 5.6.0** (Lua API 9.7.0) on Windows and **darktable 5.6.2** on Linux
(a real 75-photo batch — see `docs/plans/2026-12-06-linux-batch-editing-improvements.md`).

---

## See it in action

Claude edited this barn-under-the-northern-lights shot **live** — a single instruction to reveal
the near-black foreground while keeping the aurora vivid. It lifted the shadows to bring out the
barn and field, protected the intense red highlights, and added contrast and vibrance for pop,
checking its own `get_preview` along the way.

| Before | After |
|:------:|:-----:|
| ![Barn under the aurora, before editing — the barn and foreground are crushed to near-black silhouette](docs/images/barn-aurora-before.jpg) | ![The same photo after Claude's live edit — the barn and field are revealed with detail while the red-and-green aurora stays vivid](docs/images/barn-aurora-after.jpg) |

*Straight-out-of-camera raw (left) vs. Claude's live darktable edit (right).*

---

## Highlights

- **Live, conversational editing.** Claude nudges exposure, white balance, contrast, saturation,
  vibrance, shadows, highlights and more on the photo open in your darkroom — you see every change
  land in real time.
- **Crop and straighten.** `crop` takes a box (or an aspect ratio such as `4:5`) as fractions of the
  photo; `straighten` levels a tilted horizon and trims the empty corners. Both are previewed and
  verified, and existing masks stay on the same picture content.
- **Tone and colour by range.** `tone_equalizer` lifts or darkens the shadows, midtones or highlights
  (fitting darktable's brightness map first); `color_equalizer` changes the saturation, brightness or
  hue of one colour (`green`, `skin`, `sky` ...).
- **Semantic "looks."** One-word vibes like `moody`, `cinematic`, `golden`, `vivid`, or `faded`
  move several controls together for a coherent starting point, then Claude fine-tunes to taste.
- **See-the-result preview.** `get_preview` renders the current edit to an actual image Claude can
  *look at*, so it edits with its eyes open — make a change, check it, decide the next move.
- **Styles, including imported packs.** Apply, create, export, and delete darktable styles. Import
  downloaded `.dtstyle` files — including LUT-based look packs — and apply them live.
- **A ready-made starter pack.** `build_starter_styles` bakes 21 curated `MCP - …` styles straight
  from the live pipeline, so Claude has a rich palette of looks to reach for.
- **Full library organizing.** Star ratings, color labels, keyword tags, metadata
  (title/creator/…), read-only EXIF, and GPS geotagging.
- **Local edits.** Drawn masks (circle, ellipse, polygon — straight or smooth — gradient and brush stroke)
  restrict any module to part of the photo, and a module can be given extra instances, each with its
  own mask: brighten a face *and* darken a sky with two exposure instances. `retouch` heals or clones
  away blemishes and dust spots.
- **Batch over a selection.** Most organizing tools and `apply_style` accept `all_selected=true`
  to act on the entire lighttable selection at once. `copy_edit` clones one good edit onto a burst.
- **Real exports.** Write the edited photo out to a genuine JPEG / PNG / TIFF at full or capped
  resolution.
- **Robust, diagnosable errors.** Tools never crash the conversation — they return structured
  results, and a dedicated `diagnose` tool troubleshoots the connection when something's off.

---

## How it works

Claude calls an MCP tool; the Python bridge shells out to darktable's own bundled `gdbus.exe` to
invoke the DBus `Remote.Lua` method, which runs a small companion Lua helper **inside your live
darktable session**. That helper moves the real GUI sliders (via darktable's action system), and
the darkroom re-renders. Results come back as JSON.

```
  You ──▶ Claude ──▶ MCP tool (server.py)
                          │
                          ▼
                   bridge.py  ──▶  gdbus.exe  ──▶  darktable DBus
                          │                        org.darktable.service.Remote.Lua
                          │                              │
                          │                              ▼
                          │                   dtmcp.lua helper  (in the LIVE session)
                          │                              │
                          │                              ▼
                          │                   darkroom re-renders  🖼️  (you see it change)
                          ▼                              │
                     JSON reply  ◀───────────────────────┘
```

The Lua helper (`darktable_mcp/lua/dtmcp.lua`) is **auto-injected over DBus on first use** — you do
**not** need to edit `luarc` or install anything into darktable. Because everything runs inside the
one already-open session, there's no second process and no database-lock contention.

For the full architecture and design rationale, see
[`docs/plans/2026-07-05-darktable-mcp-design.md`](docs/plans/2026-07-05-darktable-mcp-design.md).

---

## Requirements

- **darktable 5.x** with Lua support enabled (`LuaEnabled = true`) and the **GUI running**. This
  bridge drives a live session; `darktable-cli` does not expose it.
- **Python 3.10+**, and `mcp<2` (pinned — mcp 2.x removed `mcp.server.fastmcp`).
- **Windows:** paths default to `C:\Program Files\darktable\bin` (the folder containing
  `gdbus.exe` and `darktable.exe`); override with `DARKTABLE_BIN_DIR`.
- **Linux / macOS:** `gdbus`, `darktable` and `darktable-cli` are found on `PATH`; the config dir is
  `$XDG_CONFIG_HOME/darktable` (`~/.config/darktable`). No configuration needed for a normal install.
- **Headless tools** (`export_headless`, `render_proofs`) also need `darktable-cli`; `contact_sheet`
  uses Pillow (installed as a dependency).

---

## Installation

Clone the repo, then install it (editable) into your environment:

```powershell
git clone https://github.com/yourname/dark-table-mcp.git
cd dark-table-mcp

# with uv (recommended)
uv venv
uv pip install -e .

# …or with plain pip
pip install -e .
```

This installs the `darktable-mcp` entry point (defined in `pyproject.toml`).

> **uv note:** `uv pip install` needs a virtual environment. Run `uv venv` first (as above), then
> `uv pip install -e .` installs into that venv.

---

## Configuration for an MCP client

Point your MCP client at the installed `darktable-mcp` entry point. On Windows this lives in your
venv's `Scripts` directory.

**Claude Desktop** — add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "darktable": {
      "command": "C:\\path\\to\\dark-table-mcp\\.venv\\Scripts\\darktable-mcp.exe",
      "env": {
        "DARKTABLE_BIN_DIR": "C:\\Program Files\\darktable\\bin",
        "DARKTABLE_MCP_TIMEOUT": "30"
      }
    }
  }
}
```

Both `env` entries are optional — omit them to use the defaults (bin dir
`C:\Program Files\darktable\bin`, timeout 30 seconds).

**Claude Code** — register the same command as an MCP server, e.g.:

```powershell
claude mcp add darktable -- "C:\path\to\dark-table-mcp\.venv\Scripts\darktable-mcp.exe"
```

### Linux and macOS

Install `gdbus` (the `glib2` package on many Linux distributions; `libglib2.0-bin` on Debian and
Ubuntu) and ensure it is on `PATH`. darktable must be running with its DBus service available.
No `DARKTABLE_BIN_DIR` is needed; the bridge finds `gdbus` and darktable binaries on `PATH`.

For Claude Code, point to the executable in your virtual environment:

```sh
claude mcp add darktable -- /path/to/.venv/bin/darktable-mcp
```

For a JSON `mcpServers` configuration, use the same POSIX executable path:

```json
{
  "mcpServers": {
    "darktable": {
      "command": "/path/to/.venv/bin/darktable-mcp"
    }
  }
}
```

### Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `DARKTABLE_BIN_DIR` | `C:\Program Files\darktable\bin` on Windows; empty on Linux/macOS (binaries from `PATH`) | darktable's `bin` folder — where `gdbus.exe` (and `darktable.exe`) live. The bundled `gdbus` is preferred on Windows so the DBus session bus matches the one darktable registered on. |
| `DARKTABLE_MCP_TIMEOUT` | `30` | Default per-call timeout, in seconds. Raise it for slow full-resolution exports of large raws. |
| `DARKTABLE_CONFIG_DIR` | OS default | darktable's config dir (lock files live here). Linux/macOS `~/.config/darktable`, Windows `%LOCALAPPDATA%\darktable`. |
| `DARKTABLE_MCP_SETTLE` | `30` | Seconds `restart_darktable` waits after darktable answers, before driving it (a just-launched GUI building thumbnails crashes under rapid actions). |

---

## Usage — the live loop

**Open darktable first.** The server talks to a running GUI session, so launch darktable and let
it finish loading before you start.

Then just talk to Claude. A realistic exchange:

> **You:** Open the barn photo and make it warmer and moodier.
>
> **Claude:** *calls `open_in_darkroom("barn")`, then `apply_look("moody")`, then `get_preview` to
> see the result* — "Here's the barn with a moodier grade: cooler-then-warm balance, deeper
> shadows, a touch less saturation. Want it warmer still, or should I open the shadows back up?"
>
> **You:** A bit warmer, and lift the shadows so the barn wall isn't so dark.
>
> **Claude:** *calls `adjust("warmth", "up", 2)` and `adjust("shadows", "up", 3)`, previews again* —
> "Warmer and the wall reads better now. Happy with this? I can save it as a reusable style."
>
> **You:** Love it — save it and give it 4 stars.
>
> **Claude:** *`create_style_from_current("Barn Dusk")`, `set_rating(4)`* — "Saved and rated."

The rhythm is: **open → apply a look → preview → nudge → preview → save/rate/export.** Claude reads
the built-in `darktable_guide` to translate your words ("moody", "faded", "punchier") into the
right controls.

---

## Tools reference

The server exposes **83 tools**. All editing/organizing tools act on the photo currently open in
the darkroom by default; those noted below accept `all_selected=true` to act on the entire
lighttable selection instead.

### Editing

| Tool | Parameters | Description |
|---|---|---|
| `open_in_darkroom` | `query=""`, `image_id=None`, `folder=""` | Open a photo in the darkroom, so edits are visible. `query` is a filename substring; when several library photos match, the first opens and the result reports `match_count` and `other_candidates` (id, filename, folder, version). Pass `image_id` (exact; needed for virtual copies) and/or `folder` to choose. |
| `get_current_image` | — | Report which photo is open in the darkroom (the one edits apply to): id, folder, rating, raw?, size, edited?, key EXIF. |
| `adjust` | `control`, `direction`, `amount=3` | Nudge one control and watch it change live. `control`: any name from the controls table below (brightness/exposure, warmth, tint, contrast, saturation, vibrance, shadows, highlights, local_contrast, sharpen, dehaze, vignette, grain, chroma, …). `direction`: up/down. `amount`: 1 (tiny) – 10 (large). |
| `reset_current` | — | Discard all edits on the current photo and start over. (Re-applies darktable's scene-referred defaults, incl. color calibration — not the camera's as-shot look.) |
| `set_control` | `control`, `value` | Set an **exact** value in real units (e.g. `exposure` 1.2 EV, `shadows` 10). Returns the value darktable applied (real units; `clamped: true` if it was past the slider's limit). Prefer this over `adjust` for repeatable edits. |
| `set_module` | `module`, `enabled` | Turn any module on/off: every name from `list_modules` (e.g. `lens`, `monochrome`, `bloom`) plus the older friendly names (`denoise`, `color_calibration`, `shadows_highlights`, `color_balance`, `local_contrast`, `dehaze`, `tone_equalizer`, `color_equalizer`, ...). |
| `list_modules` | `search=""` | The 59 darktable modules this server can drive, each with its purpose, number of drivable settings, whether masks work on it and whether it is raw-only. `search` filters by name or purpose. |
| `describe_module` | `module` | One module's drivable settings: sliders (hard `min`/`max`, `usual` range, `default`, `unit` where known), dropdowns (`options`) and toggles. `only_when` marks a setting darktable shows only in some modes and says which setting reveals it. |
| `set_module_params` | `module`, `params`, `instance=0` | Set sliders, dropdowns and toggles of any listed module, several at once (`{"strength": 40, "size": 30}`); validated before anything changes, switches the module on, reports clamped values. A setting darktable shows only in some modes (highlight reconstruction's per-method settings, demosaic's capture sharpening, local contrast's two modes, denoise's per-mode settings, color calibration's illuminant settings, ...) works when the setting that reveals it is given in the same call (`{"method": "guided laplacians", "iterations": 30}`); otherwise the reply names what it needs. 385 settings across the 59 modules, each checked against a live darktable 5.6.0. |
| `set_white_balance` | `mode` | `as_shot` (the camera's WB) or `camera_reference` (D65). |
| `crop` | `left`, `top`, `right`, `bottom`, `aspect=None` | Crop to a box given as fractions of the whole (uncropped) photo as displayed; `crop(0, 0, 1, 1)` removes the crop. `aspect` (`"3:2"`, `"4:5"`, `"1:1"`, `"16:9"`, `"original"`) picks the largest centred box of that shape inside the given box. Reports the final box, pixel size and aspect. |
| `straighten` | `degrees`, `crop_to_fit=true` | Rotate by -10 to 10 degrees (positive = counter-clockwise on screen) to level a horizon; `crop_to_fit` trims the empty corners at the photo's own aspect ratio. `0` removes it. |
| `tone_equalizer` | `shadows=0`, `midtones=0`, `highlights=0`, `auto_mask=true` | Lighten or darken the dark, middle or bright tones by EV (-2..2 each) with the tone equalizer; the three ranges fade into each other and every call sets all three. `auto_mask` first runs darktable's own auto-adjust of the module's brightness map (about 10 s) so the bands land on the photo's real tones. Refuses curves that would squeeze or swap tones. Raw and JPEG. |
| `tone_curve` | `points=None`, `interpolation="smooth"`, `a=None`, `b=None` | Shape tones with a curve (darktable's tone curve): `points` are `[input, output]` pairs in lightness 0–100 of the finished picture, e.g. `[[25, 20], [75, 82]]` for an S-curve; black and white stay fixed unless a point at 0 or 100 is given. Each call replaces the curve; without `points` it returns the current one. Works on lightness after the tone mapper ("Lab, linked channels"). `a` and `b` are curves on the Lab colour axes (−128–128, 0 = grey; a: green to magenta, b: blue to yellow), e.g. `b=[[-40, -40], [0, 0], [40, 55]]` for richer yellows or `b=[[0, 6]]` for a warm cast; using one switches the module to "Lab, independent channels". |
| `rgb_curve` | `red=None`, `green=None`, `blue=None`, `interpolation="smooth"`, `all_channels=None`, `preserve_colors=None` | One curve per colour channel (darktable's rgb curve, independent channels): each is `[input, output]` pairs on a 0–100 scale with middle grey at 50, e.g. `red=[[75, 79]], blue=[[75, 71]]` for warmer highlights. Raising a channel adds its colour, lowering adds the opposite (red↔cyan, green↔magenta, blue↔yellow). A channel not given keeps its curve; without any channel it returns the current curves. The tool places the module after the tone mapper so the scale matches the picture as seen (the photo's module order then shows as "custom"). `all_channels` gives one curve for all three channels instead (linked channels), with `preserve_colors` choosing how colours are kept (`"luminance"`, `"none"`, `"max RGB"`, …). |
| `lens_correction` | `find=""`, `lens=""`, `camera=""`, `focal_length=None`, `aperture=None`, `distance=None` | Which lens the lens correction corrects for. Without arguments: the module's state (method, corrections, camera, lens, shooting data, whether camera and lens are in the Lensfun database). `find="tamron 17-50"` searches the lens database, lenses fitting the camera's mount first. `lens="<exact name>"` chooses a lens by hand (for photos that do not name theirs); `focal_length` / `aperture` / `distance` correct the shooting data. The module's other settings go through `set_module_params("lens", ...)`. Set `DARKTABLE_LENSFUN_DIR` if the database is not found. |
| `channel_mixer` | `red=None`, `green=None`, `blue=None`, `grey=None`, `colorfulness=None`, `brightness=None` | The channel mixer of color calibration. `grey=[from_red, from_green, from_blue]` makes the photo black-and-white with those channel weights (scaled to add up to 1), like a coloured filter on film: `[0.9, 0.3, -0.2]` darkens a blue sky; `[0, 0, 0]` returns to colour. `red` / `green` / `blue` say what each output channel is made of (unchanged: `[1, 0, 0]`, `[0, 1, 0]`, `[0, 0, 1]`). `colorfulness` / `brightness` = `[where_red, where_green, where_blue]` strengthen or mute colours, or lighten or darken, by which channel is strong in a place (`colorfulness=[0.2, 0.2, 0.2]` more colour everywhere with greys left grey; `brightness=[0, 0, -0.2]` darkens blues most); `[0, 0, 0]` switches either off. A row not given is kept; without arguments it returns the current mix. The white balance part of the module is not touched. |
| `apply_lut` | `file=""`, `search=""`, `color_space="sRGB"`, `interpolation="tetrahedral"` | Give the photo a colour look from a LUT file (`.cube`, `.3dl`, HaldCLUT `.png`) with darktable's LUT 3D module. Without `file` it lists the LUT files (filtered by `search`) and the one in use; `file="<path as listed>"` applies one. darktable only reads LUTs from its "3D lut root folder" (preferences > processing); the tool takes that folder from darktable's settings or `DARKTABLE_LUT_DIR`, refuses a file darktable could not read (with the reason), and warns when the picture did not change. Dial a look back with `set_blend("lut3d", opacity=50)`. |
| `add_frame` | `size_percent=None`, `color=None`, `aspect=None`, `position=None`, `line_percent=None`, `line_color=None`, `line_offset=None` | Put a coloured border around the photo (darktable's framing module): a white mat, a black frame, a square canvas (`aspect="1:1"`). The border is added outside the picture, nothing is cropped. `color` is a name, `"#rrggbb"` or `[r, g, b]`; `position` places the photo in the frame; `line_percent` adds a thin decorative line. A setting not given is kept; without arguments it returns the current frame. Add it last: it changes the picture's size. |
| `add_watermark` | `text=None`, `position=None`, `size_percent=None`, `color=None`, `opacity=None`, `font=None`, `shadow=None`, `offset=None`, `rotation=None`, `file=None` | Put a line of text (signature, copyright) or a logo on the picture with darktable's watermark module. `position` is a named place ("bottom right", "centre", ...), `size_percent` the mark's width in percent of the picture's width; `shadow` keeps text readable; `file` uses a marker file (darktable's own, or your own `.svg`/`.png` from the `watermarks` folder of darktable's configuration; a `.png` ignores text, colour and font, and the result says so). A setting not given is kept; without arguments it returns the current watermark. |
| `color_equalizer` | `hue`, `saturation=None`, `brightness=None`, `hue_shift=None` | Change one of eight hues (`red`, `orange`, `yellow`, `green`, `cyan`, `blue`, `lavender`, `magenta`; `skin`, `sky`, `foliage`, `teal`, `purple` also work): saturation and brightness in percent (-100..100), hue_shift in degrees (-180..180). Raw and JPEG. |
| `demosaic` | `method=None`, `lmmse_refine=None`, `dual_threshold=None` | Choose how a raw photo's sensor data becomes full-colour pixels (the demosaic module's method, which no action reaches): `"RCD"` (default), `"AMaZE"`, `"LMMSE"` (noisy photos), `"VNG4"`, `"PPG"`, the dual methods, or the X-Trans methods on a Fujifilm raw. `lmmse_refine` and `dual_threshold` belong to LMMSE and the dual methods. Without arguments it returns the current method and the ones the photo can take. |
| `rgb_levels` | `black=None`, `grey=None`, `white=None`, `channel="all"`, `preserve_colors=None` | Black, grey and white points with darktable's rgb levels module (drag handles in darktable, so no other tool reaches them). `black`/`white` are the input values (0–1) that become pure black and white, `grey` places the midtones between them; `channel` is `"all"` or one of `"red"`, `"green"`, `"blue"` for a per-channel correction. A point not given is kept; without arguments it returns the current points. |
| `color_zones` | `select_by="hue"`, `saturation=None`, `lightness=None`, `hue_shift=None`, `width=None`, `strong=None` | darktable's color zones: change saturation (percent), lightness (EV) or hue (degrees) only in chosen zones, picked by colour, by lightness or by chroma. Each curve is a list of `[at, amount]` points (`at`: colour-wheel degrees or a name such as `"sky"`; 0-100 for lightness and chroma); the change fades out `width` away from each point. `select_by="lightness", saturation=[[0, -80]], width=25` takes the colour out of the shadows; `select_by="chroma", saturation=[[90, -40]], width=40` tames only the loudest colours. A curve not given is kept; without curves it returns the current state. |
| `apply_recipe` | `recipe`, `reset=true` | Apply a named recipe (`night_lights`, `indoor_gym`) or a list of steps `{"control","value"}` / `{"module","enabled"}` / `{"white_balance"}`. Steps are spaced ~400 ms apart. |
| `list_recipes` | — | Names of the built-in recipes. |

`adjust` reports `ok: false` if darktable isn't in the darkroom or the slider didn't read back — an
edit that silently didn't land is an error, not a success.

**Lighting lessons baked into the recipes:** holiday/light displays → color calibration **off**
(it neutralises coloured lights to white-blue), low shadow lift (~10) and denoise at night. Indoor
gyms / tungsten / LED → color calibration off **and** white balance `as_shot` (with calibration off,
darktable otherwise leaves WB at D65 and the frame goes orange).

### Looks & styles

| Tool | Parameters | Description |
|---|---|---|
| `list_looks` | — | List the one-word semantic looks available to `apply_look`. |
| `apply_look` | `look` | Apply a one-word semantic look (e.g. `moody`, `golden`) by nudging several controls together. |
| `list_styles` | — | List the saved styles (looks) available in darktable. |
| `apply_style` | `name`, `all_selected=false` | Apply a saved style to the current photo — or the whole selection. |
| `create_style_from_current` | `name`, `description=""` | Save the current photo's edit as a reusable named style. |
| `build_starter_styles` | `image_query` | Build the 21 `MCP - …` starter styles on the given photo and save them (the photo's edits are reset afterward, leaving it untouched). |
| `import_style` | `path` | Import a `.dtstyle` file (e.g. a downloaded style or LUT-based look pack). |
| `export_style` | `name`, `directory` | Export a saved style to a `.dtstyle` file to share or back up. |
| `delete_style` | `name` | Delete a saved style by name. |
| `copy_edit` | `from_query`, `all_selected=false`, `from_image_id=None`, `from_folder=""` | Copy the full edit from one photo (matched by filename substring) onto the current photo or the whole selection. If several photos match, nothing is changed and the `ambiguous_source` error lists `candidates`; repeat with `from_image_id` or `from_folder`. |
| `get_edit` | `image_id=None` | Read-only: list the modules in a photo's active edit (the open photo, or any library photo by id): internal and friendly name, instance (each extra instance is its own row, with a `selector` such as `exposure:1`), enabled, drawn or parametric mask, whether darktable applied it automatically, whether it is technical plumbing, plus `history_end`. Shows what an edit consists of before `copy_modules`. |
| `copy_modules` | `from_query`, `modules`, `all_selected=false`, `include_masks=true`, `from_image_id=None`, `from_folder=""`, `allow_technical=false` | Copy only the named modules (latest settings, blend settings, and the drawn shapes they use) from one photo onto the open photo or the whole selection, leaving the target's other modules alone: "copy the colour grade, not the crop or retouch". Colliding mask ids are renumbered; differing size or orientation warns. A bare module name also copies its enabled extra instances (added to the target as new instances, never overwriting the target's own); `exposure:1` copies exactly that instance and replaces the target's instance 1 (see "Copying module instances"). Plumbing modules (`rawprepare`, `demosaic`, `colorin`, `colorout`, `gamma`, `finalscale`) need `allow_technical`. A batch is checked completely before anything is applied and reports each photo. |

### Preview

| Tool | Parameters | Description |
|---|---|---|
| `get_preview` | `max_size=1024`, `grid=false`, `region=null`, `show_masks=false` | Render the current darkroom edit to a JPEG (long edge capped at `max_size`, 64–4096) so Claude can **see** the result. Aids for placing masks and retouch spots: `grid` overlays a labelled coordinate grid, `region=[x0, y0, x1, y1]` returns an enlarged crop (grid labels stay in full-photo coordinates), `show_masks` outlines existing masks and retouch spots by module name. |
| `compare_preview` | `against="original"`, `max_size=1024`, `layout="side_by_side"`, `region=null`, `checkpoint=""` | One image with two labelled halves: the reference ("BEFORE") and the current edit ("AFTER"). `against="original"` is the photo with no edits, rendered by a separate `darktable-cli` process with its own throw-away config and in-memory library, so the live edit, the open photo and the library are untouched; `against="checkpoint"` uses a state saved by `mark_checkpoint` (`checkpoint` names it, empty = latest). `max_size` is the long edge of each half (64–2048); `layout` is `side_by_side` or `stacked`; `region` zooms both halves into the same area. |
| `measure_photo` | `points=None`, `regions=None`, `as_seen_by=""`, `instance=0` | Numbers for the current edit: luminance percentiles and histogram, clipped highlights/shadows, plain-language findings, and the luminance, hue and chroma at chosen points or inside regions, in the units `add_parametric_mask` takes. `as_seen_by="exposure"` measures the picture as that module receives it (what its parametric mask compares against; needs darktable-cli). |
| `show_effect` | `module`, `instance=0`, `max_size=1024` | Where one module changes the photo, i.e. the real footprint of its masks (drawn, parametric, feathered, combined): numbers (share of the picture changed, largest change, brightness shift, bounding box, spread over a 3x3 grid) plus a picture with the changed parts tinted yellow. Rendered twice by `darktable-cli` (with and without the module); the live edit is untouched. |
| `mark_checkpoint` | `name=""` | Save the open photo's current edit (a copy of its XMP sidecar, kept in a temp folder owned by the server) so an experiment can be undone. The last 10 per photo are kept; the result lists them. |
| `restore_checkpoint` | `name=""` | Put the open photo's edit back to a checkpoint (empty = the latest), as one undoable step in darktable. |

### Local edits: masks and retouch

Positions are fractions of the photo as `get_preview` shows it (x: 0 left → 1 right, y: 0 top → 1
bottom); sizes are fractions of its width. Orientation, crop and the raw sensor border are
accounted for. To place shapes accurately: `get_preview(grid=true)`, zoom into small areas with
`region`, then check with `show_masks=true`.

| Tool | Parameters | Description |
|---|---|---|
| `add_mask` | `module`, `shapes`, `invert=false`, `replace=false`, `instance=0` | Limit a module (e.g. `exposure`, `color_balance`) to drawn shapes: `circle`, `ellipse`, `polygon` (`"smooth": true` makes it a closed curve through the points, like darktable's path tool) or `gradient`, each with optional `feather`, `opacity` and `combine`. The module must already be part of the edit. `instance` picks an extra instance of the module (see `add_module_instance`). |
| `add_module_instance` | `module`, `name=""`, `settings=null` | Add a second (third, …) instance of a module that is already in the edit, so one module can do two local jobs. It starts as a copy of the first instance, switched on, with no mask and opacity 100, and returns its `instance` number (1, 2, …), which every mask and blend tool and `set_control` take as `instance=`. `settings` overrides parameters of the copy: for `exposure`, `{"exposure": EV, "black": level}`. Not for modules darktable runs once (white balance, colour profiles, crop, orientation, …), modules without blending, or `retouch`. At most 9 instance numbers per module. |
| `remove_module_instance` | `module`, `instance` | Switch an extra instance off (history cannot be deleted through the sidecar, so it stays, disabled, and keeps its number). |
| `edit_mask` | `module`, `shape_id`, `changes=None`, `move=None`, `scale=None`, `remove=false`, `instance=0` | Adjust or remove one shape of a mask (or one retouch spot) in place: shift it with `move`, resize with `scale`, set any of its keys with `changes`, or delete it. Ids come from `list_masks`. |
| `clear_mask` | `module`, `kind="all"`, `instance=0` | Remove a module's mask: `kind` `all` (default), `drawn` or `parametric`. `clear_mask("retouch")` removes every retouch spot. |
| `list_masks` | — | List modules that carry masks, retouch spots or a changed opacity/blend mode, and every extra instance (with its `instance` number and `name`): shape positions (a polygon reports `smooth`), blend settings and tone/colour ranges. |
| `retouch` | `spots`, `replace=false` | Remove blemishes, dust and distractions: each spot is a circle/ellipse/polygon/brush with `mode` `heal` (default), `clone`, `blur` or `fill`, and an optional `source_x`/`source_y`. |
| `set_blend` | `module`, `opacity`, `blend_mode`, `mask_feather`, `mask_blur`, `mask_contrast`, `mask_brightness`, `instance=0` | Change how a module is mixed in: opacity 0-100 %, a blend mode (`normal`, `multiply`, `screen`, `overlay`, `softlight`, `hardlight`, `lighten`, `darken`, `difference`, `average`, `addition`, `subtract`; scene-referred modules offer only `normal`, `multiply`, `difference`, `average`, `addition`, `subtract`), and, for a module with a mask, feather/blur/contrast/brightness of the mask edge. Only the arguments given change. |
| `add_parametric_mask` | `module`, `channel`, `low`, `high`, `soft`, `invert=false`, `replace=false`, `instance=0` | Limit a module to a tone or colour range of its own input: `channel` `luminance` (0-100), `hue` (colour wheel 0-360, `low` > `high` wraps through red) or `chroma` (0-100; hue and chroma for scene-referred RGB modules). Combines with a drawn mask (both must apply) and with other channels. |

**Module instances.** darktable stores an extra instance as a history entry whose `multi_priority` is its
number (0 is the module itself) and lists it in the sidecar's `darktable:iop_order_list` (the pipeline
order as `module,instance,…`); an entry whose instance is missing from that list is ignored, so the list
is always written out in full with the new instance right after the last one. This was derived from
darktable 5.6.0's source and what darktable itself writes after "duplicate instance", and checked by
rendering (jpg and raw): a +1 EV exposure with a second instance at -1 EV masked to a circle renders the
circle like the unedited photo and everything else at +1 EV; without the order list the second instance
is silently dropped. Instances can be masked, blended and edited independently. Their sliders are set
with `set_control(..., instance=N)` through darktable's action system (which numbers instances by pipeline
position; the server works that out from the sidecar), and `add_module_instance` can set exposure directly.
`adjust`, `apply_look` and recipes act on a single instance, the one darktable last used, so do those
before adding instances.

**Copying module instances.** `copy_modules(["exposure"])` copies the base instance and every enabled extra
instance (with its mask and label), creating the instances on the target and writing the target's module
order list like `add_module_instance` does. The rules: the base instance replaces the target's base; an extra
instance is *added* to the target, keeping its number when the target has no instance with that number and
taking the next free one otherwise (`source_instance` in the result), so the target's own extra instances are
never overwritten and copying the same name twice adds the instances twice; `copy_modules(["exposure:1"])`
copies exactly that instance and replaces the target's instance 1 (creating it when missing), the way to
refresh an instance; `exposure:0` is the base alone. New instances sit after the module's last instance in
the target's order. Switched-off extra instances are left behind unless named. Refused with a clear code:
a target module order other than darktable 5.x's built-in one (`unsupported_order`), `module:N` onto a target
that has no settings for the base instance (`target_needs_base`), more than 9 instances (`too_many_instances`),
modules that cannot have instances. Checked with darktable-cli renders of plain.jpg: a source with exposure
+1 EV and instance 1 at -1 EV masked to a circle renders pixel-identical (difference 0) once copied by name
onto a second photo; onto a target with its own masked instance 1 the copy becomes instance 2 and the render
is identical to the same edit built natively; `exposure:1` onto that target replaces only its instance 1.

darktable's Lua API cannot draw shapes, so these tools edit a copy of the photo's XMP sidecar and
load it back into the live session (one undo step in darktable). This needs darktable's "write
sidecar file for each image" preference left on (the default), and is verified against darktable
5.6.0's formats — other versions are refused with `unsupported_version` rather than guessed at.
Positions follow `straighten`: the rotation it writes (a plain rotation, with or without the automatic
crop to fit) is part of the coordinate mapping, so a new shape lands where requested and `list_masks`
and `get_preview(show_masks=true)` report existing shapes where they are drawn after the rotation. Any
other use of rotate-and-perspective (lens shift, shear, aspect adjustment, a rotation set to more than
45 degrees, a custom module order) and lens correction, liquify and the like are not modelled: positions
are approximate and the tools say so in `warnings`. A mask on a module that runs before the rotation
(for example `hazeremoval` or `denoiseprofile`) is refused while a rotation is active. The mapping is
derived from darktable's `ashift.c` and was checked with darktable-cli renders (rotations -7 to 10 degrees,
crop to fit on and off, with and without `crop`, orientations 0, 3, 5, 6 and mirrored ones, JPEG and a raw
file): a circle requested at (0.3, 0.25) rendered within 1.8 px of that point, its radius within 1.2 %
(raw: 1.2 px, 1.3 %), an ellipse kept its on-screen angle within 0.6 degrees, and a gradient kept a
horizontal edge.

### Organizing

| Tool | Parameters | Description |
|---|---|---|
| `set_rating` | `rating`, `all_selected=false` | Set the star rating: `-1` reject, `0` none, `1`–`5` stars. |
| `get_labels` | — | Get the current photo's star rating and color labels. |
| `set_color_label` | `color`, `on=true`, `all_selected=false` | Toggle a color label: red/yellow/green/blue/purple. |
| `add_tag` | `tag`, `all_selected=false` | Attach a keyword tag, creating it if needed. |
| `remove_tag` | `tag`, `all_selected=false` | Detach a tag from the current photo (or the selection). |
| `get_tags` | — | List the tags attached to the current photo. |
| `set_metadata` | `field`, `value` | Set a metadata field: title/creator/publisher/rights/description. |
| `get_metadata` | — | Get the current photo's metadata, EXIF (camera, lens, ISO, aperture, shutter, focal length, capture time), state (id, folder, raw?, width/height, edited?), and GPS. |
| `set_location` | `latitude`, `longitude`, `elevation=None` | Geotag the current photo with GPS coordinates (elevation in metres, optional). |

### Library & export

| Tool | Parameters | Description |
|---|---|---|
| `list_images` | `filter=""`, `limit=50` | List photos in the library, optionally filtered by a filename substring. |
| `list_collection` | `limit=100` | List photos (with ids and folders) in darktable's current collection (the active lighttable filter). |
| `get_selection` | — | List the photos currently selected in the lighttable. |
| `select_images` | `image_ids=None`, `mode="replace"`, `whole_collection=false` | Choose the lighttable selection (ids from `search_images`, or everything the lighttable shows), so `all_selected=true` tools act on exactly those photos. `mode`: replace/add/remove/clear. |
| `duplicate_image` | `with_edit=false` | Create a virtual copy of the current photo and return its `new_id`. `with_edit=true` keeps the current edit (an A/B variant); open the copy with `open_in_darkroom(image_id=new_id)`. |
| `import_images` | `path` | Import a photo file or a whole folder into the library. |
| `search_images` | `filename`, `folder`, `min_rating`, `max_rating`, `rejected`, `color`, `tag`, `tag_match="exact"`, `camera`, `lens`, `iso_min`, `iso_max`, `focal_min`, `focal_max`, `date_from`, `date_to`, `edited`, `limit=50`, `include_tags=true` | Find photos by what they are (all criteria optional, AND-combined). Returns up to `limit` (max 500) entries with id, filename, folder, version, rating, color labels, tags, `is_altered` and EXIF, plus `matched`, `truncated` and `scanned`. Searches ~2,000 photos in well under a second. |
| `set_collection` | `rules=None`, `reset=false` | Make the lighttable show a filtered set using darktable's collection rules: fields `folder`, `film_roll`, `tag`, `rating`, `color_label`, `camera`, `lens`, `iso`, `date`, `filename`, combined with `and` / `or` / `except`. `reset=true` shows all images again. Confirm with `list_collection`, then use `all_selected=true` tools. |
| `list_folders` | — | List the film rolls (folders photos were imported from) with photo counts. |
| `group_images` | `action`, `image_ids=None`, `all_selected=false` | `group` / `ungroup` / `set_leader` / `get` for burst and bracket groups, on the given ids, the selection or the current photo. |
| `export_image` | `path`, `format="jpeg"`, `max_size=0`, `overwrite=false` | Export the current edited photo to a real file from inside the GUI. `format`: jpeg/png/tiff. `max_size`: cap the long edge in pixels (`0` = full resolution). The parent folder must already exist. Existing files are refused unless `overwrite=true`. Full-res GUI exports crashed darktable 5.6.2 on Linux — prefer `export_headless`. |
| `export_images` | `folder`, `image_ids=None`, `all_selected=false`, `format="jpeg"`, `max_size=0`, `overwrite=false` | Export several photos, each with its edit, into one existing folder (named after each photo). Give `image_ids` or `all_selected=true`; existing files are skipped unless `overwrite=true`. |

### Headless rendering & culling (darktable-cli)

| Tool | Parameters | Description |
|---|---|---|
| `export_headless` | `query_or_path`, `out_path`, `max_size=0`, `edit_from=None`, `overwrite=false` | Render with `darktable-cli` from the photo's XMP sidecar (a temp copy — the real sidecar is never touched). Existing output files are refused unless `overwrite=true`. Flushes the live edit first if the photo is open in the darkroom; works even when the GUI is closed or hung. `edit_from` renders this raw with **another** frame's edit — ideal for a burst shot in the same light. |
| `render_proofs` | `folder`, `out_dir`, `size=900` | Fast as-shot proofs of every raw in a folder (parallel, skips existing) for culling. |
| `contact_sheet` | `paths_or_folder`, `columns=6` | A labelled grid image of proofs/exports so Claude can **see** a whole set and pick the keepers. |

**Batch workflow that works:** `render_proofs` → `contact_sheet` → pick keepers → tune one hero
frame per scene (`open_in_darkroom`, `apply_recipe`, `set_control`, `get_preview`) →
`export_headless` it → `export_headless(other, …, edit_from=hero)` for the rest of that scene.

### Diagnostics

| Tool | Parameters | Description |
|---|---|---|
| `dt_status` | — | Check whether darktable is running; report version, Lua API, image count, and current view. |
| `restart_darktable` | `confirm=false` | Recover a hung/crashed GUI: stop darktable, clear stale lock files, relaunch, wait until it answers plus a settle delay, re-inject the Lua helper. Refuses unless `confirm=true` (it closes the darktable window). |
| `diagnose` | — | Troubleshoot the connection: gdbus path, whether darktable is running, version, config directory, and any stale lock files. Call this first when other tools fail. |
| `darktable_guide` | — | Return the intent→control guide Claude uses to translate plain-language requests. (Also exposed as the `darktable://guide` MCP resource.) |

### Playbooks

| Tool | Parameters | Description |
|---|---|---|
| `list_playbooks` | — | Name and "use when" line of every editing playbook (see "Playbooks" below). |
| `get_playbook` | `name` | The full playbook: numbered steps naming exact tools and arguments, what to look at after each step, starting values and ranges, the tools' limits and common mistakes. An unknown name returns an `unknown_playbook` error that lists the valid names. |

---

## Playbooks

With 60+ tools a model needs more than tool descriptions: it needs the good *workflows* (how to place a
mask accurately, how to darken a sky without touching the foreground). Playbooks are those workflows,
written as numbered steps with exact calls and starting values. Their tool, control, module and shape
names are checked by the test suite against the real tools, so they cannot silently go stale.

| Playbook | Use when |
|---|---|
| `local-edit-basics` | Any masked (local) edit. Start here. |
| `sky-and-foreground` | A bright sky must be darkened (or the ground lifted) without the other half changing. |
| `portrait-retouch` | Blemishes, gentle skin work, eyes, with restraint. |
| `dodge-and-burn` | Local lightening and darkening with soft masks. |
| `subject-pop` | Make a subject stand out (darker surroundings, vignette, local contrast). |
| `spot-and-distraction-removal` | Sensor dust or a distracting object (retouch). |
| `crop-and-straighten` | Level a horizon, crop, and how framing affects masks. |
| `batch-consistent-look` | Give a set of photos the look of one edited photo. |
| `safe-experimenting` | Try a bold edit and be able to go back (there is no undo). |

They reach a model in four ways, so any client finds them:

- **Tools** `list_playbooks` / `get_playbook(name)`, available to every MCP client.
- **Server instructions:** one sentence telling the model to read the matching playbook before a local
  edit, and the same pointer at the top of `darktable_guide`.
- **MCP prompts:** each playbook is also an MCP prompt of the same name (clients that list prompts show
  them as slash commands or templates).
- **A packaged skill** for clients that support skills: `skills/darktable-editing/SKILL.md`. Copy the
  `skills/darktable-editing` folder to `~/.claude/skills/` (or a project's `.claude/skills/`).

The playbooks live in `darktable_mcp/playbooks.py`, the single source of truth. The skill's playbook index is
generated from it (`python -m darktable_mcp.playbooks` prints the block) and a test fails when they differ.

---

## Control vocabulary & semantic looks

### Controls (all validated live against darktable 5.6.0)

Friendly names you can ask Claude to `adjust`, and the darktable module/slider each maps to:

| Friendly name | darktable action path |
|---|---|
| `brightness` / `exposure` | `iop/exposure/exposure` |
| `warmth` / `temperature` | `iop/temperature/temperature` |
| `tint` | `iop/temperature/tint` |
| `contrast` | `iop/colorbalancergb/contrast` |
| `saturation` | `iop/colorbalancergb/global saturation` |
| `vibrance` | `iop/velvia/strength` |
| `shadows` | `iop/shadhi/shadows` |
| `highlights` | `iop/shadhi/highlights` |
| `filmic_contrast` | `iop/filmicrgb/contrast` |
| `whites` | `iop/filmicrgb/white relative exposure` |
| `blacks` | `iop/filmicrgb/black relative exposure` |
| `global_vibrance` | `iop/colorbalancergb/global vibrance` |
| `sigmoid_contrast` | `iop/sigmoid/contrast` |
| `local_contrast` | `iop/bilat/detail` |
| `sharpen` | `iop/sharpen/amount` |
| `sharpen_radius` | `iop/sharpen/radius` |
| `dehaze` | `iop/hazeremoval/strength` |
| `vignette` | `iop/vignette/brightness` |
| `vignette_start` | `iop/vignette/fall-off start` |
| `vignette_falloff` | `iop/vignette/fall-off radius` |
| `grain` | `iop/grain/strength` |
| `grain_size` | `iop/grain/coarseness` |
| `denoise_strength` | `iop/denoiseprofile/strength` |
| `ca_strength` | `iop/cacorrectrgb/strength` |
| `highlight_clip` | `iop/highlights/clipping threshold` |
| `agx_contrast` | `iop/agx/curve/contrast` |
| `agx_slope` | `iop/agx/look/slope` |
| `agx_lift` | `iop/agx/look/lift` |
| `agx_brightness` | `iop/agx/look/brightness` |
| `agx_saturation` | `iop/agx/look/saturation` |
| `agx_white` | `iop/agx/white relative exposure` |
| `agx_black` | `iop/agx/black relative exposure` |
| `sigmoid_skew` | `iop/sigmoid/skew` |
| `sigmoid_white` | `iop/sigmoid/target white` |
| `sigmoid_black` | `iop/sigmoid/target black` |
| `chroma` | `iop/colorbalancergb/global chroma` |
| `brilliance` | `iop/colorbalancergb/global brilliance` |
| `hue_shift` | `iop/colorbalancergb/hue shift` |
| `saturation_shadows` | `iop/colorbalancergb/saturation/shadows` |
| `saturation_midtones` | `iop/colorbalancergb/saturation/mid-tones` |
| `saturation_highlights` | `iop/colorbalancergb/saturation/highlights` |
| `brilliance_shadows` | `iop/colorbalancergb/brilliance/shadows` |
| `brilliance_midtones` | `iop/colorbalancergb/brilliance/mid-tones` |
| `brilliance_highlights` | `iop/colorbalancergb/brilliance/highlights` |
| `tone_blacks` | `iop/toneequal/simple/-8 EV` |
| `tone_deep_shadows` | `iop/toneequal/simple/-7 EV` |
| `tone_shadows` | `iop/toneequal/simple/-6 EV` |
| `tone_light_shadows` | `iop/toneequal/simple/-5 EV` |
| `tone_midtones` | `iop/toneequal/simple/-4 EV` |
| `tone_dark_highlights` | `iop/toneequal/simple/-3 EV` |
| `tone_highlights` | `iop/toneequal/simple/-2 EV` |
| `tone_whites` | `iop/toneequal/simple/-1 EV` |
| `tone_speculars` | `iop/toneequal/simple/+0 EV` |
| `tone_mask_exposure` | `iop/toneequal/mask exposure compensation` |
| `tone_mask_contrast` | `iop/toneequal/mask contrast compensation` |
| `tone_smoothing` | `iop/toneequal/smoothing diameter` |
| `tone_feathering` | `iop/toneequal/edges refinement@<feathering` |
| `color_white_level` | `iop/colorequal/white level` |
| `color_hue_curve` | `iop/colorequal/hue curve` |
| `color_threshold` | `iop/colorequal/saturation threshold` |
| `color_contrast` | `iop/colorequal/contrast` |

`set_control` takes real units for all of them and reports what darktable applied (a value past the
slider's limit is clamped and flagged). Ranges and defaults are in the `darktable_guide`. Notes:
`highlight_clip` is raw-only (refused on JPEG/PNG), `denoise_strength` is much weaker on JPEGs, and
a photo should use one tone mapper (`filmic_contrast`, `sigmoid_*` or `agx_*`) at a time.

### Tone and colour by range

`tone_equalizer(shadows, midtones, highlights)` moves the dark, middle and bright tones by up to
+-2 EV each (the nine bands of darktable's tone equalizer, `tone_blacks` ... `tone_speculars`, are
the `-8 EV` ... `0 EV` controls above). The bands act on a blurred brightness map of the photo, and
that map has to be fitted to the photo or a bright photo's highlights (or a dark one's shadows) sit
outside the bands. By default the tool runs darktable's own auto-adjust for the map first
(`tone_mask_exposure`, `tone_mask_contrast`; 10 to 35 seconds, the first time after opening a photo can
take two rounds) by driving the module's two "wand" buttons, which only work while the module is
expanded on its "advanced" page and on screen, so the tool does that step by step with short pauses
(a Lua call that sleeps stalls darktable's redraws and the wands stop working). Pass `auto_mask=false`
to keep the map as it is. A request that would squeeze the tones together or swap their order is
refused (the check uses the fitted `tone_mask_contrast`; it was calibrated on test images, so treat
it as a guide).

`color_equalizer(hue, saturation, brightness, hue_shift)` changes one of the eight hues
(`red` ... `magenta`; `skin`, `sky`, `foliage`, `teal` and `purple` are accepted names). It sets
darktable's per-hue sliders rather than adding eight times three more names to `set_control`, because
one call can change several channels of one hue and the hue names are the natural thing to say. darktable
sometimes ignores a slider change made right after the darkroom was re-entered, so both tools read the
edit back from the XMP sidecar and repeat the change until darktable keeps it. The options of the module
(`color_white_level`, `color_hue_curve`, `color_threshold`, `color_contrast`) are plain controls.

### Crop and straighten

`crop` and `straighten` do not drive darktable's sliders. Tried live, `iop/crop/left` etc. do take
the raw edge values, but they are set one edge at a time, so a sequence that passes through
left >= right gives a degenerate frame (a 4x4 image was seen), and darktable's readback and size
report lag. Instead each call writes one complete `crop` (or `ashift`, "rotate and perspective")
history entry into a copy of the photo's XMP sidecar and loads it back, like the mask tools: one
undo step, validated first, and (like masks) it needs the "write sidecar file" preference on.
`straighten` rotates by -10..10 degrees and, by default, crops away the empty corners at the photo's
own aspect ratio. Existing masks stay on the same picture content after `crop` and after `straighten`:
`list_masks` and the mask overlay report them where they are drawn after the rotation.

### Semantic looks (`apply_look`)

`warmer` · `cooler` · `brighter` · `darker` · `punchy` · `vivid` · `muted` · `faded` · `moody` ·
`golden` · `cinematic` · `soft` · `crisp` · `grainy` · `vignetted` · `film`

Each is a curated sequence of nudges — for example, `moody` cools the white balance, dims the
image, drops saturation, adds contrast, and deepens the shadows.

### The `MCP - …` starter style pack (`build_starter_styles`)

Running `build_starter_styles` bakes **21** reusable styles from the live pipeline:

`Warm Punch` · `Golden Hour` · `Moody` · `Vivid Pop` · `Faded Film` · `Cinematic` ·
`Teal & Orange` · `Nordic Cool` · `Vintage Matte` · `Bright & Airy` · `Low Key` · `Autumn Warmth` ·
`Pastel Portrait` · `Landscape Pop` · `Sunset Glow` · `Clean Neutral` · `Stormy Sky` ·
`Retro Film` · `Punchy Street` · `Dreamy Soft` · `Rich & Deep`

They're saved in darktable prefixed with `MCP - ` (e.g. `MCP - Golden Hour`) so `list_styles` and
`apply_style` can find them.

---

## Troubleshooting

**Start with `diagnose`.** When any tool misbehaves, ask Claude to run `diagnose` — it reports the
gdbus path (and whether it exists), whether darktable is running, its version, the config
directory, the current timeout, and any stale lock files, all without assuming darktable is up.

| Symptom | Cause & fix |
|---|---|
| *"darktable is not running"* | The GUI isn't open. This bridge drives a live session; `darktable-cli` does not expose it. Open the darktable GUI and try again. |
| *"lost connection to darktable"* after it was working | darktable crashed or was closed. Reopen it. If a crash left stale `library.db.lock` / `data.db.lock` files in the config dir (`%LOCALAPPDATA%\darktable`), they'll block the next launch — delete them. `diagnose` lists their exact paths. |
| *"gdbus not found"* | The bridge couldn't find `gdbus.exe`. Set `DARKTABLE_BIN_DIR` to your darktable `bin` folder (the one with `gdbus.exe` and `darktable.exe`). |
| *"hung"* — darktable is running but not responding | The GUI's main loop froze (seen every few images when driving it fast on Linux). Call `restart_darktable(confirm=true)`. To avoid it: don't drive darktable right after launch, keep actions spaced, and render the rest of a scene headlessly with `export_headless(..., edit_from=...)`. |
| Edit "succeeded" but nothing changed | Older builds reported `ok` with `value: null` when darktable wasn't in the darkroom. Now `adjust` fails loudly; if a custom action path is wrong, darktable only logs `… not valid …` to its stderr — check that log. |
| Timeout, especially on a full-resolution export | Large raws render slowly. `export_image` gets a generous 300s budget, but you can raise the general timeout via `DARKTABLE_MCP_TIMEOUT` (seconds) or export at a capped `max_size` (e.g. 2560). A mid-render abort can crash darktable, so the bridge reports the timeout rather than retrying. |

---

## Limitations / not yet supported

- **Readback units.** `set_control` sets real units, but darktable reads sliders back normalised;
  only exposure is converted back to EV so far (other controls return the raw readback).
- **Editing needs the live GUI.** Exports and proofs can run headless (`darktable-cli`), but making
  an edit still drives the running darktable GUI, which can hang under load — see `restart_darktable`.
- **Some settings are out of reach.** demosaic's method, base curve's exposure fusion, vignette's
  width/height ratio, colour pickers, and the curves of color zones are not drivable yet.
- **Checked on darktable 5.6.0 only.** Tools that rewrite a module's stored settings (curves, lens,
  channel mixer, LUT, frame, watermark) refuse a module version they do not know rather than guess.
- **No delete or move.** Removing images from the library or moving files on disk is intentionally
  omitted to keep the server safe to hand to an assistant.

---

## Development

### Project layout

```
dark-table-mcp/
├── darktable_mcp/
│   ├── server.py         # the MCP tools (FastMCP) — the source of truth for the tool list
│   ├── bridge.py         # DBus Remote.Lua transport via gdbus; error types (incl. hung); process control; diagnose()
│   ├── controls.py       # control/module registries, recipes, semantic looks, starter styles, the intent guide
│   ├── playbooks.py      # step-by-step editing playbooks (served as tools, prompts and a skill)
│   ├── config.py         # OS-aware binary/gdbus/config-dir location, DBus constants, timeouts
│   ├── headless.py       # darktable-cli rendering, proofs, Pillow contact sheets
│   ├── extra_styles.py   # 15 additional starter-style recipes (merged into the pack)
│   └── lua/
│       └── dtmcp.lua     # companion Lua helper, auto-injected into the live session
├── docs/plans/           # 2026-07-05 design; 2026-12-06 Linux batch-editing improvements
├── skills/darktable-editing/  # packaged skill (SKILL.md) pointing at the playbooks
├── tools/linux/          # field scripts + JSON recipes from the first Linux batch
├── tests/
└── pyproject.toml        # deps, entry point (darktable-mcp), Python 3.10+
```

### Running the tests

CI runs `pytest -m "not integration"` on Python 3.10 and 3.12 (`.github/workflows/tests.yml`).

```powershell
pytest -m "not integration"     # unit tests — mocked gdbus, no darktable needed
pytest -m integration           # smoke tests — require a running darktable GUI
```

Unit tests cover bridge reply-parsing and error mapping and assert that the Python and Lua control
registries stay in sync. The integration marker is opt-in (skipped in CI) because it needs a live
session. Non-ASCII names, including accented and Japanese text, are supported.

---

## License

MIT. See the license field in `pyproject.toml`.
