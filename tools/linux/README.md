# Linux batch-editing helpers

Scripts used for a real batch edit on darktable 5.6.2 / Linux (Canon R8 CR3). They drive the
live darktable session through this repo's bridge, but set **exact** slider values via
darktable's action system instead of the `adjust` up/down nudges.

| Script | What it does |
|---|---|
| `render_proofs.sh SRC OUT [size] [jobs]` | Fast proof JPEGs of every raw (darktable-cli, as-shot look) for culling. |
| `recipe.py IMG recipe.json preview.jpg` | Open IMG in the darkroom, reset, apply a recipe, render a preview. |
| `safe_recipe.sh IMG recipe.json preview.jpg` | Same, but restarts a hung/crashed darktable and retries once. **Kills the GUI.** |
| `export_full.sh RAW OUT [XMP]` | Full-res headless export from an XMP sidecar (or another frame's XMP). |
| `dt.py TOOL '{json}'` | Call any MCP tool function from the shell (`dt.py batch '[[...]]'` for several). |
| `rawlua.py '<lua>'` | Run raw Lua in the live session. |

Recipe format: JSON list of `[action_path, element, effect, size]`, e.g.
`["iop/exposure/exposure", "value", "set", 1.2]`, `["iop/channelmixerrgb", "enable", "off", 1]`,
`["iop/temperature/settings/as shot", "", "on", 1]`.

Included recipes: `night_v2.json` (holiday lights), `gym_v3.json` (indoor gym, as-shot WB).
`night_v1.json` is kept as the "too much shadow lift" counter-example.

Workflow that worked: proofs → cull → base recipe on candidates → contact sheet → per-image
exposure tweak → `get_preview` (flushes history to the XMP) → `export_full.sh`. Frames shot in the
same light can skip the GUI: `export_full.sh other.CR3 out.jpg hero.CR3.xmp`.
