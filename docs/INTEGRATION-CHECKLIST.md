# Live integration checklist

Run this against a real darktable GUI session with Lua support enabled. The integration tests are
opt-in and may change the currently open photo while checking preview and edits.

1. Start darktable, wait for the library to finish loading, then run
   `pytest -m integration`. The tests should connect to the running GUI; tests skip when the GUI is
   unavailable or the library has no images.
2. Call `dt_status`. Expect a successful status result with a darktable version, integer image count,
   and current view when available.
3. Call `open_in_darkroom` with a filename substring from the library. Expect success and the
   matching photo to open in the darkroom.
4. Call `adjust("brightness", "up", 3)`. Expect a successful result after the control is changed
   and read back; an invalid darkroom state or failed readback returns an error.
5. Call `get_preview`. Expect JPEG image data reflecting the current edit.
6. Call `apply_look("moody")`. Expect success with its adjustment steps, or a structured failure
   identifying the failed step.
7. Call `export_image` to an existing file with its default `overwrite=false`. Expect
   `{"ok": false, "error": "exists"}` and a hint to pass `overwrite=True`. Choose a new output
   path to verify a successful export without replacing anything.
8. Call `export_headless` for a library photo and a new output path. Expect a successful render
   result from `darktable-cli`; the photo's real XMP sidecar is not modified.
9. Call `restart_darktable` without confirmation. Expect `confirmation_required`. Only if you
   intend to close and relaunch the GUI, call it with `confirm=true`; expect it to stop the running
   process, clear stale locks, relaunch, wait for the service, and report its result. If the process
   does not stop, it returns `stop_failed` and leaves locks untouched.

Last live run: not recorded (owner fills in date and darktable version)
