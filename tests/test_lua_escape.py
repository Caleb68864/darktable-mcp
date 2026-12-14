"""Lua literal escaping and bridge bootstrap regression tests."""

import shutil
import subprocess

import pytest

import darktable_mcp.bridge as bridge_mod
from darktable_mcp.bridge import Bridge, DarktableError, _lua_literal


@pytest.mark.parametrize(
    "value",
    [
        "Café 日本",
        "tab\there",
        "line1\nline2",
        'say "hi"',
        "back\\slash",
        "a\x01b",
        "\x7f",
        "emoji 😀",
        "",
    ],
)
def test_01_lua_literals_round_trip(value):
    lua = shutil.which("lua5.4") or shutil.which("lua")
    if not lua:
        pytest.skip("Lua interpreter is not installed")
    result = subprocess.run(
        [lua, "-e", f"io.write({_lua_literal(value)})"],
        capture_output=True,
        check=True,
    )
    assert result.stdout == value.encode("utf-8")


def test_02_string_escaping_without_lua():
    assert "\\u" not in _lua_literal("Café")
    assert _lua_literal("Café") == '"Café"'
    assert _lua_literal("a\x01b") == '"a\\001b"'


def test_03_lua_literal_values_and_non_finite_floats():
    with pytest.raises(ValueError):
        _lua_literal(float("nan"))
    with pytest.raises(ValueError):
        _lua_literal(float("inf"))
    assert _lua_literal(None) == "nil"
    assert _lua_literal(True) == "true"
    assert _lua_literal(3) == "3"


def test_04_ensure_helper_escapes_single_quote_in_path(monkeypatch, tmp_path):
    monkeypatch.setattr(bridge_mod, "HELPER_PATH", tmp_path / "it's.lua")
    calls = []

    def fake_raw_lua(self, lua, timeout=None):
        calls.append(lua)
        return "missing" if len(calls) == 1 else None

    monkeypatch.setattr(Bridge, "raw_lua", fake_raw_lua)
    Bridge().ensure_helper()
    assert 'dofile("' in calls[1]
    assert "dofile('" not in calls[1]


def test_05_unparsable_reply_raises_with_raw_prefix():
    with pytest.raises(DarktableError, match="not a tuple") as exc:
        Bridge._parse_reply("not a tuple (((")
    assert "unparsable reply from darktable" in str(exc.value)
    assert "not a tuple" in str(exc.value)
