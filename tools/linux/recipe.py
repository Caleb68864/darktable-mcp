"""Apply an exact-value recipe to a photo via darktable-mcp's live Lua bridge, then preview.

Usage: recipe.py <IMG_xxxx> <recipe.json|-> <preview_out.jpg> [--no-reset]
recipe JSON: list of [action_path, element, effect, size]
  e.g. ["iop/exposure/exposure", "value", "set", 1.2]
       ["iop/channelmixerrgb", "enable", "off", 1]
"""
import json
import sys

from darktable_mcp import server
from darktable_mcp.server import bridge


def lua_str(s):
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def main():
    name, recipe_src, out = sys.argv[1:4]
    reset = "--no-reset" not in sys.argv
    steps = json.load(sys.stdin if recipe_src == "-" else open(recipe_src))
    print(server.open_in_darkroom(name)["result"]["opened"]["filename"])
    if reset:
        server.reset_current()
    lines = ['local dt=require "darktable"', "local a=dt.gui.action", "local r={}"]
    for path, element, effect, size in steps:
        lines.append(f"a({lua_str(path)},0,{lua_str(element)},{lua_str(effect)},{float(size)})")
        lines.append("dt.control.sleep(400)")
    lines.append("dtmcp._wait_ready()")
    lines.append('return "applied"')
    bridge.ensure_helper()
    print(bridge.raw_lua("\n".join(lines), timeout=120))
    img = server.get_preview(1024)
    open(out, "wb").write(img.data)
    print("preview", out)


if __name__ == "__main__":
    main()
