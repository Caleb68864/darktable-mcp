"""Defensive parsing for optional environment configuration."""

from __future__ import annotations

import pytest

from darktable_mcp import config
from darktable_mcp.bridge import Bridge, DarktableNotRunning


def test_env_float_accepts_valid_value(monkeypatch):
    monkeypatch.setenv("DARKTABLE_MCP_TIMEOUT", "45")
    assert config.env_float("DARKTABLE_MCP_TIMEOUT", 30, 1, 3600) == (45.0, None)
    assert config.default_timeout() == 45.0


@pytest.mark.parametrize("raw", ["abc", "", "nan", "inf"])
def test_env_float_invalid_values_fall_back_with_warning(monkeypatch, raw):
    monkeypatch.setenv("DARKTABLE_MCP_TIMEOUT", raw)
    value, warning = config.env_float("DARKTABLE_MCP_TIMEOUT", 30, 1, 3600)
    assert value == 30
    assert warning is not None and "DARKTABLE_MCP_TIMEOUT" in warning


@pytest.mark.parametrize("raw", ["0", "-5"])
def test_timeout_below_minimum_falls_back(monkeypatch, raw):
    monkeypatch.setenv("DARKTABLE_MCP_TIMEOUT", raw)
    assert config.default_timeout() == 30


def test_settle_zero_is_valid(monkeypatch):
    monkeypatch.setenv("DARKTABLE_MCP_SETTLE", "0")
    assert config.settle_seconds() == 0


@pytest.mark.parametrize("name, default, minimum, maximum", [
    ("DARKTABLE_MCP_TIMEOUT", 30, 1, 3600),
    ("DARKTABLE_MCP_SETTLE", 30, 0, 300),
])
def test_env_float_above_maximum_falls_back(monkeypatch, name, default, minimum, maximum):
    monkeypatch.setenv(name, "99999")
    value, warning = config.env_float(name, default, minimum, maximum)
    assert value == default
    assert warning is not None and name in warning


def test_bridge_bad_timeout_uses_default(monkeypatch):
    monkeypatch.setenv("DARKTABLE_MCP_TIMEOUT", "abc")
    assert Bridge(gdbus="gdbus")._timeout == 30


def test_diagnose_includes_config_warnings(monkeypatch):
    monkeypatch.setenv("DARKTABLE_MCP_TIMEOUT", "abc")
    bridge = Bridge(gdbus="gdbus")

    def not_running(*args, **kwargs):
        raise DarktableNotRunning("darktable is not running")

    monkeypatch.setattr(bridge, "call", not_running)
    info = bridge.diagnose()
    assert any("DARKTABLE_MCP_TIMEOUT" in warning for warning in info["config_warnings"])
