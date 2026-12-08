#!/usr/bin/env python3
"""Compatibility entry for existing Studiolo Hermes profiles and both development Skills."""
from pathlib import Path
from runpy import run_path
import sys


try:
    _bridge = run_path(str(Path(__file__).resolve().parents[1] / "mcp" / "studiolo_mcp.py"))
except (FileNotFoundError, ModuleNotFoundError):
    sys.exit("Studiolo MCP: install the complete mcp/ directory beside hermes/.")
serve = _bridge["serve"]


if __name__ == "__main__":
    sys.exit(_bridge["main"]("studiolo-dev"))
