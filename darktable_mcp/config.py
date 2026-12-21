"""Locate darktable's binaries and platform-specific configuration directory."""

from __future__ import annotations

import os
import ntpath
import math
import shutil
import sys

# Default Windows install location. Override with the DARKTABLE_BIN_DIR env var.
DEFAULT_BIN_DIR = r"C:\Program Files\darktable\bin"

DBUS_DEST = "org.darktable.service"
DBUS_OBJECT_PATH = "/darktable"
DBUS_LUA_METHOD = "org.darktable.service.Remote.Lua"


def bin_dir() -> str:
    configured = os.environ.get("DARKTABLE_BIN_DIR")
    if configured:
        return configured
    return DEFAULT_BIN_DIR if _is_windows() else ""


def _is_windows() -> bool:
    return os.name == "nt" or sys.platform == "win32"


def config_dir() -> str:
    """Return darktable's per-user config directory, honoring explicit overrides."""
    override = os.environ.get("DARKTABLE_CONFIG_DIR")
    if override:
        return override
    if _is_windows():
        return ntpath.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "darktable")
    if sys.platform.startswith("linux") or sys.platform == "darwin":
        return os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "darktable")
    return os.path.join(os.path.expanduser("~/.config"), "darktable")


def gdbus_path() -> str:
    """Path to gdbus. Prefers darktable's bundled copy, falls back to PATH."""
    if _is_windows():
        bundled = ntpath.join(bin_dir(), "gdbus.exe")
        if os.path.exists(bundled):
            return bundled
        return shutil.which("gdbus.exe") or bundled
    return shutil.which("gdbus") or "gdbus"


def darktable_exe() -> str:
    configured = os.environ.get("DARKTABLE_BIN_DIR")
    if _is_windows():
        return ntpath.join(configured or DEFAULT_BIN_DIR, "darktable.exe")
    if configured:
        return os.path.join(configured, "darktable")
    return shutil.which("darktable") or "darktable"


def env_float(name: str, default: float, minimum: float, maximum: float) -> tuple[float, str | None]:
    raw = os.environ.get(name)
    if raw is None:
        return default, None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default, f"{name} has invalid value {raw!r}; using default {default:g}."
    if not math.isfinite(value) or not minimum <= value <= maximum:
        return default, f"{name} has invalid value {raw!r}; expected {minimum:g}..{maximum:g}, using default {default:g}."
    return value, None


def default_timeout() -> float:
    return env_float("DARKTABLE_MCP_TIMEOUT", 30, 1, 3600)[0]


def settle_seconds() -> float:
    return env_float("DARKTABLE_MCP_SETTLE", 30, 0, 300)[0]


def warnings() -> list[str]:
    return [
        warning
        for name, default, minimum, maximum in (
            ("DARKTABLE_MCP_TIMEOUT", 30, 1, 3600),
            ("DARKTABLE_MCP_SETTLE", 30, 0, 300),
        )
        if (warning := env_float(name, default, minimum, maximum)[1]) is not None
    ]
