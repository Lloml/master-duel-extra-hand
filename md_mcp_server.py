#!/usr/bin/env python3
"""Stdio MCP server entrypoint for Yu-Gi-Oh! Master Duel."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from md_mcp.server import run_stdio_server

if __name__ == "__main__":
    run_stdio_server()
