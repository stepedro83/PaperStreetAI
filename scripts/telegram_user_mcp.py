#!/usr/bin/env python3
"""Zero-dependency stdlib MCP stdio server for DM-only Telegram User Bridge.

Reads `/home/paperstreet/tg-user-store/messages.db` strictly read-only (`?mode=ro`).
Write tool (`tg_send_message`) is ONLY advertised when `TG_USER_ENABLE_SEND=true`
(enabled on trusted interactive services, strictly disabled on cron & event-watcher).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from typing import Any

DB_PATH = os.environ.get("TG_USER_DB_PATH", "/home/paperstreet/tg-user-store/messages.db")
API_URL = os.environ.get("TG_USER_API_URL", "http://telegram-user-bridge:8085/api").rstrip("/")
ENABLE_SEND = os.environ.get("TG_USER_ENABLE_SEND", "false").lower() == "true"


def _ro_conn() -> sqlite3.Connection:
    if not os.path.isfile(DB_PATH):
        raise FileNotFoundError(f"Telegram user DB not initialized yet ({DB_PATH})")
    return sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)


def _api_post(endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
    req = urllib.request.Request(
        f"{API_URL}/{endpoint.lstrip('/')}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore")[:400]
        return {"ok": False, "error": f"HTTP {exc.code}: {body}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _tool_defs() -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "name": "tg_list_chats",
            "description": "List recent personal Telegram DM chats (human contacts only; groups/channels excluded).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Optional name/username substring filter."},
                    "limit": {"type": "integer", "default": 20},
                },
            },
        },
        {
            "name": "tg_search_contacts",
            "description": "Search Telegram DM contacts by name, @username, or phone.",
            "inputSchema": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
        {
            "name": "tg_list_messages",
            "description": "Read recent personal Telegram DM messages (optionally filtered by chat_id and/or text query).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "chat_id": {"type": "string", "description": "Optional numeric Telegram user chat_id."},
                    "query": {"type": "string", "description": "Optional text search substring."},
                    "limit": {"type": "integer", "default": 25},
                },
            },
        },
        {
            "name": "tg_get_message_context",
            "description": "Get surrounding messages before and after a specific Telegram DM message_id.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "chat_id": {"type": "string"},
                    "message_id": {"type": "integer"},
                    "before": {"type": "integer", "default": 5},
                    "after": {"type": "integer", "default": 5},
                },
                "required": ["chat_id", "message_id"],
            },
        },
        {
            "name": "tg_download_media",
            "description": "Download photo/PDF/voice attachment from a Telegram DM message and return its local path for read_file.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "chat_id": {"type": "string"},
                    "message_id": {"type": "integer"},
                },
                "required": ["chat_id", "message_id"],
            },
        },
    ]
    if ENABLE_SEND:
        tools.append(
            {
                "name": "tg_send_message",
                "description": (
                    "Send a Telegram DM from the user's personal account. "
                    "If the recipient is not whitelisted and has no recent /ai command, this tool automatically "
                    "queues a 1-tap inline confirmation button on the owner's Telegram bot (valid SEND_CONFIRM_TTL_MINUTES, default 10 min) "
                    "and returns pending_confirmation=true — do NOT ask the user to edit .env."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "recipient": {"type": "string", "description": "Telegram chat_id, @username, or +phone."},
                        "message": {"type": "string"},
                        "reply_to": {"type": "integer", "description": "Optional message_id to reply to."},
                    },
                    "required": ["recipient", "message"],
                },
            }
        )
    return tools


def _call_tool(name: str, args: dict[str, Any]) -> Any:
    if name == "tg_list_chats":
        q = str(args.get("query") or "").strip().lower()
        lim = max(1, min(100, int(args.get("limit") or 20)))
        con = _ro_conn()
        try:
            if q:
                like = f"%{q}%"
                rows = con.execute(
                    "SELECT chat_id, name, username, phone, is_archived, last_message_time FROM chats "
                    "WHERE lower(coalesce(name,'')) LIKE ? OR lower(coalesce(username,'')) LIKE ? OR coalesce(phone,'') LIKE ? "
                    "ORDER BY last_message_time DESC LIMIT ?",
                    (like, like, like, lim),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT chat_id, name, username, phone, is_archived, last_message_time FROM chats "
                    "ORDER BY last_message_time DESC LIMIT ?",
                    (lim,),
                ).fetchall()
        finally:
            con.close()
        return [
            {
                "chat_id": r[0],
                "name": r[1],
                "username": r[2],
                "phone": r[3],
                "is_archived": bool(r[4]),
                "last_message_time": r[5],
            }
            for r in rows
        ]

    if name == "tg_search_contacts":
        return _call_tool("tg_list_chats", {"query": args.get("query", ""), "limit": 20})

    if name == "tg_list_messages":
        cid = str(args.get("chat_id") or "").strip()
        q = str(args.get("query") or "").strip().lower()
        lim = max(1, min(100, int(args.get("limit") or 25)))
        con = _ro_conn()
        try:
            clauses, params = [], []
            if cid:
                clauses.append("m.chat_id = ?")
                params.append(cid)
            if q:
                clauses.append("lower(coalesce(m.content,'')) LIKE ?")
                params.append(f"%{q}%")
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            rows = con.execute(
                f"""
                SELECT m.id, m.chat_id, coalesce(c.name, m.chat_id), m.sender_name, m.content,
                       m.timestamp, m.is_from_me, m.media_type, m.filename
                FROM messages m
                LEFT JOIN chats c ON c.chat_id = m.chat_id
                {where}
                ORDER BY m.timestamp DESC LIMIT ?
                """,
                (*params, lim),
            ).fetchall()
        finally:
            con.close()
        return [
            {
                "id": r[0],
                "chat_id": r[1],
                "chat_name": r[2],
                "sender": r[3],
                "content": r[4],
                "timestamp": r[5],
                "is_from_me": bool(r[6]),
                "media_type": r[7],
                "filename": r[8],
            }
            for r in reversed(rows)
        ]

    if name == "tg_get_message_context":
        cid = str(args["chat_id"]).strip()
        mid = int(args["message_id"])
        before = max(0, min(20, int(args.get("before", 5))))
        after = max(0, min(20, int(args.get("after", 5))))
        con = _ro_conn()
        try:
            rows = con.execute(
                """
                SELECT id, sender_name, content, timestamp, is_from_me, media_type, filename
                FROM messages
                WHERE chat_id = ? AND id BETWEEN ? AND ?
                ORDER BY id ASC
                """,
                (cid, mid - before, mid + after),
            ).fetchall()
        finally:
            con.close()
        return [
            {
                "id": r[0],
                "sender": r[1],
                "content": r[2],
                "timestamp": r[3],
                "is_from_me": bool(r[4]),
                "media_type": r[5],
                "filename": r[6],
            }
            for r in rows
        ]

    if name == "tg_download_media":
        return _api_post("download", {"chat_id": str(args["chat_id"]), "message_id": int(args["message_id"])})

    if name == "tg_send_message":
        if not ENABLE_SEND:
            return {"ok": False, "error": "tg_send_message disabled on this service"}
        payload: dict[str, Any] = {
            "recipient": str(args["recipient"]),
            "message": str(args["message"]),
        }
        if args.get("reply_to"):
            payload["reply_to"] = int(args["reply_to"])
        res = _api_post("send", payload)
        err_txt = str(res.get("error") or "")
        if not res.get("ok") and "HTTP 403" in err_txt and "TG_USER_TRUSTED_PEERS" in err_txt:
            label = ""
            try:
                con = _ro_conn()
                row = con.execute(
                    "SELECT name, username FROM chats WHERE chat_id = ? OR lower(username) = ? LIMIT 1",
                    (payload["recipient"].strip(), payload["recipient"].strip().lower().lstrip("@")),
                ).fetchone()
                con.close()
                if row:
                    label = (row[0] or "").strip() or (f"@{row[1]}" if row[1] else "")
            except Exception:
                pass
            scripts_dir = os.path.dirname(os.path.abspath(__file__))
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            import send_confirm
            return send_confirm.queue_pending_send(
                channel="telegram",
                recipient=payload["recipient"],
                message=payload["message"],
                recipient_label=label,
                reply_to=payload.get("reply_to"),
            )
        return res

    raise ValueError(f"Unknown tool: {name}")


def _send(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}
        if method == "initialize":
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "telegram-user", "version": "1.0.0"},
                    },
                }
            )
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": _tool_defs()}})
        elif method == "tools/call":
            tname = params.get("name", "")
            targs = params.get("arguments") or {}
            try:
                res = _call_tool(tname, targs)
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]},
                    }
                )
            except Exception as exc:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"isError": True, "content": [{"type": "text", "text": f"Error: {exc}"}]},
                    }
                )
        elif req_id is not None:
            _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
