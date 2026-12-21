# darktable-mcp roadmap

_Reviewed 2026-12-14 against `main` at `84f2614` (58 tests pass, 5 integration tests need a live darktable; no CI exists). Items are ordered by impact. File names are relative to the repo root._

## RESUME HERE (checkpoint 2026-12-14 ~12:10 CST; Codex/Luna paused by the owner)

- Merged: PR #1 (roadmap), PR #2 (H1-H9, H11; 85 tests, Luna audit clean), PR #3 (I1 test CI on Python 3.10 and 3.12, green; also a one-line fix to `tests/test_platform.py` so the restart ordering test no longer runs a real `pgrep`, which was flaky on slow runners). Draft PR #4 is the unaudited WIP branch, with `main` merged in.
- **Resume needs Codex: the owner paused it on 2026-12-14.** Do not restart Luna until told.
- Luna queue 2 was stopped mid-run. Worktree `/home/caleb/Projects/darktable-mcp-wt-1214`, branch `ci-h10-1214`. Its output is committed and pushed as a commit titled "WIP: Luna specs 04-07, unaudited, queue stopped mid-run" (draft PR, **do not merge unaudited**). The specs themselves (`project/specs/`, untracked) exist only in that worktree.
- Per spec: 04 config parsing H10 (`config.py`, `bridge.diagnose`): runner verified (`04.done`), audit not run. 05 server input validation and honest `apply_recipe` (`server.py`): runner verified, audit not run. 06 tests for the 13 untested tools: runner verified, audit not run. 07 README Linux setup, `docs/INTEGRATION-CHECKLIST.md`, docs/packaging drift tests: killed after writing its report (report says done), no `07.done`, audit not run.
- Full suite on the worktree with all of that: **157 passed, 5 deselected** (was 85).
- To resume when Codex is allowed: `cd /home/caleb/Projects/darktable-mcp-wt-1214 && python3 /home/caleb/Projects/codex-luna/run_specs.py --repo $PWD --audit 5 --jobs 3` (spec 07 may need `--only 07` first to get its `.done`), re-run the suite, mark the draft PR ready, merge when CI is green, move rows to Done, remove the worktree.
- StrataMD was dropped by the owner; nothing is open there.
- Decided by agent (owner may revisit): `server.contact_sheet` keeps returning an image-of-an-error (reversible; switch to raising once a client is confirmed to surface MCP errors). I4 (`tools/linux/` scripts), I5 (vault path in CLAUDE.md) and the I2 version number stay with the owner.
- 2026-12-21 blitz: PR #4 reviewed by hand (no Codex), 157 tests pass on 3.x locally and in CI; H10, V1-V7, T1, D1 are done. Next: further hardening (see new items H12+ below).

## Fixed in 2026-12-21 blitz (H12)
- H12: `render_proofs` size and `render` max_size bounded (16..16384); `contact_sheet` capped at 500 images and 30 columns; lone surrogates in tool text give a clear error instead of a UnicodeEncodeError; missing-gdbus hint names the Linux package. - H13: `import_images`/`import_style`/`export_style` expand `~` and refuse missing paths with `bad_path` before calling darktable; `render_proofs` and `contact_sheet` expand `~`.
- H14: tool arguments no longer rely on the MCP schema alone: non-int/bool limits, ratings, sizes, over-long or empty text and queries return `bad_*` errors (out-of-range limits and preview sizes still clamp, as before). Tests of PRs #5/#6 verified to fail on the pre-fix source; the contact-sheet column test was strengthened.
- H15 (bug hunt): Lua `encode` printed numbers with `%.6g` (ids >= 1,000,000 became `1.23457e+06`, GPS lost precision, inf was invalid JSON) -> exact integers, `%.12g` floats, inf/NaN null; truncated JSON replies from the helper raise instead of returning a string; `Bridge.call` serialised with a lock; `restart_darktable` checks the executable exists before stopping darktable and `_launch_darktable` gives a clear error; file names over 255 bytes rejected in `export_image`/`export_headless`.
- T2: tests for `_stop_darktable` (SIGTERM, SIGKILL escalation, vanished pid), `_remove_stale_locks`, `get_preview` (success, failures, temp-file cleanup), `build_starter_styles` (reset on failure), `find_cli` (`tests/test_risky_paths.py`). Coverage was 85% before; `restart_darktable` Windows branches and `_process_ids` Windows path remain untested.
- Decided by agent (owner may revisit): CI skips draft PRs (`ready_for_review` trigger, job `if` on draft) and has a concurrency group that cancels superseded PR runs, to stop failure emails; pushes to main still run. Open PRs as drafts, run the suite locally, then `gh pr ready`.
- Still open: `list_images` etc. rely on MCP schema for non-int limits.

## Review items found 2026-12-14 (fixed; reviewed and merged 2026-12-21 via PR #4, spec 07 verified complete)
- V1 `open_in_darkroom("")` / `copy_edit("")` matched the first library image silently; V2 `adjust` amount 1..10 unchecked; V3 `list_images`/`list_collection` limits unbounded; V4 `set_location` ranges unchecked; V5 `export_image` size unchecked; V6 empty tag/style names accepted; V7 `apply_recipe` reported ok when a step failed.
- T1: 13 tools had no test that named them. D1: README was Windows-only, undocumented `overwrite`, no integration checklist.
- Still open from the review (needs Lua/live work): `open_in_darkroom` and `copy_edit` pick the first of several same-named files without reporting the match count; `dtmcp.apply_recipe` leaves a nil hole for an unknown step kind (Python validates first, so unreachable today).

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
