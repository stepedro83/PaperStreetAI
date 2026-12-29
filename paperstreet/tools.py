"""Unified tool-calling layer for local OpenAI-compatible LLM (e.g. Strata / Ollama / vLLM).

Gives local assistants parity with cloud MCPs using stdlib-only adapters:
  - Knowledge Wiki   (search_wiki, read_wiki_page, write_wiki_note)
  - Home Assistant   (ha_get_state, ha_call_service)
  - Google Workspace (gmail_search, gmail_read_thread, calendar_list_events, drive_search)
  - WhatsApp R/O     (whatsapp_search_chats, whatsapp_read_messages)
  - IBKR MCP R/O     (ibkr_list_tools, ibkr_call via ibkr_mcp_bridge.py)
"""

from __future__ import annotations

import datetime
import ipaddress
import json
import os
import pathlib
import re
import socket
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

from . import google_api, whatsapp_db, wiki

HOMELAB_DIR = os.environ.get("HOMELAB_DIR", "/home/paperstreet/app")
WIKI_DIR = os.environ.get("WIKI_DIR", "/home/paperstreet/knowledge-wiki")
SCRIPTS_DIR = os.path.join(HOMELAB_DIR, "scripts")
HA_URL = os.environ.get("HA_URL", "").strip().rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN", "").strip()
STRATA_URL = os.environ.get("STRATA_BASE_URL", "http://localhost:8080/v1").rstrip("/")
STRATA_KEY = os.environ.get("STRATA_API_KEY", "").strip()
BRAVE_CTL_URL = os.environ.get("BRAVE_CTL_URL", "http://brave-ctl:8099").rstrip("/")
BRAVE_CDP_URL = os.environ.get("BRAVE_CDP_URL", "http://brave:9223").rstrip("/")
WA_BRIDGE_URL = os.environ.get("WA_BRIDGE_URL", "http://whatsapp-bridge:8080").rstrip("/")
SEARXNG_URL = os.environ.get("SEARXNG_URL", "http://searxng:8080").rstrip("/")
VOICE_BRIDGE_URL = os.environ.get("VOICE_BRIDGE_URL", "http://voice-bridge:8090").rstrip("/")
MOBILE_API_TOKEN = os.environ.get("MOBILE_API_TOKEN", "").strip()
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_SCRIPT_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_WS_RE = re.compile(r"\s+")

TOOL_DEFS = [
    {
        "type": "function",
        "function": {
            "name": "search_wiki",
            "description": "Search the user's personal knowledge-wiki using local hybrid RAG (SQLite FTS5 + TF-IDF).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "top_k": {"type": "integer", "default": 6},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_wiki_page",
            "description": "Read a markdown page inside knowledge-wiki by relative path (e.g. wiki/syntheses/urgent-action-items.md).",
            "parameters": {
                "type": "object",
                "properties": {"rel_path": {"type": "string"}},
                "required": ["rel_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_wiki_note",
            "description": "Append a concise note to knowledge-wiki log.md or urgent-action-items.md.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "target": {"type": "string", "enum": ["log", "urgent"], "default": "log"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ha_get_state",
            "description": "Get live state and key attributes of Home Assistant entities matching a name/keyword (e.g. stufa, luce, clima, piscina, meteo).",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ha_call_service",
            "description": "Call a Home Assistant service (e.g. light.turn_on, climate.set_temperature, script.annuncio_casa).",
            "parameters": {
                "type": "object",
                "properties": {
                    "domain": {"type": "string"},
                    "service": {"type": "string"},
                    "entity_id": {"type": "string"},
                    "data": {"type": "object"},
                },
                "required": ["domain", "service"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gmail_search",
            "description": "Search Gmail threads using standard Gmail query syntax (e.g. newer_than:7d, from:raiffeisen, is:unread).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "max_results": {"type": "integer", "default": 6},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gmail_read_thread",
            "description": "Read a Gmail thread by thread_id.",
            "parameters": {
                "type": "object",
                "properties": {"thread_id": {"type": "string"}},
                "required": ["thread_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calendar_list_events",
            "description": "List upcoming Google Calendar events from the user's primary calendar.",
            "parameters": {
                "type": "object",
                "properties": {"days_ahead": {"type": "integer", "default": 14}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "drive_search",
            "description": "Search files in Google Drive by name or full text.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "max_results": {"type": "integer", "default": 8},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "whatsapp_search_chats",
            "description": "Search WhatsApp chats (read-only SQLite) by contact or group name.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "whatsapp_read_messages",
            "description": "Read recent WhatsApp messages from a chat_jid (read-only SQLite).",
            "parameters": {
                "type": "object",
                "properties": {
                    "chat_jid": {"type": "string"},
                    "limit": {"type": "integer", "default": 30},
                },
                "required": ["chat_jid"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "whatsapp_send_message",
            "description": "Send a WhatsApp text message via whatsapp-bridge (gated by WA_ENABLE_SEND, WA_TRUSTED_JIDS whitelist, and rate limit). Only call when explicitly requested by the user.",
            "parameters": {
                "type": "object",
                "properties": {
                    "recipient": {"type": "string", "description": "WhatsApp JID (e.g. 15551234567@s.whatsapp.net or ...@g.us)"},
                    "message": {"type": "string"},
                },
                "required": ["recipient", "message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ibkr_list_tools",
            "description": "List available read-only Interactive Brokers (IBKR) MCP tools.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ibkr_call",
            "description": "Call a read-only Interactive Brokers (IBKR) MCP tool by name with JSON arguments.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tool_name": {"type": "string"},
                    "arguments": {"type": "object"},
                },
                "required": ["tool_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "brave_status",
            "description": "Check Brave browser container status via brave-ctl (on-demand CDP browser).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "brave_list_tabs",
            "description": "List open tabs in the Brave browser via CDP HTTP endpoint (/json/list).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "brave_open_url",
            "description": "Start Brave on-demand if stopped and open a URL in a new tab via CDP (/json/new).",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the live web using self-hosted SearXNG (JSON results: title, url, snippet, engine). Zero API keys.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "max_results": {"type": "integer", "default": 6},
                    "language": {"type": "string", "default": "it"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": "Fetch and extract readable plain text from a public HTTP/HTTPS web page (SSRF-safe: blocks private/local IPs).",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "max_chars": {"type": "integer", "default": 4500},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "make_phone_call",
            "description": "Place an outbound AI voice call via SIP through voice-bridge + Gemini Live. Only call when explicitly requested by the user.",
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "Destination phone number in E.164 format (e.g. +15551234567)"},
                    "purpose": {"type": "string", "description": "Goal/instructions for the call"},
                },
                "required": ["to", "purpose"],
            },
        },
    },
]


def _ha_req(path: str, method: str = "GET", body: dict | None = None) -> dict | list:
    if not HA_URL or not HA_TOKEN:
        return {"error": "HA_URL or HA_TOKEN not configured"}
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{HA_URL}{path}",
        data=data,
        headers={"Authorization": f"Bearer {HA_TOKEN}", "Content-Type": "application/json"},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        return json.loads(resp.read().decode("utf-8"))


_IBKR_CLIENT = None


def _get_ibkr_client():
    global _IBKR_CLIENT
    if SCRIPTS_DIR not in sys.path:
        sys.path.insert(0, SCRIPTS_DIR)
    import ibkr_mcp_bridge as ibkr  # noqa: E402

    if _IBKR_CLIENT is None:
        client = ibkr.IbkrMcpClient(ibkr._default_token_path())
        client.post_rpc({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "paperstreet-marla", "version": "1.0"},
            },
        })
        client.post_rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})
        _IBKR_CLIENT = client
    return _IBKR_CLIENT, ibkr


def _ibkr_rpc(msg_obj: dict):
    global _IBKR_CLIENT
    client, ibkr = _get_ibkr_client()
    try:
        replies = client.post_rpc(msg_obj)
    except Exception:
        _IBKR_CLIENT = None
        client, ibkr = _get_ibkr_client()
        replies = client.post_rpc(msg_obj)
    if isinstance(replies, list):
        for item in replies:
            ibkr._filter_read_only_reply(item)
    return replies


def execute_tool(name: str, args: dict) -> str:
    try:
        if name == "search_wiki":
            q = str(args.get("query") or "")
            top = max(1, min(10, int(args.get("top_k") or 6)))
            proc = subprocess.run(
                ["python3", os.path.join(SCRIPTS_DIR, "wiki_rag.py"), "--search", q, "--top", str(top)],
                capture_output=True, text=True, timeout=10,
            )
            return proc.stdout[:5000] if proc.returncode == 0 else json.dumps({"error": proc.stderr[:300]})

        if name == "read_wiki_page":
            p = wiki.safe_write_path(pathlib.Path(WIKI_DIR), str(args.get("rel_path") or ""))
            if not p or not p.is_file():
                return json.dumps({"error": "File not found or path rejected"})
            return p.read_text(encoding="utf-8", errors="ignore")[:6000]

        if name == "write_wiki_note":
            root = pathlib.Path(WIKI_DIR)
            text = str(args.get("text") or "").strip()
            if not text:
                return json.dumps({"error": "Empty text"})
            if args.get("target") == "urgent":
                p = wiki.safe_write_path(root, "wiki/syntheses/urgent-action-items.md")
                if not p:
                    return json.dumps({"error": "Invalid path"})
                wiki.append_unique_bullet(p, "Nota Marla", "Urgent Action Items", [text], [], source_tag="marla-local")
                return json.dumps({"ok": True, "file": "wiki/syntheses/urgent-action-items.md"})
            wiki.append_log_line(root, "marla-local", text)
            return json.dumps({"ok": True, "file": "log.md"})

        if name == "ha_get_state":
            q = str(args.get("query") or "").strip().lower()
            states = _ha_req("/api/states")
            if isinstance(states, dict) and states.get("error"):
                return json.dumps(states)
            matches = []
            for st in states:
                eid = str(st.get("entity_id") or "")
                fn = str((st.get("attributes") or {}).get("friendly_name") or "")
                if q in eid.lower() or q in fn.lower():
                    attrs = st.get("attributes") or {}
                    matches.append({
                        "entity_id": eid,
                        "friendly_name": fn,
                        "state": st.get("state"),
                        "unit": attrs.get("unit_of_measurement"),
                        "temperature": attrs.get("temperature"),
                        "current_temperature": attrs.get("current_temperature"),
                    })
                    if len(matches) >= 12:
                        break
            return json.dumps({"count": len(matches), "entities": matches}, ensure_ascii=False)

        if name == "ha_call_service":
            dom = str(args.get("domain") or "").strip()
            svc = str(args.get("service") or "").strip()
            payload = dict(args.get("data") or {})
            if args.get("entity_id"):
                payload["entity_id"] = args["entity_id"]
            res = _ha_req(f"/api/services/{urllib.parse.quote(dom)}/{urllib.parse.quote(svc)}", method="POST", body=payload)
            return json.dumps({"ok": True, "result_count": len(res) if isinstance(res, list) else 1})

        if name == "gmail_search":
            tok = google_api.get_access_token()
            if not tok:
                return json.dumps({"error": "Google OAuth token unavailable"})
            q = urllib.parse.quote(str(args.get("query") or "newer_than:7d"))
            mx = max(1, min(12, int(args.get("max_results") or 6)))
            url = f"https://gmail.googleapis.com/gmail/v1/users/me/threads?maxResults={mx}&q={q}"
            data = google_api._api_get_json(tok, url)
            out = []
            for th in (data.get("threads") or [])[:mx]:
                tid = th.get("id")
                td = google_api.fetch_gmail_thread(tok, tid, max_chars=400)
                out.append({"thread_id": tid, "subject": td["subject"], "from": td["from"], "date": td["date"], "snippet": td["body"][:260]})
            return json.dumps({"threads": out}, ensure_ascii=False)

        if name == "gmail_read_thread":
            tok = google_api.get_access_token()
            if not tok:
                return json.dumps({"error": "Google OAuth token unavailable"})
            td = google_api.fetch_gmail_thread(tok, str(args.get("thread_id") or ""), max_chars=3500)
            return json.dumps(td, ensure_ascii=False)

        if name == "calendar_list_events":
            tok = google_api.get_access_token()
            if not tok:
                return json.dumps({"error": "Google OAuth token unavailable"})
            days = max(1, min(60, int(args.get("days_ahead") or 14)))
            now = datetime.datetime.now(datetime.timezone.utc)
            t_min = urllib.parse.quote(now.isoformat().replace("+00:00", "Z"))
            t_max = urllib.parse.quote((now + datetime.timedelta(days=days)).isoformat().replace("+00:00", "Z"))
            url = f"https://www.googleapis.com/calendar/v3/calendars/primary/events?singleEvents=true&orderBy=startTime&maxResults=25&timeMin={t_min}&timeMax={t_max}"
            data = google_api._api_get_json(tok, url)
            events = [
                {
                    "summary": e.get("summary"),
                    "start": (e.get("start") or {}).get("dateTime") or (e.get("start") or {}).get("date"),
                    "end": (e.get("end") or {}).get("dateTime") or (e.get("end") or {}).get("date"),
                    "location": e.get("location"),
                }
                for e in (data.get("items") or [])
            ]
            return json.dumps({"events": events}, ensure_ascii=False)

        if name == "drive_search":
            tok = google_api.get_access_token()
            if not tok:
                return json.dumps({"error": "Google OAuth token unavailable"})
            raw_q = str(args.get("query") or "").replace("'", "\\'")
            mx = max(1, min(15, int(args.get("max_results") or 8)))
            q = urllib.parse.quote(f"name contains '{raw_q}' and trashed = false")
            url = f"https://www.googleapis.com/drive/v3/files?pageSize={mx}&q={q}&fields=files(id,name,mimeType,modifiedTime)"
            data = google_api._api_get_json(tok, url)
            return json.dumps({"files": data.get("files") or []}, ensure_ascii=False)

        if name == "whatsapp_search_chats":
            q = f"%{str(args.get('query') or '').strip()}%"
            db = whatsapp_db.DEFAULT_WA_DB
            if not os.path.isfile(db):
                return json.dumps({"error": "WhatsApp DB unavailable"})
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                rows = conn.execute(
                    "SELECT jid, name, last_message_time FROM chats WHERE name LIKE ? OR jid LIKE ? ORDER BY last_message_time DESC LIMIT 12",
                    (q, q),
                ).fetchall()
            finally:
                conn.close()
            return json.dumps({"chats": [{"jid": r[0], "name": r[1], "last_message_time": r[2]} for r in rows]}, ensure_ascii=False)

        if name == "whatsapp_read_messages":
            jid = str(args.get("chat_jid") or "")
            lim = max(1, min(80, int(args.get("limit") or 30)))
            return json.dumps({"messages": whatsapp_db.fetch_chat_messages(jid, limit=lim)}, ensure_ascii=False)

        if name == "whatsapp_send_message":
            recipient = str(args.get("recipient") or "").strip()
            msg_txt = str(args.get("message") or "").strip()
            if not recipient or not msg_txt:
                return json.dumps({"error": "recipient and message are required"})
            payload = json.dumps({"recipient": recipient, "message": msg_txt}).encode("utf-8")
            req = urllib.request.Request(
                f"{WA_BRIDGE_URL}/api/send",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return resp.read().decode("utf-8", errors="ignore")[:1000]
            except urllib.error.HTTPError as exc:
                return json.dumps({"ok": False, "status": exc.code, "error": exc.read().decode("utf-8", errors="replace")[:300]})

        if name == "ibkr_list_tools":
            rep = _ibkr_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            slim = [
                {"name": t.get("name"), "description": str(t.get("description") or "")[:120]}
                for item in (rep if isinstance(rep, list) else [])
                for t in ((item.get("result") or {}).get("tools") or [])
            ]
            return json.dumps({"count": len(slim), "tools": slim}, ensure_ascii=False)

        if name == "ibkr_call":
            tname = str(args.get("tool_name") or "").strip()
            targs = dict(args.get("arguments") or {})
            if SCRIPTS_DIR not in sys.path:
                sys.path.insert(0, SCRIPTS_DIR)
            import ibkr_mcp_bridge as ibkr  # noqa: E402
            if ibkr.READ_ONLY and ibkr._is_mutating_tool(tname):
                return json.dumps({"error": f"Blocked mutating IBKR tool in read-only mode: {tname}"})
            rep = _ibkr_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tname, "arguments": targs}})
            return json.dumps(rep, ensure_ascii=False)[:5000]

        if name == "brave_status":
            with urllib.request.urlopen(f"{BRAVE_CTL_URL}/status", timeout=6) as resp:
                return resp.read().decode("utf-8", errors="ignore")[:2000]

        if name == "brave_list_tabs":
            with urllib.request.urlopen(f"{BRAVE_CDP_URL}/json/list", timeout=6) as resp:
                tabs = json.loads(resp.read().decode("utf-8"))
            slim = [{"id": t.get("id"), "title": t.get("title"), "url": t.get("url"), "type": t.get("type")} for t in tabs[:15]]
            return json.dumps({"tabs": slim}, ensure_ascii=False)

        if name == "brave_open_url":
            target_url = str(args.get("url") or "").strip()
            if not target_url.startswith(("http://", "https://")):
                return json.dumps({"error": "Only http:// and https:// URLs are allowed"})
            # Ensure Brave is running via brave-ctl
            try:
                req = urllib.request.Request(f"{BRAVE_CTL_URL}/start", method="POST", data=b"{}")
                with urllib.request.urlopen(req, timeout=25) as resp:
                    resp.read()
            except Exception:
                pass
            enc = urllib.parse.quote(target_url, safe=":/?&=%#-_.")
            req = urllib.request.Request(f"{BRAVE_CDP_URL}/json/new?{enc}", method="PUT")
            with urllib.request.urlopen(req, timeout=10) as resp:
                tab = json.loads(resp.read().decode("utf-8"))
            return json.dumps({"ok": True, "id": tab.get("id"), "url": tab.get("url") or target_url})

        if name == "web_search":
            q = str(args.get("query") or "").strip()
            if not q:
                return json.dumps({"error": "query is required"})
            mx = max(1, min(12, int(args.get("max_results") or 6)))
            lang = str(args.get("language") or "it").strip() or "it"
            params = urllib.parse.urlencode({"q": q, "format": "json", "language": lang})
            url = f"{SEARXNG_URL}/search?{params}"
            req = urllib.request.Request(url, headers={"User-Agent": "PaperStreetAI/1.0"})
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            results = [
                {
                    "title": str(r.get("title") or "").strip(),
                    "url": str(r.get("url") or "").strip(),
                    "snippet": str(r.get("content") or "").strip()[:320],
                    "engine": r.get("engine"),
                }
                for r in (data.get("results") or [])[:mx]
            ]
            return json.dumps({"query": q, "count": len(results), "results": results}, ensure_ascii=False)

        if name == "web_fetch":
            target_url = str(args.get("url") or "").strip()
            parsed = urllib.parse.urlparse(target_url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                return json.dumps({"error": "Only valid http:// and https:// URLs are allowed"})
            # SSRF guard: reject loopback, private, link-local, multicast, reserved IPs
            try:
                infos = socket.getaddrinfo(parsed.hostname, None)
                for info in infos:
                    ip = ipaddress.ip_address(info[4][0])
                    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
                        return json.dumps({"error": f"Blocked non-public destination IP for {parsed.hostname}"})
            except socket.gaierror:
                return json.dumps({"error": f"Could not resolve host: {parsed.hostname}"})
            mx = max(500, min(12000, int(args.get("max_chars") or 4500)))
            req = urllib.request.Request(target_url, headers={"User-Agent": "Mozilla/5.0 PaperStreetAI/1.0"})
            with urllib.request.urlopen(req, timeout=12) as resp:
                raw = resp.read(250_000).decode("utf-8", errors="ignore")
            clean = _HTML_SCRIPT_RE.sub(" ", raw)
            clean = _HTML_TAG_RE.sub(" ", clean)
            clean = _WS_RE.sub(" ", clean).strip()[:mx]
            return json.dumps({"url": target_url, "length": len(clean), "text": clean}, ensure_ascii=False)

        if name == "make_phone_call":
            to_num = str(args.get("to") or "").strip()
            purpose = str(args.get("purpose") or "").strip()
            if not to_num or not purpose:
                return json.dumps({"error": "to and purpose are required"})
            tok = MOBILE_API_TOKEN
            if not tok:
                return json.dumps({"error": "MOBILE_API_TOKEN not configured"})
            payload = json.dumps({"to": to_num, "purpose": purpose}).encode("utf-8")
            req = urllib.request.Request(
                f"{VOICE_BRIDGE_URL}/internal/outbound",
                data=payload,
                headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.read().decode("utf-8", errors="ignore")[:1000]

        return json.dumps({"error": f"Unknown tool: {name}"})
    except Exception as exc:
        return json.dumps({"error": str(exc)[:300]})


def run_local_agent(
    prompt: str,
    *,
    system: str,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    history: list[dict] | None = None,
    max_steps: int = 6,
    timeout: int = 90,
) -> dict:
    """OpenAI-compatible tool-calling loop against local LLM server."""
    url = f"{(base_url or STRATA_URL).rstrip('/')}/chat/completions"
    key = (api_key if api_key is not None else STRATA_KEY).strip() or "local"
    mdl = (model or "inkling-2-mini-gsq-rco-iq3_s").strip()
    messages: list[dict] = [{"role": "system", "content": system}]
    if history:
        for h in history:
            role = str(h.get("role") or "")
            content = str(h.get("content") or h.get("text") or "").strip()
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content[:2000]})
    messages.append({"role": "user", "content": prompt})
    used_tools: list[str] = []

    for _ in range(max_steps):
        payload = json.dumps({
            "model": mdl,
            "messages": messages,
            "tools": TOOL_DEFS,
            "tool_choice": "auto",
            "temperature": 0.2,
            "max_tokens": 1024,
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            return {"ok": False, "text": "", "runner": "strata", "model": mdl, "tools_used": used_tools, "error": str(exc)[:260]}

        msg = (data.get("choices") or [{}])[0].get("message") or {}
        tcalls = msg.get("tool_calls") or []
        if not tcalls:
            return {
                "ok": True,
                "text": (msg.get("content") or "").strip(),
                "runner": "strata",
                "model": data.get("model") or mdl,
                "tools_used": used_tools,
                "error": None,
            }

        messages.append({
            "role": "assistant",
            "content": msg.get("content") or "",
            "tool_calls": tcalls,
        })
        for tc in tcalls[:6]:
            fn = tc.get("function") or {}
            fname = str(fn.get("name") or "")
            try:
                fargs = json.loads(fn.get("arguments") or "{}")
            except Exception:
                fargs = {}
            used_tools.append(fname)
            out = execute_tool(fname, fargs if isinstance(fargs, dict) else {})
            messages.append({
                "role": "tool",
                "tool_call_id": str(tc.get("id") or ""),
                "name": fname,
                "content": out[:5500],
            })

    return {
        "ok": True,
        "text": "Ho completato le chiamate ai tool richiesti ma il limite di passaggi è stato raggiunto; prova a restringere la domanda.",
        "runner": "strata",
        "model": mdl,
        "tools_used": used_tools,
        "error": None,
    }
