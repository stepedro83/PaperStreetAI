#!/usr/bin/env python3
"""Zero-token synchronizer from Telegram User DM messages.db -> telegram_manifest.json.

Ensures every private human DM with >= 1 message in messages.db is tracked in
telegram_manifest.json with resolved display names, accurate message counts, and
status="pending_distill" for newly discovered or expanded chats.

Optional flag:
  --requeue-ignored-min N   Re-queue chats marked 'ignored_noise' that have >= N messages.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3

WIKI_DIR = os.environ.get("WIKI_DIR", os.path.expanduser("~/knowledge-wiki"))
DEFAULT_TG_USER_DB = os.environ.get("TG_USER_DB_PATH", "/home/paperstreet/tg-user-store/messages.db")


def sync_manifest(
    wiki_dir: str = WIKI_DIR,
    db_path: str = DEFAULT_TG_USER_DB,
    requeue_ignored_min: int | None = None,
) -> dict:
    tm_path = os.path.join(wiki_dir, "telegram_manifest.json")
    if not db_path or not os.path.exists(db_path):
        return {"ok": False, "error": f"DB not found: {db_path}"}

    tm = {}
    if os.path.exists(tm_path):
        with open(tm_path, "r", encoding="utf-8") as f:
            tm = json.load(f)
    chats_map = tm.setdefault("chats", {})

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        meta_rows = {
            str(cid): (name or "", username or "", phone or "")
            for cid, name, username, phone in conn.execute(
                "SELECT chat_id, coalesce(name, ''), coalesce(username, ''), coalesce(phone, '') FROM chats"
            ).fetchall()
        }
        db_rows = conn.execute(
            "SELECT chat_id, COUNT(*), MIN(replace(timestamp,'T',' ')), MAX(replace(timestamp,'T',' ')) "
            "FROM messages GROUP BY chat_id"
        ).fetchall()
    finally:
        conn.close()

    added = 0
    requeued = 0
    updated_meta = 0

    for raw_cid, cnt, min_ts, max_ts in db_rows:
        cid = str(raw_cid or "").strip()
        if not cid or cnt <= 0:
            continue
        name, username, phone = meta_rows.get(cid, ("", "", ""))
        display_name = name.strip() or (f"@{username.strip()}" if username.strip() else cid)

        if cid not in chats_map:
            chats_map[cid] = {
                "name": display_name,
                "username": username.strip(),
                "phone": phone.strip(),
                "status": "pending_distill",
                "msg_count": int(cnt),
                "first_message_time": min_ts or "",
                "last_message_time": max_ts or "",
            }
            added += 1
        else:
            info = chats_map[cid]
            changed = False
            if display_name and display_name != cid and (not info.get("name") or info.get("name") == cid):
                info["name"] = display_name
                changed = True
            if username.strip() and info.get("username") != username.strip():
                info["username"] = username.strip()
                changed = True
            if phone.strip() and info.get("phone") != phone.strip():
                info["phone"] = phone.strip()
                changed = True

            prev_cnt = int(info.get("msg_count") or info.get("message_count") or 0)
            prev_min = (info.get("first_message_time") or "").replace("T", " ")
            grew_older = bool(min_ts and prev_min and min_ts < prev_min)
            if int(cnt) != prev_cnt:
                info["msg_count"] = int(cnt)
                changed = True
            if min_ts and (not prev_min or min_ts < prev_min):
                info["first_message_time"] = min_ts
                changed = True
            if max_ts and max_ts > (info.get("last_message_time") or ""):
                info["last_message_time"] = max_ts
                changed = True
            if info.get("status") == "pending":
                info["status"] = "pending_distill"
                changed = True
            if info.get("status") == "compiled" and (int(cnt) - prev_cnt >= 3 or grew_older):
                info["status"] = "pending_distill"
                info["requeued_reason"] = f"history_expanded ({prev_cnt}->{cnt})"
                requeued += 1
                changed = True
            elif requeue_ignored_min is not None and info.get("status") == "ignored_noise" and int(cnt) >= requeue_ignored_min:
                info["status"] = "pending_distill"
                info["requeued_reason"] = f"audit_requeue_ge_{requeue_ignored_min}_msgs"
                requeued += 1
                changed = True
            if changed:
                updated_meta += 1

    if added or requeued or updated_meta or not os.path.exists(tm_path):
        os.makedirs(wiki_dir, exist_ok=True)
        tmp = tm_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(tm, f, indent=2, ensure_ascii=False)
        os.replace(tmp, tm_path)

    statuses: dict[str, int] = {}
    for v in chats_map.values():
        s = v.get("status", "unknown")
        statuses[s] = statuses.get(s, 0) + 1

    return {
        "ok": True,
        "total_manifest": len(chats_map),
        "added_pending": added,
        "requeued_expanded": requeued,
        "updated_meta": updated_meta,
        "statuses": statuses,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Telegram DM DB into telegram_manifest.json (0 tokens).")
    parser.add_argument("--requeue-ignored-min", type=int, default=None, help="Requeue ignored_noise DMs with >= N msgs")
    args = parser.parse_args()
    res = sync_manifest(requeue_ignored_min=args.requeue_ignored_min)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
