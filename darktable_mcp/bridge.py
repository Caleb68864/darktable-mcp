"""Transport to a live darktable session over DBus ``Remote.Lua``.

Every call shells out to ``gdbus call ... org.darktable.service.Remote.Lua "<lua>"``. The reply
is a GVariant tuple such as ``('...',)`` which we parse with ``ast.literal_eval``. The Lua helper
(``lua/dtmcp.lua``) is injected into the session on first use, so the user never edits ``luarc``.
"""

from __future__ import annotations

import ast
import json
import math
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from . import config

HELPER_PATH = Path(__file__).parent / "lua" / "dtmcp.lua"


class DarktableError(RuntimeError):
    """Base error for the darktable bridge. Carries a `hint` for diagnosis."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


class DarktableNotRunning(DarktableError):
    """The darktable GUI is not running (the DBus service is absent)."""


class DarktableLuaError(DarktableError):
    """Lua raised inside the darktable session."""


class DarktableTimeout(DarktableError):
    """A call exceeded its timeout (often a slow full-resolution export)."""


class DarktableHung(DarktableTimeout):
    """A DBus call timed out while the darktable process was still alive."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            hint="darktable is running but not responding. If a long full-resolution export is in "
            "progress, wait or use export_headless instead; otherwise call restart_darktable(confirm=True).",
        )


def _config_dir() -> str:
    """Compatibility alias for the configured darktable directory."""
    return config.config_dir()


def _lock_files() -> list[str]:
    d = config.config_dir()
    return [os.path.join(d, n) for n in ("library.db.lock", "data.db.lock") if os.path.exists(os.path.join(d, n))]


def _process_ids() -> list[int]:
    """Return darktable process IDs using native process listing on each platform."""
    if os.name == "nt":
        try:
            result = subprocess.run(["tasklist", "/FI", "IMAGENAME eq darktable.exe", "/FO", "CSV", "/NH"],
                                    capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return []
        pids = []
        for row in result.stdout.splitlines():
            if "darktable.exe" in row.lower():
                try:
                    pids.append(int(row.split('","')[1]))
                except (IndexError, ValueError):
                    continue
        return pids
    try:
        result = subprocess.run(["pgrep", "-x", "darktable"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [int(line) for line in result.stdout.splitlines() if line.isdigit()] if result.returncode == 0 else []


def _process_running() -> bool:
    """Whether a darktable GUI process currently exists; kept separate for test mocking."""
    return bool(_process_ids())


KILL_WAIT_SECONDS = 5.0


def _stop_darktable(timeout: float = 10) -> None:
    """Terminate darktable, escalating to a force kill after the grace period."""
    ids = _process_ids()
    if os.name == "nt":
        for pid in ids:
            subprocess.run(["taskkill", "/PID", str(pid), "/T"], capture_output=True, timeout=5)
    else:
        for pid in ids:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    deadline = time.monotonic() + timeout
    while _process_running() and time.monotonic() < deadline:
        time.sleep(min(0.2, max(0, deadline - time.monotonic())))
    if not _process_running():
        return
    if os.name == "nt":
        for pid in _process_ids():
            subprocess.run(["taskkill", "/F", "/PID", str(pid), "/T"], capture_output=True, timeout=5)
    else:
        for pid in _process_ids():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    # A forced kill is not instant: give the OS a moment to reap the process before callers
    # check whether it is gone (otherwise a successful kill can be reported as stop_failed).
    reaped = time.monotonic() + KILL_WAIT_SECONDS
    while _process_running() and time.monotonic() < reaped:
        time.sleep(0.1)


def _remove_stale_locks() -> list[str]:
    """Delete darktable database lock files after its process has stopped."""
    removed = []
    for path in _lock_files():
        try:
            os.remove(path)
            removed.append(path)
        except FileNotFoundError:
            pass
    return removed


def darktable_launchable() -> bool:
    """Whether the darktable executable can be found (checked before stopping a running one)."""
    exe = config.darktable_exe()
    return os.path.isfile(exe) or shutil.which(exe) is not None


def _launch_darktable() -> subprocess.Popen:
    """Launch darktable detached and capture startup output in the system temp directory."""
    log_path = os.path.join(tempfile.gettempdir(), "darktable-mcp.log")
    try:
        log: Any = open(log_path, "a", encoding="utf-8")
    except OSError:  # e.g. a log file owned by another user: launching matters more than logging
        log = subprocess.DEVNULL
    kwargs: dict[str, Any] = {"stdout": log, "stderr": subprocess.STDOUT, "close_fds": True}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        return subprocess.Popen([config.darktable_exe()], **kwargs)
    except OSError as exc:
        raise DarktableError(
            f"could not launch darktable ({config.darktable_exe()!r}): {exc}",
            hint="Install darktable, put it on PATH, or set DARKTABLE_BIN_DIR to its bin folder.",
        ) from exc
    finally:
        if log is not subprocess.DEVNULL:
            log.close()


def _lua_literal(value: Any) -> str:
    """Render a Python value as a Lua literal for embedding in a call expression."""
    if value is None:
        return "nil"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("non-finite floats are not valid Lua literals")
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "{" + ", ".join(_lua_literal(item) for item in value) + "}"
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise ValueError("dictionary keys must be text to become Lua table fields")
        return "{" + ", ".join(f"[{_lua_literal(key)}]={_lua_literal(item)}" for key, item in value.items()) + "}"
    escaped = []
    text = str(value)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("text contains unpaired surrogate characters and cannot be sent to darktable") from exc
    for char in text:
        code = ord(char)
        if char == "\\":
            escaped.append("\\\\")
        elif char == '"':
            escaped.append('\\"')
        elif char == "\n":
            escaped.append("\\n")
        elif char == "\r":
            escaped.append("\\r")
        elif char == "\t":
            escaped.append("\\t")
        elif code < 0x20 or code == 0x7F:
            escaped.append(f"\\{code:03d}")
        else:
            escaped.append(char)
    return '"' + "".join(escaped) + '"'


def _gvariant_string(text: str) -> str:
    """Quote text as a GVariant string literal so gdbus passes it through unmodified.

    gdbus otherwise parses a bare argument itself: it consumes backslash escapes, drops
    control characters and rejects double quotes, corrupting any Lua string literal in it.
    """
    out = []
    for char in text:
        code = ord(char)
        if char == "\\":
            out.append("\\\\")
        elif char == "'":
            out.append("\\'")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\u{code:04x}")
        else:
            out.append(char)
    return "'" + "".join(out) + "'"


class Bridge:
    def __init__(self, gdbus: str | None = None, timeout: float | None = None) -> None:
        self._gdbus = gdbus or config.gdbus_path()
        self._timeout = timeout if timeout is not None else config.default_timeout()
        self._helper_loaded = False
        self._lock = threading.RLock()

    # -- low level ---------------------------------------------------------

    def reset_helper(self) -> None:
        """Forget that the Lua helper is loaded (e.g. after darktable restarted)."""
        with self._lock:
            self._helper_loaded = False

    def raw_lua(self, lua: str, timeout: float | None = None) -> Any:
        """Execute a Lua string in the session; return the first tuple element (or None).

        Serialised with every other call; waiting for the lock counts against ``timeout``.
        """
        wait = timeout if timeout is not None else self._timeout
        if not self._lock.acquire(timeout=wait):
            raise DarktableTimeout(
                f"another darktable call was still running after {wait:g}s.",
                hint="Wait for the previous call to finish, then retry.",
            )
        try:
            return self._raw_lua_locked(lua, timeout)
        finally:
            self._lock.release()

    def _raw_lua_locked(self, lua: str, timeout: float | None = None) -> Any:
        cmd = [
            self._gdbus, "call", "--session",
            "--dest", config.DBUS_DEST,
            "--object-path", config.DBUS_OBJECT_PATH,
            "--method", config.DBUS_LUA_METHOD,
            # "--" ends option parsing so a Lua string starting with "-" (e.g. a "--" comment)
            # is never mistaken for a gdbus flag.
            "--", _gvariant_string(lua),
        ]
        t = timeout if timeout is not None else self._timeout
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=t)
        except FileNotFoundError as exc:
            raise DarktableError(
                f"gdbus not found at {self._gdbus!r}.",
                hint=(
                    "Set the DARKTABLE_BIN_DIR environment variable to your darktable "
                    "'bin' directory (the folder containing gdbus.exe and darktable.exe)."
                    if config._is_windows() else
                    "Install gdbus (package glib2, or libglib2.0-bin on Debian/Ubuntu) and make "
                    "sure it is on PATH, or set DARKTABLE_BIN_DIR to the folder that contains it."
                ),
            ) from exc
        except OSError as exc:  # pragma: no cover - unexpected spawn failure
            raise DarktableError(f"failed to run gdbus: {exc}", hint="Check the gdbus path and permissions.") from exc
        except subprocess.TimeoutExpired as exc:
            if _process_running():
                raise DarktableHung(f"darktable did not respond within {t:g}s.") from exc
            raise DarktableTimeout(
                f"darktable did not respond within {t:g}s.",
                hint="If this was a full-resolution export, it can take longer than the default "
                "timeout; raise it with the DARKTABLE_MCP_TIMEOUT env var (seconds) or export at "
                "a capped size. If darktable seems frozen, it may have crashed.",
            ) from exc

        if proc.returncode != 0:
            self._raise_for_stderr(proc.stderr or proc.stdout)
        return self._parse_reply(proc.stdout)

    def _raise_for_stderr(self, stderr: str) -> None:
        text = stderr.strip()
        low = text.lower()
        if "serviceunknown" in low or "was not provided by any" in low or "name org.darktable" in low:
            # If we had a working session and it vanished, darktable likely crashed/closed.
            crashed = self._helper_loaded
            locks = _lock_files()
            self._helper_loaded = False  # force re-bootstrap on reconnect
            if crashed:
                hint = "The darktable session ended unexpectedly (it may have crashed or been closed)."
                if locks:
                    hint += (
                        " Stale lock files remain and will block the next launch — delete them: "
                        + "; ".join(locks)
                    )
                else:
                    hint += " Reopen the darktable GUI and try again."
                raise DarktableNotRunning("lost connection to darktable.", hint=hint)
            raise DarktableNotRunning(
                "darktable is not running.",
                hint="Open the darktable GUI (this bridge drives a live session; darktable-cli "
                "does not expose it), then try again.",
            )
        if "timeout was reached" in low or "noreply" in low and "timeout" in low:
            # gdbus's own DBus timeout — the way real GUI hangs actually surfaced in the field
            # (darktable alive, main loop frozen), not as a subprocess TimeoutExpired.
            if _process_running():
                raise DarktableHung("darktable did not answer the DBus call (gdbus timed out).")
            raise DarktableTimeout(text, hint="darktable did not answer in time; check it is still open.")
        marker = "org.darktable.Error.LuaError:"
        if marker in text:
            msg = text.split(marker, 1)[1].strip()
            raise DarktableLuaError(msg, hint="This is an error from inside darktable's Lua engine.")
        raise DarktableError(text or "unknown gdbus error", hint="Raw gdbus/DBus error; see message.")

    @staticmethod
    def _parse_reply(stdout: str) -> Any:
        out = stdout.strip()
        if not out:
            return None
        try:
            value = ast.literal_eval(out)
        except (ValueError, SyntaxError):
            raise DarktableError(
                f"unparsable reply from darktable: {stdout[:200]!r}",
                hint="The raw reply could not be parsed as a GVariant tuple.",
            ) from None
        if isinstance(value, tuple):
            return value[0] if value else None
        return value

    # -- helper bootstrap --------------------------------------------------

    def ensure_helper(self) -> None:
        if self._helper_loaded:
            return
        # Reload if absent OR if an older helper (missing the _call dispatcher) is present.
        kind = self.raw_lua("return type(dtmcp) .. '/' .. type(rawget(dtmcp or {}, '_call'))")
        if kind != "table/function":
            # Load the helper by having darktable dofile() it from disk.
            helper_uri = HELPER_PATH.as_posix()
            self.raw_lua(f"return dofile({_lua_literal(helper_uri)})")
        self._helper_loaded = True

    def call(self, func: str, *args: Any, timeout: float | None = None) -> Any:
        """Call ``dtmcp.<func>(args...)`` via the safe dispatcher; decode its JSON return value.

        Uses ``dtmcp._call`` so a Lua error inside the helper comes back as a structured
        ``{"error": ...}`` result instead of a raw DBus error.
        """
        wait = timeout if timeout is not None else self._timeout
        if not self._lock.acquire(timeout=wait):
            raise DarktableTimeout(
                f"another darktable call was still running after {wait:g}s.",
                hint="Wait for the previous call to finish, then retry.",
            )
        try:  # one gdbus conversation at a time; bootstrap state is shared
            self.ensure_helper()
            arglist = ", ".join(_lua_literal(a) for a in (func, *args))
            result = self.raw_lua(f"return dtmcp._call({arglist})", timeout=timeout)
        finally:
            self._lock.release()
        if result is None or result == "":
            return None
        try:
            return json.loads(result)
        except (TypeError, json.JSONDecodeError):
            if isinstance(result, str) and result.lstrip()[:1] in ("{", "["):
                raise DarktableError(
                    f"malformed reply from darktable's Lua helper: {result[:200]!r}",
                    hint="The reply looked like JSON but was cut off or corrupt; retry the call.",
                ) from None
            return result

    def diagnose(self) -> dict[str, Any]:
        """Collect troubleshooting facts without assuming darktable is up."""
        info: dict[str, Any] = {
            "platform": __import__("sys").platform,
            "gdbus_path": self._gdbus,
            "gdbus_exists": os.path.exists(self._gdbus),
            "bin_dir": config.bin_dir(),
            "config_dir": config.config_dir(),
            "darktable_path": config.darktable_exe(),
            "lock_files": _lock_files(),
            "timeout_seconds": self._timeout,
            "config_warnings": config.warnings(),
            "process_running": _process_running(),
        }
        try:
            self.reset_helper()
            status = self.call("status", timeout=10)
            info["darktable_running"] = True
            info["darktable"] = status
        except DarktableError as exc:
            info["darktable_running"] = False
            info["error"] = str(exc)
            info["hint"] = getattr(exc, "hint", "")
        return info
