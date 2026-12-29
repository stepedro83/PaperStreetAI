#!/usr/bin/env python3
"""Zero-token synchronizer from WhatsApp messages.db/whatsapp.db -> whatsapp_manifest.json.

Ensures every real chat with >= 1 message in messages.db (excluding @broadcast and @newsletter)
is tracked in whatsapp_manifest.json with resolved contact names, accurate message counts,
and status="pending" for newly discovered chats.

Optional flag:
  --requeue-ignored-min N   Re-queue chats currently marked 'ignored_noise' that have >= N messages.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3

WIKI_DIR = os.environ.get("WIKI_DIR", os.path.expanduser("~/knowledge-wiki"))
DEFAULT_WA_DB = os.environ.get("WA_DB_PATH", "/home/paperstreet/whatsapp-store/messages.db")


def sync_manifest(
    wiki_dir: str = WIKI_DIR,
    db_path: str = DEFAULT_WA_DB,
    requeue_ignored_min: int | None = None,
) -> dict:
    wm_path = os.path.join(wiki_dir, "whatsapp_manifest.json")
    if not os.path.exists(db_path):
        return {"ok": False, "error": f"DB not found: {db_path}"}

    wm = {}
    if os.path.exists(wm_path):
        with open(wm_path, "r", encoding="utf-8") as f:
            wm = json.load(f)
    chats_map = wm.setdefault("chats", {})

    c1 = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    wa_db = os.path.join(os.path.dirname(db_path), "whatsapp.db")
    lid_to_pn: dict[str, str] = {}
    contacts: dict[str, str] = {}
    if os.path.exists(wa_db):
        try:
            c2 = sqlite3.connect(f"file:{wa_db}?mode=ro", uri=True)
            for lid, pn in c2.execute(
                "SELECT lid, pn FROM whatsmeow_lid_map WHERE lid IS NOT NULL AND pn IS NOT NULL"
            ):
                lid_to_pn[lid] = pn
            for jid, full, first, push, biz in c2.execute(
                "SELECT their_jid, full_name, first_name, push_name, business_name FROM whatsmeow_contacts"
            ):
                best = next((x.strip() for x in (full, first, push, biz) if x and x.strip()), "")
                if best:
                    contacts[jid] = best
            c2.close()
        except Exception:
            pass

    chat_names = dict(c1.execute("SELECT jid, coalesce(name, '') FROM chats").fetchall())
    db_rows = c1.execute(
        "SELECT chat_jid, COUNT(*), MIN(replace(timestamp,'T',' ')), MAX(replace(timestamp,'T',' ')) "
        "FROM messages GROUP BY chat_jid"
    ).fetchall()
    c1.close()

    added = 0
    requeued = 0
    updated_meta = 0

    for jid, cnt, min_ts, max_ts in db_rows:
        if not jid or jid.endswith("@broadcast") or jid.endswith("@newsletter"):
            continue
        user = jid.split("@")[0]
        # Skip @lid alias if its canonical @s.whatsapp.net is already tracked
        if jid.endswith("@lid") and user in lid_to_pn:
            pn_jid = f"{lid_to_pn[user]}@s.whatsapp.net"
            if pn_jid in chats_map:
                continue

        resolved_name = contacts.get(jid) or chat_names.get(jid) or jid
        if jid.endswith("@lid") and user in lid_to_pn:
            pn_jid = f"{lid_to_pn[user]}@s.whatsapp.net"
            resolved_name = contacts.get(pn_jid) or contacts.get(jid) or chat_names.get(pn_jid) or resolved_name

        if jid not in chats_map:
            chats_map[jid] = {
                "name": resolved_name,
                "status": "pending_distill",
                "message_count": cnt,
                "first_message_time": min_ts,
                "last_message_time": max_ts,
            }
            added += 1
        else:
            info = chats_map[jid]
            changed = False
            if (not info.get("name") or info.get("name") == jid or str(info.get("name")).isdigit()) and resolved_name != jid:
                info["name"] = resolved_name
                changed = True
            if info.get("message_count") != cnt:
                info["message_count"] = cnt
                changed = True
            if max_ts and max_ts > (info.get("last_message_time") or ""):
                info["last_message_time"] = max_ts
                changed = True
            if info.get("status") == "pending":
                info["status"] = "pending_distill"
                changed = True
            if requeue_ignored_min is not None and info.get("status") == "ignored_noise" and cnt >= requeue_ignored_min:
                info["status"] = "pending_distill"
                info["requeued_reason"] = f"audit_requeue_ge_{requeue_ignored_min}_msgs"
                requeued += 1
                changed = True
            if changed:
                updated_meta += 1

    if added or requeued or updated_meta:
        tmp = wm_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(wm, f, indent=2, ensure_ascii=False)
        os.replace(tmp, wm_path)

    statuses: dict[str, int] = {}
    for v in chats_map.values():
        s = v.get("status", "unknown")
        statuses[s] = statuses.get(s, 0) + 1

    return {
        "ok": True,
        "total_manifest": len(chats_map),
        "added_pending": added,
        "requeued_ignored": requeued,
        "updated_meta": updated_meta,
        "statuses": statuses,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync WhatsApp DB chats into whatsapp_manifest.json (0 tokens).")
    parser.add_argument("--requeue-ignored-min", type=int, default=None, help="Requeue ignored_noise chats with >= N msgs")
    args = parser.parse_args()
    res = sync_manifest(requeue_ignored_min=args.requeue_ignored_min)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
