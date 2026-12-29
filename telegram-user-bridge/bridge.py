#!/usr/bin/env python3
"""DM-Only Bidirectional Telegram User Bridge (MTProto via Telethon) for paperstreet-ai.

Architecture mirrors whatsapp-bridge (strict separation of concerns):
  - Owns /app/store (session.session, messages.db, media/) RW exclusively.
  - All paperstreet-* agent containers mount /app/store strictly :ro at kernel level.
  - STRICT DM-ONLY: indexes ONLY private human User chats (skips groups, supergroups,
    channels, bots, deleted accounts, and Telegram service notices 777000/42777).
  - Internal-only HTTP API (0.0.0.0:8085 on paperstreet-net, ZERO host ports):
      GET  /api/health
      POST /api/send     (gated by TG_USER_ENABLE_SEND, whitelist or /ai anchor,
                          hourly rate limit, mandatory AI prefix, audit log)
      POST /api/download (downloads attachment for chat_id + message_id)
      POST /api/backfill (throttled FloodWait-safe DM history sync)

One-time interactive login:
  python3 /app/bridge.py --login
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import hashlib
import hmac
import os
import re
import sqlite3
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any

from aiohttp import web
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.tl.types import (
    DocumentAttributeFilename,
    MessageMediaDocument,
    MessageMediaPhoto,
    User,
)

STORE_DIR = Path(os.environ.get("TG_USER_STORE_DIR", "/app/store"))
MEDIA_DIR = STORE_DIR / "media"
DB_PATH = STORE_DIR / "messages.db"
SESSION_DIR = Path(os.environ.get("TG_USER_SESSION_DIR") or STORE_DIR)
SESSION_PATH = SESSION_DIR / "session"
LOG_DIR = Path(os.environ.get("TG_USER_LOG_DIR", "/app/logs"))
AUDIT_LOG = LOG_DIR / "telegram-user-sent-audit.log"

API_ID = int(os.environ.get("TG_API_ID", "0") or "0")
API_HASH = os.environ.get("TG_API_HASH", "").strip()
API_BIND = os.environ.get("TG_USER_API_BIND", "0.0.0.0")
API_PORT = int(os.environ.get("TG_USER_API_PORT", "8085"))

ENABLE_SEND = os.environ.get("TG_USER_ENABLE_SEND", "false").lower() == "true"
TRUSTED_PEERS_RAW = os.environ.get("TG_USER_TRUSTED_PEERS", "")
MAX_SENDS_PER_HOUR = int(os.environ.get("TG_USER_MAX_SENDS_PER_HOUR", "10"))
BACKFILL_LIMIT = int(os.environ.get("TG_USER_BACKFILL_LIMIT", "50"))
SEND_CONFIRM_SECRET = os.environ.get("SEND_CONFIRM_SECRET", "").strip()
SEND_CONFIRM_TTL_MINUTES = max(1, min(120, int(os.environ.get("SEND_CONFIRM_TTL_MINUTES", "10") or "10")))
AI_ANCHOR_WINDOW_MINUTES = max(1, min(240, int(os.environ.get("AI_ANCHOR_WINDOW_MINUTES", "30") or "30")))
AI_PREFIX = os.environ.get("TG_USER_AI_PREFIX", "🤖 [AI Assistant]:").strip()
LEGACY_PREFIXES = (
    "🤖 [AI Assistant]:",
    "[AI Assistant]:",
)
SERVICE_USER_IDS = {777000, 42777}

_SEND_TIMESTAMPS: deque[float] = deque()
_USED_CONFIRM_NONCES: dict[str, int] = {}
_CLIENT: TelegramClient | None = None
_AUTH_OK = False


def ensure_ai_prefix(message: str) -> tuple[str, bool]:
    """Idempotently enforce the mandatory AI assistant disclaimer prefix."""
    trimmed = (message or "").strip()
    if not trimmed:
        return AI_PREFIX, True
    if trimmed.startswith(AI_PREFIX):
        return trimmed, False
    for legacy in LEGACY_PREFIXES:
        if trimmed.startswith(legacy):
            rest = trimmed[len(legacy):].strip()
            return (f"{AI_PREFIX} {rest}" if rest else AI_PREFIX), True
    return f"{AI_PREFIX} {trimmed}", True


def _parse_trusted_peers() -> set[str]:
    out: set[str] = set()
    for raw in TRUSTED_PEERS_RAW.split(","):
        tok = raw.strip().lower().lstrip("@+")
        if tok:
            out.add(tok)
    return out


def _init_db() -> sqlite3.Connection:
    STORE_DIR.mkdir(parents=True, exist_ok=True)
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS chats (
            chat_id TEXT PRIMARY KEY,
            name TEXT,
            username TEXT,
            phone TEXT,
            is_archived INTEGER DEFAULT 0,
            last_message_time TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER NOT NULL,
            chat_id TEXT NOT NULL,
            sender_id TEXT,
            sender_name TEXT,
            content TEXT,
            timestamp TEXT,
            is_from_me INTEGER DEFAULT 0,
            media_type TEXT DEFAULT '',
            filename TEXT DEFAULT '',
            quoted_id INTEGER DEFAULT 0,
            PRIMARY KEY (chat_id, id)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tg_msg_ts ON messages(timestamp)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tg_msg_chat_ts ON messages(chat_id, timestamp)")
    conn.commit()
    return conn


def _user_display_name(u: User) -> str:
    parts = [p for p in (getattr(u, "first_name", None), getattr(u, "last_name", None)) if p]
    if parts:
        return " ".join(parts).strip()
    if getattr(u, "username", None):
        return f"@{u.username}"
    return str(u.id)


def _is_valid_human_dm(entity: Any) -> bool:
    if not isinstance(entity, User):
        return False
    if getattr(entity, "bot", False) or getattr(entity, "deleted", False):
        return False
    if int(entity.id) in SERVICE_USER_IDS:
        return False
    return True


def _extract_media_info(msg: Any) -> tuple[str, str]:
    media = getattr(msg, "media", None)
    if isinstance(media, MessageMediaPhoto):
        return "image", f"photo_{msg.id}.jpg"
    if isinstance(media, MessageMediaDocument) and getattr(media, "document", None):
        doc = media.document
        mime = (getattr(doc, "mime_type", "") or "").lower()
        fname = ""
        for attr in getattr(doc, "attributes", []) or []:
            if isinstance(attr, DocumentAttributeFilename):
                fname = attr.file_name or ""
                break
        if mime.startswith("audio/") or "ogg" in mime or "opus" in mime:
            return "audio", fname or f"voice_{msg.id}.ogg"
        if mime.startswith("image/"):
            return "image", fname or f"image_{msg.id}"
        if mime.startswith("video/"):
            return "video", fname or f"video_{msg.id}.mp4"
        return "document", fname or f"doc_{msg.id}"
    return "", ""


def _fmt_ts(dt: datetime.datetime | None) -> str:
    if not dt:
        dt = datetime.datetime.now(datetime.timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone().isoformat(sep=" ", timespec="seconds")


def _upsert_chat(conn: sqlite3.Connection, u: User, is_archived: int, last_ts: str | None = None) -> None:
    cid = str(u.id)
    name = _user_display_name(u)
    uname = (getattr(u, "username", None) or "").strip()
    phone = (getattr(u, "phone", None) or "").strip()
    conn.execute(
        """
        INSERT INTO chats (chat_id, name, username, phone, is_archived, last_message_time)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET
            name = excluded.name,
            username = excluded.username,
            phone = excluded.phone,
            is_archived = excluded.is_archived,
            last_message_time = COALESCE(
                CASE WHEN excluded.last_message_time > COALESCE(chats.last_message_time, '')
                     THEN excluded.last_message_time ELSE chats.last_message_time END,
                excluded.last_message_time
            )
        """,
        (cid, name, uname, phone, int(is_archived), last_ts or ""),
    )


def _upsert_message(conn: sqlite3.Connection, chat_user: User, msg: Any, me_id: int) -> None:
    cid = str(chat_user.id)
    ts = _fmt_ts(getattr(msg, "date", None))
    is_from_me = 1 if bool(getattr(msg, "out", False)) else 0
    sender_id = str(me_id if is_from_me else chat_user.id)
    sender_name = "Me" if is_from_me else _user_display_name(chat_user)
    content = (getattr(msg, "message", None) or "").strip()
    media_type, filename = _extract_media_info(msg)
    quoted_id = int(getattr(getattr(msg, "reply_to", None), "reply_to_msg_id", 0) or 0)
    if not content and not media_type:
        return
    conn.execute(
        """
        INSERT INTO messages (id, chat_id, sender_id, sender_name, content, timestamp, is_from_me, media_type, filename, quoted_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(chat_id, id) DO UPDATE SET
            content = excluded.content,
            media_type = excluded.media_type,
            filename = excluded.filename
        """,
        (int(msg.id), cid, sender_id, sender_name, content, ts, is_from_me, media_type, filename, quoted_id),
    )
    conn.execute(
        """
        UPDATE chats SET last_message_time = ?
        WHERE chat_id = ? AND (last_message_time IS NULL OR last_message_time < ?)
        """,
        (ts, cid, ts),
    )


def _has_recent_ai_anchor(conn: sqlite3.Connection, chat_id: str, window_sec: int | None = None) -> bool:
    eff_window = window_sec if window_sec is not None else AI_ANCHOR_WINDOW_MINUTES * 60
    cutoff = datetime.datetime.now().astimezone() - datetime.timedelta(seconds=eff_window)
    cutoff_iso = cutoff.isoformat(sep=" ", timespec="seconds")
    row = conn.execute(
        """
        SELECT content FROM messages
        WHERE chat_id = ? AND is_from_me = 1 AND timestamp >= ?
          AND (lower(trim(content)) = '/ai' OR lower(trim(content)) LIKE '/ai %' OR lower(trim(content)) LIKE '/ai' || char(10) || '%')
        ORDER BY timestamp DESC LIMIT 1
        """,
        (chat_id, cutoff_iso),
    ).fetchone()
    return row is not None


def verify_confirm_token(channel: str, recipient: str, message: str, token: str) -> bool:
    """Verify single-use HMAC-SHA256 1-tap confirmation token bound to channel, recipient, and message."""
    if not SEND_CONFIRM_SECRET or not token:
        return False
    parts = token.strip().split(":")
    if len(parts) != 3:
        return False
    exp_s, nonce, sig_hex = parts
    if not re.fullmatch(r"\d+", exp_s) or not re.fullmatch(r"[0-9a-f]{16}", nonce) or not re.fullmatch(r"[0-9a-f]{64}", sig_hex):
        return False
    expires_ts = int(exp_s)
    now_ts = int(time.time())
    if now_ts > expires_ts or expires_ts > now_ts + SEND_CONFIRM_TTL_MINUTES * 60 + 60:
        return False
    expired_nonces = [k for k, exp in _USED_CONFIRM_NONCES.items() if exp < now_ts]
    for k in expired_nonces:
        _USED_CONFIRM_NONCES.pop(k, None)
    if nonce in _USED_CONFIRM_NONCES:
        return False
    msg_hash = hashlib.sha256((message or "").strip().encode("utf-8")).hexdigest()
    payload = f"{channel}|{recipient.strip()}|{msg_hash}|{nonce}|{expires_ts}"
    expected = hmac.new(SEND_CONFIRM_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig_hex):
        return False
    _USED_CONFIRM_NONCES[nonce] = expires_ts
    return True


def _check_rate_limit() -> bool:
    now = time.time()
    while _SEND_TIMESTAMPS and (now - _SEND_TIMESTAMPS[0]) > 3600:
        _SEND_TIMESTAMPS.popleft()
    if len(_SEND_TIMESTAMPS) >= MAX_SENDS_PER_HOUR:
        return False
    _SEND_TIMESTAMPS.append(now)
    return True


def _append_audit(recipient: str, message: str, prefix_added: bool, via: str = "trusted") -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        clean = message.replace("\n", " ")[:300]
        line = f"{datetime.datetime.now().astimezone().isoformat(timespec='seconds')} | via={via} | to={recipient} | prefix_added={prefix_added} | msg={clean}\n"
        with open(AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(line)
        os.chmod(AUDIT_LOG, 0o600)
    except Exception:
        pass


async def _backfill_dms(client: TelegramClient, conn: sqlite3.Connection, me_id: int, limit_per_dm: int) -> dict[str, int]:
    synced_chats = 0
    synced_msgs = 0
    async for dialog in client.iter_dialogs():
        entity = dialog.entity
        if not _is_valid_human_dm(entity):
            continue
        is_archived = 1 if getattr(dialog, "folder_id", 0) == 1 else 0
        last_ts = _fmt_ts(getattr(dialog, "date", None))
        _upsert_chat(conn, entity, is_archived, last_ts)
        synced_chats += 1
        if is_archived:
            continue
        try:
            async for msg in client.iter_messages(entity, limit=limit_per_dm):
                _upsert_message(conn, entity, msg, me_id)
                synced_msgs += 1
            conn.commit()
            await asyncio.sleep(0.15)
        except FloodWaitError as fw:
            wait_s = min(int(fw.seconds) + 2, 60)
            print(f"[tg-user-bridge] FloodWait {fw.seconds}s during backfill, sleeping {wait_s}s...", flush=True)
            await asyncio.sleep(wait_s)
        except Exception as exc:
            print(f"[tg-user-bridge] Backfill warn ({entity.id}): {exc}", file=sys.stderr, flush=True)
    conn.commit()
    return {"chats": synced_chats, "messages": synced_msgs}


async def _backfill_single_dm(
    client: TelegramClient,
    conn: sqlite3.Connection,
    me_id: int,
    chat_id: str,
    limit: int,
) -> dict[str, Any]:
    entity = await client.get_entity(int(str(chat_id).strip()))
    if not _is_valid_human_dm(entity):
        raise ValueError(f"Chat {chat_id} is not a private human DM")
    _upsert_chat(conn, entity, 0)
    synced_msgs = 0
    try:
        async for msg in client.iter_messages(entity, limit=limit):
            _upsert_message(conn, entity, msg, me_id)
            synced_msgs += 1
        conn.commit()
    except FloodWaitError as fw:
        wait_s = min(int(fw.seconds) + 2, 60)
        print(f"[tg-user-bridge] FloodWait {fw.seconds}s during single DM backfill, sleeping {wait_s}s...", flush=True)
        await asyncio.sleep(wait_s)
        conn.commit()
    return {
        "chat_id": str(entity.id),
        "name": _user_display_name(entity),
        "messages": synced_msgs,
    }


async def _run_daemon() -> None:
    global _CLIENT, _AUTH_OK
    conn = _init_db()
    trusted_peers = _parse_trusted_peers()

    async def handle_health(_request: web.Request) -> web.Response:
        c_cnt = conn.execute("SELECT count(*) FROM chats").fetchone()[0]
        m_cnt = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
        return web.json_response(
            {
                "ok": True,
                "authenticated": _AUTH_OK,
                "dm_chats": c_cnt,
                "messages": m_cnt,
                "send_enabled": ENABLE_SEND,
                "trusted_peers_count": len(trusted_peers),
                "confirm_enabled": bool(SEND_CONFIRM_SECRET),
                "confirm_ttl_minutes": SEND_CONFIRM_TTL_MINUTES,
                "ai_anchor_window_minutes": AI_ANCHOR_WINDOW_MINUTES,
            }
        )

    async def handle_send(request: web.Request) -> web.Response:
        if not ENABLE_SEND:
            return web.json_response({"ok": False, "error": "Sending disabled (TG_USER_ENABLE_SEND=false)"}, status=403)
        if not _AUTH_OK or _CLIENT is None:
            return web.json_response({"ok": False, "error": "Telegram user bridge not authenticated"}, status=503)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

        raw_recipient = str(data.get("recipient") or "").strip()
        raw_msg = str(data.get("message") or "").strip()
        reply_to = data.get("reply_to")
        if not raw_recipient or not raw_msg:
            return web.json_response({"ok": False, "error": "recipient and message required"}, status=400)

        try:
            target_key: Any = int(raw_recipient) if re.fullmatch(r"-?\d+", raw_recipient) else raw_recipient
            entity = await _CLIENT.get_entity(target_key)
        except Exception as exc:
            return web.json_response({"ok": False, "error": f"Recipient resolution failed: {exc}"}, status=404)

        if not _is_valid_human_dm(entity):
            return web.json_response({"ok": False, "error": "Blocked: DM-only policy (groups/channels/bots forbidden)"}, status=403)

        cid = str(entity.id)
        cand_tokens = {
            cid.lower(),
            (getattr(entity, "username", None) or "").lower().lstrip("@"),
            (getattr(entity, "phone", None) or "").lower().lstrip("+"),
        }
        cand_tokens.discard("")
        is_trusted = bool(cand_tokens & trusted_peers)
        has_anchor = _has_recent_ai_anchor(conn, cid)
        confirm_token = str(data.get("confirm_token") or "").strip()
        has_confirm = bool(confirm_token) and verify_confirm_token("telegram", raw_recipient, raw_msg, confirm_token)
        if not is_trusted and not has_anchor and not has_confirm:
            return web.json_response(
                {"ok": False, "error": f"Recipient {cid} not in TG_USER_TRUSTED_PEERS and no recent /ai anchor"},
                status=403,
            )
        auth_via = "confirm" if has_confirm else ("trusted" if is_trusted else "ai_anchor")

        if not _check_rate_limit():
            return web.json_response({"ok": False, "error": f"Rate limit exceeded ({MAX_SENDS_PER_HOUR}/hour)"}, status=429)

        final_msg, prefix_added = ensure_ai_prefix(raw_msg)
        try:
            sent = await _CLIENT.send_message(entity, final_msg, reply_to=int(reply_to) if reply_to else None)
            me = await _CLIENT.get_me()
            _upsert_chat(conn, entity, 0, _fmt_ts(getattr(sent, "date", None)))
            _upsert_message(conn, entity, sent, int(me.id))
            conn.commit()
            _append_audit(f"{cid} ({_user_display_name(entity)})", final_msg, prefix_added, via=auth_via)
            return web.json_response({"ok": True, "chat_id": cid, "message_id": int(sent.id), "prefix_added": prefix_added, "via": auth_via})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def handle_download(request: web.Request) -> web.Response:
        if not _AUTH_OK or _CLIENT is None:
            return web.json_response({"ok": False, "error": "Not authenticated"}, status=503)
        try:
            data = await request.json()
            chat_id = int(str(data.get("chat_id") or "").strip())
            msg_id = int(str(data.get("message_id") or "").strip())
        except Exception:
            return web.json_response({"ok": False, "error": "chat_id and message_id integers required"}, status=400)

        try:
            entity = await _CLIENT.get_entity(chat_id)
            if not _is_valid_human_dm(entity):
                return web.json_response({"ok": False, "error": "DM-only policy"}, status=403)
            msg = await _CLIENT.get_messages(entity, ids=msg_id)
            if not msg or not getattr(msg, "media", None):
                return web.json_response({"ok": False, "error": "No media in message"}, status=404)
            _, fname = _extract_media_info(msg)
            safe_fname = re.sub(r"[^A-Za-z0-9._-]+", "_", fname or f"media_{msg_id}")
            dest = MEDIA_DIR / f"{chat_id}_{msg_id}_{safe_fname}"
            if not dest.is_file():
                saved = await _CLIENT.download_media(msg, file=str(dest))
                if not saved:
                    return web.json_response({"ok": False, "error": "Download returned empty"}, status=500)
                dest = Path(saved)
            rel = dest.relative_to(STORE_DIR)
            return web.json_response(
                {
                    "ok": True,
                    "local_path": str(dest),
                    "agent_path": f"/home/paperstreet/tg-user-store/{rel.as_posix()}",
                }
            )
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def handle_backfill(request: web.Request) -> web.Response:
        if not _AUTH_OK or _CLIENT is None:
            return web.json_response({"ok": False, "error": "Not authenticated"}, status=503)
        try:
            data = await request.json()
        except Exception:
            data = {}
        me = await _CLIENT.get_me()
        chat_id = str(data.get("chat_id") or "").strip()
        if chat_id:
            try:
                lim = max(1, min(1000, int(data.get("limit", 500))))
                res = await _backfill_single_dm(_CLIENT, conn, int(me.id), chat_id, lim)
                return web.json_response({"ok": True, **res})
            except Exception as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=400)
        try:
            lim = max(1, min(500, int(data.get("limit", BACKFILL_LIMIT))))
        except Exception:
            lim = BACKFILL_LIMIT
        res = await _backfill_dms(_CLIENT, conn, int(me.id), lim)
        return web.json_response({"ok": True, **res})

    app = web.Application()
    app.router.add_get("/api/health", handle_health)
    app.router.add_post("/api/send", handle_send)
    app.router.add_post("/api/download", handle_download)
    app.router.add_post("/api/backfill", handle_backfill)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, API_BIND, API_PORT)
    await site.start()
    print(f"[tg-user-bridge] Internal HTTP API listening on http://{API_BIND}:{API_PORT} (send={ENABLE_SEND})", flush=True)

    if not API_ID or not API_HASH:
        print("[tg-user-bridge] TG_API_ID/TG_API_HASH not set — waiting in standby (run scripts/setup-tg-user-auth.sh)", flush=True)
        while True:
            await asyncio.sleep(3600)

    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(SESSION_PATH), API_ID, API_HASH)
    await client.connect()
    if not await client.is_user_authorized():
        print("[tg-user-bridge] Not authorized yet — run scripts/setup-tg-user-auth.sh to complete 1-time MTProto login", flush=True)
        while True:
            await asyncio.sleep(3600)

    _CLIENT = client
    _AUTH_OK = True
    me = await client.get_me()
    me_id = int(me.id)
    print(f"[tg-user-bridge] Authorized as {_user_display_name(me)} (id={me_id}) — DM-only mode active", flush=True)

    @client.on(events.NewMessage)
    async def on_new_message(event: events.NewMessage.Event) -> None:
        if not event.is_private:
            return
        try:
            chat = await event.get_chat()
            if not _is_valid_human_dm(chat):
                return
            _upsert_chat(conn, chat, 0, _fmt_ts(getattr(event.message, "date", None)))
            _upsert_message(conn, chat, event.message, me_id)
            conn.commit()
        except Exception as exc:
            print(f"[tg-user-bridge] on_new_message warn: {exc}", file=sys.stderr, flush=True)

    @client.on(events.MessageEdited)
    async def on_edited_message(event: events.MessageEdited.Event) -> None:
        if not event.is_private:
            return
        try:
            chat = await event.get_chat()
            if not _is_valid_human_dm(chat):
                return
            _upsert_message(conn, chat, event.message, me_id)
            conn.commit()
        except Exception as exc:
            print(f"[tg-user-bridge] on_edited_message warn: {exc}", file=sys.stderr, flush=True)

    async def _initial_sync() -> None:
        res = await _backfill_dms(client, conn, me_id, BACKFILL_LIMIT)
        print(f"[tg-user-bridge] Initial DM backfill complete: {res}", flush=True)

    asyncio.create_task(_initial_sync())
    await client.run_until_disconnected()


async def _run_interactive_login() -> int:
    if not API_ID or not API_HASH:
        print("ERROR: Set TG_API_ID and TG_API_HASH in .env first (get them at https://my.telegram.org/apps).", file=sys.stderr)
        return 1
    STORE_DIR.mkdir(parents=True, exist_ok=True)
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(SESSION_PATH), API_ID, API_HASH)
    await client.start()
    me = await client.get_me()
    sess_file = Path(f"{SESSION_PATH}.session")
    if sess_file.is_file():
        os.chmod(sess_file, 0o600)
    print(f"\n✅ Telegram User session saved cleanly for {_user_display_name(me)} (id={me.id}).")
    await client.disconnect()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="DM-Only Bidirectional Telegram User Bridge")
    parser.add_argument("--login", action="store_true", help="Interactive one-time MTProto login")
    args = parser.parse_args()
    if args.login:
        return asyncio.run(_run_interactive_login())
    asyncio.run(_run_daemon())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
