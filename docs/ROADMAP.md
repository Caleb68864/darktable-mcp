# darktable-mcp roadmap

_Reviewed 2026-12-14 against `main` at `84f2614` (58 tests pass, 5 integration tests need a live darktable; no CI exists). Items are ordered by impact. File names are relative to the repo root._

## Open: hardening

| # | File | Problem | Proposed fix |
|---|---|---|---|
| H1 | `darktable_mcp/bridge.py` `_lua_literal` | **Non-ASCII and control characters break every call.** `json.dumps` emits `é` and `\u0001`, but Lua 5.4 (darktable 5.6) only accepts `\u{XXXX}` and `\ddd`. Verified with `lua5.4`: `load('return "Caf\\u00e9"')` fails with `missing '{'`. Any tag, title, description, filename query or style name with an accent, CJK or emoji character fails. | Write a dedicated Lua string escaper: emit UTF-8 as-is (`ensure_ascii=False` style), escape `\\`, `"`, `\n`, `\r`, and other control bytes as `\ddd` (three-digit decimal). Test: round-trip `Café 日本`, a tab, a newline, a quote and a backslash through `lua5.4` (`load`) and assert the value is identical; skip the test if no `lua` binary. |
| H2 | `darktable_mcp/bridge.py` `ensure_helper` | The helper path is embedded in single quotes (`dofile('...')`). An install path containing `'` (or a Windows path with odd characters) breaks the bootstrap. | Reuse the new Lua escaper for the path instead of hand-quoting. |
| H3 | `darktable_mcp/server.py` `restart_darktable` + `bridge._remove_stale_locks` | Locks are deleted even when `_stop_darktable` failed to end the process (SIGKILL failure, a second darktable instance). Deleting `library.db.lock` under a live darktable risks library corruption. | After stopping, re-check `_process_running()`; if still alive return an error and do not touch the locks or launch. Test with the existing process-listing mocks. |
| H4 | `darktable_mcp/server.py` `dt_status` | If `bridge.call("status")` returns `None` the `result["result"]["view"] = ...` assignment raises `TypeError`, and the `except` branch repeats the same assignment, so the tool raises instead of returning a structured error. | Guard on `isinstance(result["result"], dict)`; never assign inside the `except`. |
| H5 | `darktable_mcp/headless.py` `render_proofs` | Output name is `<stem>.jpg`, so `IMG_1.CR3` and `IMG_1.DNG` (or two files with the same stem) collide: the second is counted as "skipped" or races the first in the thread pool. `jobs` is unbounded (`jobs=6` is not exposed but `render_proofs(jobs=...)` takes any value). | Detect stem collisions up front and report them in `failures` (or add the extension to the proof name for the colliding files); clamp `jobs` to 1..16. |
| H6 | `darktable_mcp/headless.py` `render` | Does not check that `raw` exists or that `out_path.parent` exists before spawning darktable-cli; a missing raw only fails after process start-up, with a terse tail of CLI output. `quality` is silently clamped. | Validate both up front and raise `FileNotFoundError` with the path. |
| H7 | `darktable_mcp/headless.py` `contact_sheet` | One unreadable or non-image path raises and loses the whole sheet. In `server.contact_sheet` the failure is returned as a JPEG with error text, which the client cannot tell from a real sheet. | Skip unreadable tiles (draw a labeled placeholder tile and list them), and have the server return an MCP error (raise) rather than an image-of-an-error when no tile could be read. |
| H8 | `darktable_mcp/server.py` `import_style` / `export_style` / `import_images` / `export_image` / `export_headless` / `render_proofs` | Paths are accepted unchecked from the model. `export_image` overwrites an existing file silently (the Lua `write_image(..., true)` overwrite flag); `export_headless` refuses (`FileExistsError`) but offers no `overwrite` parameter. | Add an explicit `overwrite: bool = False` to `export_image` and `export_headless`, refuse when the target exists, and expand `~`. Optional `DARKTABLE_MCP_ALLOWED_DIRS` allow-list for write targets. |
| H9 | `darktable_mcp/bridge.py` `_parse_reply` | The fallback for unparsable replies strips quotes and returns a lossy string, so a malformed reply can be mistaken for a value. | Return the raw string unmodified in a clearly marked error (`DarktableError("unparsable reply", ...)`) when `ast.literal_eval` fails. |
| H10 | `darktable_mcp/config.py` | `float(os.environ[...])` for `DARKTABLE_MCP_TIMEOUT` / `DARKTABLE_MCP_SETTLE` raises a bare `ValueError` on a bad value, at first bridge use. | Parse defensively, fall back to the default and surface the problem in `diagnose`. |
| H11 | `darktable_mcp/server.py` `build_starter_styles`, `apply_look` | Multi-step edits leave the photo half-edited if a step fails midway (only `build_starter_styles` ends with a reset on the happy path). | Wrap in `try/finally` that resets in `build_starter_styles`; for `apply_look` report which step failed. |

## Open: infrastructure

| # | File | Problem | Proposed fix |
|---|---|---|---|
| I1 | `.github/` (missing) | No CI. 58 offline tests exist but nothing runs them. | Add `.github/workflows/tests.yml`: Python 3.10 and 3.12, `pip install -e .[dev]`, `pytest -m "not integration"`; install `lua5.4` for the H1 test. |
| I2 | `pyproject.toml` | No linter, no type check, no `Pillow` upper bound or lockfile, version is `0.1.0` while the README describes a Linux release. | Add `ruff` to the dev extra and CI; decide the release version (owner). |
| I3 | `tests/test_integration.py` | Integration tests need a live GUI and are only documented, never run. | Keep as a manual checklist in `docs/`; record the last live run date in the README. |
| I4 | `tools/linux/*` | Loose scripts (`dt.py`, `rawlua.py`, `safe_recipe.sh`, `*.json` recipes) duplicate package functions and are untested. | Fold into the package CLI or delete once `apply_recipe` / `export_headless` cover them. |
| I5 | `CLAUDE.md` | Points research notes at a Windows vault path only; a Linux checkout cannot find them. | Add a note on where the Linux copy lives (owner decision). |

## Done (PR #2, 2026-12-14; 85 tests pass offline, Luna audit clean)
- H1, H2, H9 (Lua escaping with `\ddd`, helper path escaped, unparsable replies raise) - `bridge.py`, `tests/test_lua_escape.py` (real `lua5.4` round-trip).
- H3, H4, H8, H11 (restart refuses to touch locks while darktable lives, `dt_status` None-safe, `overwrite` flag on `export_image`/`export_headless` defaulting to refuse, starter styles always reset, `apply_look` stops on a failed step) - `server.py`. Decided by agent (owner may revisit): overwrite defaults to False.
- H5, H6, H7 headless part (proof-name collisions reported, jobs clamped, raw/output checks, unreadable tiles become placeholders) - `headless.py`.
- Still open from H7: `server.contact_sheet` still returns an image-of-an-error; H10, I1-I5.
