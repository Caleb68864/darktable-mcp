"""Bridge contract coverage for MCP tools that previously had no named tests."""

from __future__ import annotations

import ast
import tempfile
from pathlib import Path

import pytest

from darktable_mcp import server
from darktable_mcp.bridge import DarktableNotRunning

# Real paths: path-taking tools now refuse locations that do not exist.
_DIR = Path(tempfile.mkdtemp(prefix="dtmcp_test_")).as_posix()
_STYLE = f"{_DIR}/style.dtstyle"
Path(_STYLE).write_text("<dtstyle/>", encoding="utf-8")


@pytest.mark.parametrize("tool,args,expected_call", [
    (server.apply_style, ("  Matte  ", True), ("apply_style", "Matte", True)),
    (server.copy_edit, ("IMG_1", True), ("copy_edit", "IMG_1", True)),
    (server.delete_style, ("  Old  ",), ("delete_style", "Old")),
    (server.duplicate_image, (), ("duplicate_image",)),
    (server.get_selection, (), ("get_selection",)),
    (server.import_images, (_DIR,), ("import_images", _DIR)),
    (server.import_style, (f"  {_STYLE}  ",),
     ("import_style", _STYLE)),
    (server.list_collection, (1200,), ("list_collection", 1000)),
    (server.set_color_label, ("RED", False, True),
     ("set_color_label", "red", False, True)),
    (server.set_metadata, ("TITLE", "A photo"), ("set_metadata", "title", "A photo")),
])
def test_tool_bridge_call_success_and_lua_error(monkeypatch, tool, args, expected_call):
    raw = {"changed": True}
    calls = []

    def fake_call(*call_args):
        calls.append(call_args)
        return raw

    monkeypatch.setattr(server.bridge, "call", fake_call)
    assert tool(*args) == {"ok": True, "result": raw}
    assert calls == [expected_call]

    monkeypatch.setattr(server.bridge, "call", lambda *call_args: {"error": "boom"})
    result = tool(*args)
    assert result["ok"] is False
    assert result["message"] == "boom"


@pytest.mark.parametrize("tool,args", [
    (server.apply_style, ("matte",)),
    (server.copy_edit, ("IMG_1",)),
    (server.delete_style, ("old",)),
    (server.duplicate_image, ()),
    (server.get_selection, ()),
    (server.import_images, (_DIR,)),
    (server.import_style, (_STYLE,)),
    (server.list_collection, ()),
    (server.set_color_label, ("red",)),
    (server.set_metadata, ("title", "A photo")),
])
def test_tool_maps_darktable_not_running_with_hint(monkeypatch, tool, args):
    def not_running(*call_args):
        raise DarktableNotRunning("darktable is not running", hint="Open darktable.")

    monkeypatch.setattr(server.bridge, "call", not_running)
    result = tool(*args)
    assert result["ok"] is False
    assert result["error"] == "darktable_not_running"
    assert result["hint"]


def test_list_looks_returns_structured_look_list():
    result = server.list_looks()
    assert result["ok"] is True
    assert isinstance(result["result"]["looks"], list)


def test_diagnose_wraps_bridge_diagnosis(monkeypatch):
    diagnosis = {"running": False}
    monkeypatch.setattr(server.bridge, "diagnose", lambda: diagnosis)
    assert server.diagnose() == {"ok": True, "result": diagnosis}


def test_darktable_guide_returns_intent_guide():
    assert server.darktable_guide() == server.controls.INTENT_GUIDE


def test_every_mcp_tool_name_appears_in_a_test_file():
    server_path = Path(server.__file__)
    tree = ast.parse(server_path.read_text(encoding="utf-8"))
    tool_names = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr == "tool"
            and isinstance(decorator.func.value, ast.Name)
            and decorator.func.value.id == "mcp"
            for decorator in node.decorator_list
        )
    }
    test_files = Path(__file__).parent.glob("test_*.py")
    test_text = "\n".join(path.read_text(encoding="utf-8") for path in test_files)
    missing = sorted(name for name in tool_names if name not in test_text)
    assert not missing, f"MCP tools without a named test: {missing}"


@pytest.mark.parametrize("tool,args", [
    (server.import_images, ("/no/such/place",)),
    (server.import_images, ("   ",)),
    (server.import_style, ("/no/such/style.dtstyle",)),
    (server.import_style, (_DIR,)),  # a directory is not a style file
    (server.export_style, ("s", "/no/such/dir")),
    (server.export_style, ("s", _STYLE)),  # a file is not a directory
])
def test_path_tools_reject_missing_paths_without_calling_darktable(monkeypatch, tool, args):
    monkeypatch.setattr(server.bridge, "call", lambda *a: pytest.fail("must not reach darktable"))
    result = tool(*args)
    assert result["ok"] is False and result["error"] == "bad_path"


def test_path_tools_expand_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (tmp_path / "pics").mkdir()
    calls = []
    monkeypatch.setattr(server.bridge, "call", lambda *a: calls.append(a) or {})
    assert server.import_images("~/pics")["ok"] is True
    assert calls == [("import_images", str(tmp_path / "pics"))]
