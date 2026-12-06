# Linux batch-editing improvements — plan (2026-12-06)

Source: a real 75-photo batch (Cheer Camp + Zoo Lights, Canon R8 CR3) on darktable 5.6.2 / Linux.
Full field notes: vault `Software/DarkTable/DarkTable - MCP Photo Edit Log.md`.
Baseline: branch `linux-fixes` (commit c19353d) — view-switch fix, history flush, `mcp<2` pin, `tools/linux/`.

## Problems seen in the field

1. `adjust` reported `ok: true` with `value: null` when the edit never landed (wrong view / bad action path).
2. Relative up/down nudges with unknown units were too coarse; good results needed **exact** values via
   `dt.gui.action(path, 0, "value", "set", x)`, plus module on/off and the WB "as shot" button — none exposed as tools.
3. Good looks were reusable recipes (night lights, indoor gym) but there is no tool to apply one.
4. Full-res `export_image` inside the GUI crashed darktable; headless `darktable-cli` from the XMP was reliable.
5. Culling needed proofs + contact sheets built outside the MCP; Claude can't cull through the server.
6. The GUI hangs every 2–5 images; recovery (kill, clear locks, relaunch, wait idle) was a shell script.
7. Lock-file detection and `diagnose` assume Windows (`LOCALAPPDATA`); on Linux they look in `~/darktable`.

## Work packages (built in parallel, separate worktrees off `linux-fixes`)

### WP-A — Exact controls, recipes, honest results
Files: `darktable_mcp/lua/dtmcp.lua`, `darktable_mcp/controls.py`, `darktable_mcp/server.py` (new tools only), `tests/test_controls.py`, new `tests/test_exact_controls.py`.
- `adjust`: return a not-ok result when not in the darkroom or the readback is nil (no more silent no-ops).
- New tool `set_control(control, value)` — absolute value in real units via `"set"`. Registry gains
  `sigmoid_contrast`, `global_vibrance` (colorbalancergb), keeps existing names. Readback converted to real
  units where the slider range is known (exposure −3…+4 EV); otherwise return normalised + flag.
- New tool `set_module(module, enabled)` for a whitelist (`denoise`→denoiseprofile, `color_calibration`→channelmixerrgb, `shadows_highlights`→shadhi, `color_balance`→colorbalancergb, `sigmoid`, `filmic`).
- New tool `set_white_balance(mode)` — `as_shot` | `camera_reference` (action `iop/temperature/settings/<mode>`, element `""`, effect `on`).
- New tool `apply_recipe(name_or_steps, reset=True)` — named built-ins `night_lights` and `indoor_gym` (values from `tools/linux/*.json`), or a list of `{control|module|white_balance, value}` steps. Space steps ~400 ms (rapid bursts corrupted GTK state).
- Update `INTENT_GUIDE` with the lessons: CAT off for light displays; CAT off **and** WB as shot for indoor gyms; don't over-lift shadows at night; prefer exact values.
- Unit tests mock the bridge; keep Python/Lua registries in sync (existing sync test pattern).

### WP-B — Headless rendering & culling
Files: new `darktable_mcp/headless.py`, `darktable_mcp/server.py` (new tools only), new `tests/test_headless.py`. May add `Pillow` dependency.
- `headless.render(raw, out, xmp=None, max_size=0, quality=95)` — darktable-cli with a temp `--configdir`, `--library :memory:`, a **copy** of the XMP (never touch the real sidecar), `--apply-custom-presets false`.
- New tool `export_headless(query_or_path, out_path, max_size=0, edit_from=None)` — flush the live edit first if the image is open (reuse `get_preview`'s flush via a new lightweight Lua `flush_history` call), then render via darktable-cli. `edit_from` renders this raw with another frame's XMP (same-light frames).
- New tool `render_proofs(folder, out_dir, size=900, jobs=6)` — parallel proofs for culling.
- New tool `contact_sheet(paths_or_folder, columns=6, max_size=2400)` → `Image` with filename labels, so Claude can cull inside the conversation.
- Locate `darktable-cli` cross-platform (PATH, then `DARKTABLE_BIN_DIR`).
- Tests: mock `subprocess.run`; assert argv (temp configdir, :memory:, copied xmp), error mapping, label/ordering of the sheet with tiny generated images.

### WP-C — Platform support & resilience
Files: `darktable_mcp/config.py`, `darktable_mcp/bridge.py`, `darktable_mcp/server.py` (diagnose/new tool only), new `tests/test_platform.py`.
- `config`: OS-aware defaults — Linux/macOS config dir `$XDG_CONFIG_HOME/darktable` (`~/.config/darktable`), Windows `%LOCALAPPDATA%\darktable`; `darktable` / `darktable.exe` lookup via PATH + `DARKTABLE_BIN_DIR`; don't require `gdbus.exe` on non-Windows.
- `bridge`: lock-file detection uses the new config dir; a DBus timeout while the process is alive → new `DarktableHung` error with a hint to call `restart_darktable`.
- New tool `restart_darktable(confirm: bool)` — refuses unless `confirm=True`; TERM then KILL, remove stale `*.lock`, relaunch detached, wait until `dt_status` answers **and** an extra settle delay (default 30 s, env `DARKTABLE_MCP_SETTLE`). Reload helper afterwards.
- `dt_status` also reports the current view.
- Tests: platform paths via monkeypatched `sys.platform`/env; restart flow with mocked process calls (never actually kill anything in tests).

### WP-D — Docs (after A–C merge)
README: Linux install (`mcp<2`), the exact-control + recipe workflow, headless export, culling, restart; troubleshooting rows for the hang and silent-no-op cases. Update tool count/table.

## Outcome (2026-12-06)
Built by three Codex (gpt-6-luna, high) agents in worktrees, reviewed and merged by Claude: C → A → B,
58 unit tests passing. Review fixes: gdbus "Timeout was reached" classified as hung (WP-C);
`set_control` passed gsub's count as an extra action arg (WP-A); `export_headless` blocked when the GUI
was down (WP-B). **Live smoke test caught three bugs mocks couldn't:** recipe steps joined with `\n`
broke the Lua literal after gdbus unescaping (now `;`); `--width/--height` after `--core` made
darktable-cli print usage (moved before); `adjust` used element `"on"` instead of `"enable","on"`.
After fixes every new tool worked live (restart 57 s incl. 30 s settle; recipe 4.3 s; headless 24 MP
capped render ~4–6 s).

Follow-ups: convert more readbacks to real units (shadhi readback 2.575 isn't 0–1); contact-sheet tiles
are square so landscape proofs get wide white bands; local masks for faces in shadow.

## Integration
Each WP in its own worktree/branch off `linux-fixes`; all three touch `server.py` only by **adding** tools at the end of their own section, so merges should be mechanical. Merge order C → A → B, run `pytest -m "not integration"` after each, then WP-D, then a live smoke test on the laptop (open, set_control, apply_recipe, get_preview, export_headless).
