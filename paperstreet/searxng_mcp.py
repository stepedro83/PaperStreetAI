#!/usr/bin/env python3
"""Minimal stdlib MCP stdio server exposing SearXNG web_search & web_fetch.

Reuses scripts/paperstreet/tools.py directly (zero duplicated logic).
Can be registered in agy, opencode, Goose, or any MCP client.

Env:
  SEARXNG_URL  (default: http://searxng:8080 inside Docker, http://127.0.0.1:8089 on host)
"""

from __future__ import annotations

import json
import os
import sys

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from paperstreet import tools as ps_tools  # noqa: E402

_ALLOWED = {"web_search", "web_fetch"}


def _mcp_tools() -> list[dict]:
    out = []
    for td in ps_tools.TOOL_DEFS:
        fn = td.get("function") or {}
        if fn.get("name") in _ALLOWED:
            out.append({
                "name": fn["name"],
                "description": fn.get("description") or "",
                "inputSchema": fn.get("parameters") or {"type": "object", "properties": {}},
            })
    return out


def _send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        mid = req.get("id")
        method = req.get("method") or ""
        params = req.get("params") or {}

        if method == "initialize":
            _send({
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "paperstreet-searxng", "version": "1.0.0"},
                },
            })
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": mid, "result": {"tools": _mcp_tools()}})
        elif method == "tools/call":
            tname = str(params.get("name") or "")
            targs = dict(params.get("arguments") or {})
            if tname not in _ALLOWED:
                _send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": f"Unknown tool: {tname}"}], "isError": True}})
                continue
            res_text = ps_tools.execute_tool(tname, targs)
            _send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": res_text}]}})
        elif mid is not None:
            _send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
