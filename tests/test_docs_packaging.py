"""Documentation and package metadata consistency checks."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

import darktable_mcp
from darktable_mcp import server

ROOT = Path(__file__).resolve().parents[1]


def test_every_mcp_tool_is_documented_in_readme():
    tree = ast.parse((ROOT / "darktable_mcp" / "server.py").read_text(encoding="utf-8"))
    tool_names = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if any(
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and isinstance(decorator.func.value, ast.Name)
            and decorator.func.value.id == "mcp"
            and decorator.func.attr == "tool"
            for decorator in node.decorator_list
        ):
            tool_names.add(node.name)

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    missing = sorted(name for name in tool_names if f"`{name}`" not in readme)
    assert not missing, f"README is missing MCP tool names: {missing}"


def test_lua_helper_is_packaged_next_to_python_package():
    helper = Path(darktable_mcp.__file__).parent / "lua" / "dtmcp.lua"
    assert helper.is_file()
    assert re.search(r"function\s+dtmcp\._call\b", helper.read_text(encoding="utf-8"))


def test_script_entry_point_matches_callable_server_main():
    assert callable(server.main)
    if sys.version_info < (3, 11):
        pytest.skip("tomllib is available starting with Python 3.11")

    import tomllib

    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert metadata["project"]["scripts"]["darktable-mcp"] == "darktable_mcp.server:main"


def test_readme_relative_docs_links_exist():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    links = re.findall(r"\]\((docs/[^)\s#]+)(?:#[^)]*)?\)", readme)
    missing = [target for target in links if not (ROOT / target).is_file()]
    assert not missing, f"README links point to missing files: {missing}"
