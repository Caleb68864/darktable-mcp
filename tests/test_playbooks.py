"""Playbooks must stay true to the tools: every tool, parameter, control, module, look and shape they
name has to exist, and the registry, the MCP surface, the README and the packaged skill must agree.

No darktable is needed: the playbooks are only parsed and checked against the code.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import re
from pathlib import Path

import pytest

from darktable_mcp import controls, masks, playbooks, server

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "darktable_mcp"
SKILL = ROOT / "skills" / "darktable-editing" / "SKILL.md"

REQUIRED = {
    "local-edit-basics", "sky-and-foreground", "portrait-retouch", "dodge-and-burn", "subject-pop",
    "spot-and-distraction-removal", "crop-and-straighten", "batch-consistent-look", "safe-experimenting",
}


def _tool_names() -> set[str]:
    return {tool.name for tool in asyncio.run(server.mcp.list_tools())}


def _spans(body: str) -> list[str]:
    assert body.count("`") % 2 == 0, "an odd number of backticks: a span is unterminated"
    return [" ".join(span.split()) for span in re.findall(r"`([^`]+)`", body)]


def _module_ok(value: object) -> bool:
    return isinstance(value, str) and (
        value in controls.MODULES or value in controls.MODULES.values() or value == "retouch")


def _literal(node: ast.AST):
    """The Python value of an argument, or the `_PLACEHOLDER` marker when it names something (e.g. horizon_y)."""
    try:
        return ast.literal_eval(node)
    except ValueError:
        return _PLACEHOLDER


_PLACEHOLDER = object()


def _contains_placeholder(value: object) -> bool:
    if value is _PLACEHOLDER:
        return True
    if isinstance(value, dict):
        return any(_contains_placeholder(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_placeholder(v) for v in value)
    return False


def _parse_call(span: str) -> ast.Call:
    text = re.sub(r"\btrue\b", "True", span)
    text = re.sub(r"\bfalse\b", "False", text)
    text = re.sub(r"\bnull\b", "None", text)
    try:
        node = ast.parse(text, mode="eval").body
    except SyntaxError as exc:
        raise AssertionError(f"playbook example is not a well-formed call: `{span}` ({exc})") from exc
    assert isinstance(node, ast.Call) and isinstance(node.func, ast.Name), f"not a plain tool call: `{span}`"
    return node


def _check_values(tool: str, arguments: dict[str, object], span: str) -> None:
    """Value-level checks for the arguments of one example call (placeholders are skipped)."""
    geometry = masks.Geometry(1200, 800)
    for name, value in arguments.items():
        if _contains_placeholder(value):
            continue
        where = f"`{span}`"
        if tool in ("set_control", "adjust") and name == "control":
            assert value in controls.CONTROLS, f"{where}: unknown control {value!r}"
        if tool == "apply_look" and name == "look":
            assert value in controls.LOOKS, f"{where}: unknown look {value!r}"
        if tool == "set_module" and name == "module":
            assert value in controls.MODULES, f"{where}: unknown module {value!r}"
        if name == "module":
            assert _module_ok(value), f"{where}: unknown module {value!r}"
        if tool == "copy_modules" and name == "modules":
            for entry in value:
                assert _module_ok(entry.partition(":")[0]), f"{where}: unknown module {entry!r}"
        if tool == "add_mask" and name == "shapes":
            for shape in value:
                masks.build_shape(shape, geometry)
        if tool == "retouch" and name == "spots":
            for spot in value:
                masks.build_shape(spot, geometry, masks._SPOT_KEYS)
                assert spot.get("mode", "heal") in masks.RETOUCH_ALGORITHMS, f"{where}: bad retouch mode"
        if tool == "add_parametric_mask" and name == "channel":
            assert value in ("luminance", "hue", "chroma"), f"{where}: unknown channel {value!r}"
        if tool == "set_blend" and name == "blend_mode":
            assert value in masks.BLEND_MODES, f"{where}: unknown blend mode {value!r}"
        if tool == "compare_preview" and name == "against":
            assert value in ("original", "checkpoint"), f"{where}: bad against {value!r}"
        if tool == "compare_preview" and name == "layout":
            assert value in ("side_by_side", "stacked")
        if tool == "set_collection" and name == "rules":
            for index, rule in enumerate(value):
                _converted, error = server._collection_rule(rule, index)
                assert error is None, f"{where}: {error}"
        if tool == "straighten" and name == "degrees":
            assert abs(value) <= 10, f"{where}: straighten takes -10..10"
        if tool == "crop" and name in ("left", "top", "right", "bottom"):
            assert 0 <= value <= 1
        if tool == "get_preview" and name == "region":
            assert len(value) == 4 and all(0 <= v <= 1 for v in value)
            assert value[2] - value[0] >= 0.02 and value[3] - value[1] >= 0.02, f"{where}: region too small"
        if tool == "get_preview" and name == "max_size":
            assert 64 <= value <= 4096
        if tool == "add_module_instance" and name == "settings":
            assert set(value) <= {"exposure", "black"}, f"{where}: only exposure settings are supported"
        if name == "instance":
            assert 0 <= value <= masks.MAX_INSTANCE


def _check_call(span: str, tools: set[str]) -> None:
    node = _parse_call(span)
    tool = node.func.id
    if tool not in tools:
        assert tool in playbooks.OPTIONAL_TOOLS, f"`{span}`: '{tool}' is not a registered tool"
        return
    function = getattr(server, tool)
    signature = inspect.signature(function)
    args = [_literal(a) for a in node.args]
    kwargs = {k.arg: _literal(k.value) for k in node.keywords}
    try:
        bound = signature.bind(*args, **kwargs)
    except TypeError as exc:
        raise AssertionError(f"`{span}` does not match the signature of {tool}{signature}: {exc}") from exc
    _check_values(tool, dict(bound.arguments), span)


def _all_parameter_names() -> set[str]:
    names: set[str] = set()
    for tool in _tool_names():
        names.update(inspect.signature(getattr(server, tool)).parameters)
    return names


def _source_words() -> set[str]:
    words: set[str] = set()
    for path in [*PACKAGE.glob("*.py"), PACKAGE / "lua" / "dtmcp.lua"]:
        words.update(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", path.read_text(encoding="utf-8")))
    return words


def _check_bare(span: str, tools: set[str], known: set[str]) -> None:
    if span in tools or span in playbooks.OPTIONAL_TOOLS or span in controls.CONTROLS:
        return
    assert (span in controls.MODULES or span in controls.MODULES.values() or span in controls.LOOKS
            or span in known), f"`{span}` is not a tool, control, module, look, parameter or name used by the code"


# ---- the registry -----------------------------------------------------------------------------

def test_required_playbooks_exist_and_are_well_formed():
    assert REQUIRED <= set(playbooks.PLAYBOOKS)
    for name, playbook in playbooks.PLAYBOOKS.items():
        assert playbook.name == name and re.fullmatch(r"[a-z]+(-[a-z]+)*", name)
        assert 20 <= len(playbook.use_when) <= 140 and "\n" not in playbook.use_when
        text = playbook.body.lower()
        assert "## steps" in text or "## dust" in text, f"{name}: no steps section"
        assert "mistakes" in text, f"{name}: no common mistakes"
        assert re.search(r"^1\. ", playbook.body, re.M), f"{name}: steps are not numbered"
        if name not in ("batch-consistent-look", "safe-experimenting"):   # workflows without tunable amounts
            assert re.search(r"\d\.\d", playbook.body), f"{name}: no starting values"


@pytest.mark.parametrize("name", sorted(playbooks.PLAYBOOKS))
def test_playbook_calls_match_the_real_tools(name):
    tools = _tool_names()
    known = _all_parameter_names() | _source_words()
    for span in _spans(playbooks.PLAYBOOKS[name].body):
        if re.fullmatch(r"[a-z_][a-z0-9_]*\(.*\)", span, re.S):
            _check_call(span, tools)
        elif re.fullmatch(r"[a-z_][a-z0-9_]*", span):
            _check_bare(span, tools, known)
        elif re.fullmatch(r"[a-z]+(-[a-z]+)+", span):
            assert span in playbooks.PLAYBOOKS, f"`{span}` is not a playbook name"
        elif re.fullmatch(r"[a-z_][a-z0-9_]*=\S.*", span):
            assert span.partition("=")[0] in known, f"`{span}`: unknown argument name"


def test_every_tool_the_playbooks_call_is_registered_and_none_is_misspelled():
    tools = _tool_names()
    called = set()
    for playbook in playbooks.PLAYBOOKS.values():
        for span in _spans(playbook.body):
            match = re.match(r"([a-z_][a-z0-9_]*)\(", span)
            if match:
                called.add(match.group(1))
    assert called - playbooks.OPTIONAL_TOOLS <= tools
    # the playbooks between them exercise the headline tools
    assert {"add_mask", "add_parametric_mask", "retouch", "get_preview", "compare_preview", "mark_checkpoint",
            "restore_checkpoint", "copy_modules", "add_module_instance", "set_blend", "crop",
            "straighten", "search_images"} <= called


def test_playbooks_do_not_depend_on_the_optional_tools():
    for playbook in playbooks.PLAYBOOKS.values():
        for name in playbooks.OPTIONAL_TOOLS:
            for line in playbook.body.splitlines():
                if f"`{name}" in line:
                    assert "if `" in line or "Optional" in line or "optional" in line, (
                        f"{playbook.name}: '{name}' must be offered as an optional alternative only")


def test_the_checks_catch_a_stale_playbook():
    tools = _tool_names()
    for bad in ('add_maks("exposure", [])', 'add_mask("exposure", [], colour=1)', 'set_control("exposur", 1)',
                'apply_look("sparkly")', 'add_mask("exposure", [{"type": "star"}])',
                'retouch([{"x": 0.1, "y": 0.1, "radius": 0.01, "mode": "smudge"}])',
                'add_module_instance("exposure", settings={"saturation": 1})', 'add_mask("exposure"'):
        with pytest.raises((AssertionError, masks.MaskError)):
            _check_call(bad, tools)
        # (shape and mode errors come from the validators as MaskError, which is a ValueError)
    with pytest.raises(AssertionError):
        _check_bare("no_such_thing", tools, set())


# ---- the tools ----------------------------------------------------------------------------------

def test_list_playbooks_matches_the_registry():
    reply = server.list_playbooks()
    assert reply["ok"]
    listed = reply["result"]["playbooks"]
    assert [row["name"] for row in listed] == list(playbooks.PLAYBOOKS)
    assert all(row["use_when"] == playbooks.PLAYBOOKS[row["name"]].use_when for row in listed)


def test_get_playbook_returns_the_body_and_accepts_loose_names():
    for name, playbook in playbooks.PLAYBOOKS.items():
        reply = server.get_playbook(name)
        assert reply["ok"] and reply["result"]["name"] == name and reply["result"]["playbook"] == playbook.body
    assert server.get_playbook("  Local_Edit_Basics ")["result"]["name"] == "local-edit-basics"


@pytest.mark.parametrize("bad", ["nope", "", "local", None, 5])
def test_get_playbook_unknown_name_lists_the_valid_names(bad):
    reply = server.get_playbook(bad)
    assert reply["ok"] is False and reply["error"] == "unknown_playbook"
    for name in playbooks.PLAYBOOKS:
        assert name in reply["message"]


def test_both_tools_are_registered():
    assert {"list_playbooks", "get_playbook"} <= _tool_names()


def test_every_playbook_is_also_an_mcp_prompt():
    prompts = {p.name: p for p in asyncio.run(server.mcp.list_prompts())}
    assert set(prompts) >= set(playbooks.PLAYBOOKS)
    for name, playbook in playbooks.PLAYBOOKS.items():
        assert prompts[name].description == playbook.use_when
        result = asyncio.run(server.mcp.get_prompt(name))
        text = result.messages[0].content.text
        assert playbook.body in text and name in text


def test_server_instructions_point_at_the_playbooks_briefly():
    instructions = server.mcp.instructions or ""
    assert "get_playbook" in instructions and "list_playbooks" in instructions
    assert len(instructions) < 600, "the instructions are a pointer, not the playbooks"
    assert "get_playbook" in controls.INTENT_GUIDE and "list_playbooks" in controls.INTENT_GUIDE
    for playbook in playbooks.PLAYBOOKS.values():
        assert playbook.body[:200] not in instructions + controls.INTENT_GUIDE


# ---- the README and the packaged skill -----------------------------------------------------------

def test_readme_tool_count_matches_the_server():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    match = re.search(r"exposes \*\*(\d+) tools\*\*", readme)
    assert match and int(match.group(1)) == len(_tool_names())
    source = (PACKAGE / "server.py").read_text(encoding="utf-8")
    assert int(match.group(1)) == source.count("@mcp.tool()")


def test_readme_lists_every_playbook():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for name in playbooks.PLAYBOOKS:
        assert f"`{name}`" in readme


def _skill() -> tuple[dict[str, str], str]:
    text = SKILL.read_text(encoding="utf-8")
    match = re.match(r"---\n(.*?)\n---\n(.*)", text, re.S)
    assert match, "SKILL.md needs YAML frontmatter"
    fields = dict(re.findall(r"^([a-z-]+):\s*(.+)$", match.group(1), re.M))
    return fields, match.group(2)


def test_skill_has_frontmatter_that_says_when_to_use_it():
    fields, body = _skill()
    assert fields["name"] == "darktable-editing" == SKILL.parent.name
    assert fields["description"].startswith("Use when") and len(fields["description"]) < 1024
    assert "get_playbook" in body and "list_playbooks" in body


def test_skill_playbook_index_is_exactly_the_registry():
    _fields, body = _skill()
    assert playbooks.skill_index_block() in body, (
        "the skill's playbook list is out of date: run `python -m darktable_mcp.playbooks` and paste the block")
    listed = set(re.findall(r"^- `([a-z-]+)`", body, re.M))
    assert listed == set(playbooks.PLAYBOOKS)


def test_skill_calls_are_real_tools():
    _fields, body = _skill()
    tools = _tool_names()
    for span in _spans(body):
        if re.fullmatch(r"[a-z_][a-z0-9_]*\(.*\)", span, re.S):
            _check_call(span, tools)
