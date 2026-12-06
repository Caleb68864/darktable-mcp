"""Run a raw Lua string in the live darktable session.

Usage: rawlua.py '<lua>'   (the chunk must `return` a string)
"""
import sys

from darktable_mcp.bridge import Bridge as B

b = B()
print(b.raw_lua(sys.argv[1]))
