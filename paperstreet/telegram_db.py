"""Strict read-only SQLite helper for the Telegram User DM store (messages.db)."""

from __future__ import annotations

import os
import sqlite3

DEFAULT_TG_USER_DB = os.environ.get("TG_USER_DB_PATH", "/home/paperstreet/tg-user-store/messages.db")


def fetch_chat_messages(chat_id: str, limit: int = 200, db_path: str | None = None) -> list[dict]:
    path = db_path or DEFAULT_TG_USER_DB
    if not path or not os.path.isfile(path):
        return []
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        cur = conn.execute(
            """
            SELECT timestamp, is_from_me, sender_name, content, media_type, filename
            FROM messages
            WHERE chat_id = ?
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (str(chat_id), limit),
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    out = []
    for ts, is_from_me, sender_name, content, media_type, filename in reversed(rows):
        txt = (content or "").strip()
        if not txt and media_type:
            txt = f"[{media_type}{f': {filename}' if filename else ''}]"
        if not txt:
            continue
        who = os.environ.get("OWNER_NAME", "Owner") if is_from_me else (sender_name or "contact")
        out.append({"ts": str(ts or ""), "who": str(who), "text": txt[:500]})
    return out
