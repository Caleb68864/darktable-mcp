"""CLI shim over darktable-mcp's tool functions.

Usage: dt.py <tool> [json-args]          -> prints JSON result
       dt.py get_preview <max> <out.jpg> -> writes preview JPEG
Several calls: dt.py batch '[["adjust",{"control":"exposure","direction":"up","amount":2}], ...]'
"""
import json
import sys

from darktable_mcp import server


def run(name, args):
    fn = getattr(server, name)
    return fn(**args)


if __name__ == "__main__":
    name = sys.argv[1]
    if name == "get_preview":
        img = server.get_preview(int(sys.argv[2]))
        open(sys.argv[3], "wb").write(img.data)
        print("wrote", sys.argv[3])
    elif name == "batch":
        for step, args in json.loads(sys.argv[2]):
            print(step, json.dumps(run(step, args), default=str))
    else:
        args = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
        print(json.dumps(run(name, args), indent=1, default=str))
