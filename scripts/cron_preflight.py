#!/usr/bin/env python3
"""Zero-token preflight for the bi-hourly Antigravity indexing cron.

Reads Drive, Gmail, and WhatsApp manifests + local read-only WhatsApp SQLite DB
and prints a tiny, compact JSON summary of ONLY the next items to process so the
LLM never loads full manifests into its context window.
"""
import datetime
import glob
import json
import os
import re
import sqlite3
import sys
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from sanitize import sanitize_text
except ImportError:
    def sanitize_text(t, max_len=500):
        return str(t or "")[:max_len]

WIKI = os.environ.get("WIKI_DIR", os.path.expanduser("~/knowledge-wiki"))
DEFAULT_WA_DB = os.environ.get(
    "WA_DB_PATH",
    os.path.expanduser("~/tools/whatsapp-mcp/whatsapp-bridge/store/messages.db"),
)
DEFAULT_TG_USER_DB = os.environ.get("TG_USER_DB_PATH", "/home/paperstreet/tg-user-store/messages.db")
MAX_GMAIL = 10
MAX_DRIVE_FOLDER_FILES = 15
MAX_WA_CHATS = 2
MAX_WA_NEW_MSGS = 40
MAX_WA_WINDOW = 400
MAX_WA_AUDIO_PER_BATCH = 8
MIN_WA_AUDIO_BYTES = 15000
MAX_TG_CHATS = 2
MAX_TG_NEW_MSGS = 30
MAX_TG_WINDOW = 400


def load_json(path):
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def slice_bounds(ym):
    """Given 'YYYY-MM', return (start_slash, end_slash, prev_ym)."""
    year, month = map(int, ym.split("-"))
    start = f"{year:04d}/{month:02d}/01"
    if month == 12:
        end = f"{year + 1:04d}/01/01"
    else:
        end = f"{year:04d}/{month + 1:02d}/01"
    if month == 1:
        prev_ym = f"{year - 1:04d}-12"
    else:
        prev_ym = f"{year:04d}-{month - 1:02d}"
    return start, end, prev_ym


def _get_gmail_token():
    """Return a valid Google OAuth2 access token (zero LLM tokens), or None if unavailable."""
    home = os.path.expanduser("~")
    cred_dir = os.path.join(home, ".google_workspace_mcp", "credentials")
    user_email = os.environ.get("USER_EMAIL", "").strip()
    creds_path = os.path.join(cred_dir, f"{user_email}.json") if user_email else ""
    if not creds_path or not os.path.isfile(creds_path):
        cands = sorted(glob.glob(os.path.join(cred_dir, "*@*.json")))
        creds_path = cands[0] if cands else ""
    if not creds_path or not os.path.isfile(creds_path):
        return None
    try:
        creds = load_json(creds_path)
        token = creds.get("token")
        expiry_str = creds.get("expiry")
        needs_refresh = not token
        if expiry_str and not needs_refresh:
            try:
                exp = datetime.datetime.fromisoformat(expiry_str.replace("Z", "+00:00"))
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=datetime.timezone.utc)
                if exp <= datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=90):
                    needs_refresh = True
            except Exception:
                needs_refresh = True
        if needs_refresh and creds.get("refresh_token"):
            payload = urllib.parse.urlencode({
                "client_id": creds["client_id"],
                "client_secret": creds["client_secret"],
                "refresh_token": creds["refresh_token"],
                "grant_type": "refresh_token",
            }).encode("utf-8")
            req = urllib.request.Request(
                creds.get("token_uri", "https://oauth2.googleapis.com/token"),
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                ref = json.loads(resp.read().decode("utf-8"))
            token = ref["access_token"]
            creds["token"] = token
            creds["expiry"] = (
                datetime.datetime.now(datetime.timezone.utc)
                + datetime.timedelta(seconds=int(ref.get("expires_in", 3600)))
            ).isoformat()
            with open(creds_path, "w", encoding="utf-8") as f:
                json.dump(creds, f, indent=2)
            os.chmod(creds_path, 0o600)
        return token
    except Exception:
        return None


def _gmail_api(token, path, params=None):
    url = f"https://gmail.googleapis.com/gmail/v1/users/me/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=12) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_gmail_next_batch(gm, gm_path, inc_query, bf_slice, noise, max_items):
    """Fetch exact unclassified Gmail threads via REST API (0 LLM tokens) — zero repetition."""
    threads_map = gm.get("threads", {})
    known_ids = set(threads_map.keys())
    # Also guard against any stray top-level thread IDs
    for k in gm.keys():
        if re.fullmatch(r"[0-9a-f]{16}", str(k)):
            known_ids.add(k)

    # Start with any explicitly pending_distill threads already in manifest
    next_batch = []
    seen_batch = set()
    for tid, info in threads_map.items():
        if info.get("status") == "pending_distill" and tid not in seen_batch:
            next_batch.append({
                "thread_id": tid,
                "date": info.get("date", ""),
                "from": sanitize_text(info.get("from", ""), 80),
                "subject": sanitize_text(info.get("subject", "(no subject)"), 140),
                "source": "pending",
            })
            seen_batch.add(tid)
            if len(next_batch) >= max_items:
                return next_batch, bf_slice, None

    token = _get_gmail_token()
    if not token:
        return next_batch, bf_slice, "OAuth token unavailable"

    def _collect_from_query(q, source_label, limit):
        try:
            res = _gmail_api(token, "threads", {"q": q, "maxResults": 40})
        except Exception as e:
            return str(e)
        for item in res.get("threads") or []:
            tid = item.get("id")
            if not tid or tid in known_ids or tid in seen_batch:
                continue
            try:
                meta = _gmail_api(
                    token,
                    f"threads/{tid}",
                    {"format": "metadata", "metadataHeaders": ["Subject", "From", "Date"]},
                )
                msgs = meta.get("messages") or []
                first_msg = msgs[-1] if msgs else {}
                hdrs = {h["name"].lower(): h["value"] for h in (first_msg.get("payload") or {}).get("headers", [])}
                raw_date = hdrs.get("date", "")
                # Compact YYYY-MM-DD from internalDate
                ms = int(first_msg.get("internalDate") or 0)
                date_str = datetime.datetime.fromtimestamp(ms / 1000.0).strftime("%Y-%m-%d") if ms else raw_date[:16]
                next_batch.append({
                    "thread_id": tid,
                    "message_id": first_msg.get("id", ""),
                    "date": date_str,
                    "from": sanitize_text(hdrs.get("from", ""), 80),
                    "subject": sanitize_text(hdrs.get("subject", "(no subject)"), 140),
                    "msg_count": len(msgs),
                    "source": source_label,
                })
                seen_batch.add(tid)
            except Exception:
                continue
            if len(next_batch) >= limit:
                break
        return None

    # 1. Incremental new threads first
    err = _collect_from_query(inc_query, "incremental", max_items)
    if err:
        return next_batch, bf_slice, err

    # 2. Backward backfill slices (auto-advance past empty slices up to 4 months)
    active_slice = bf_slice
    for _ in range(4):
        if len(next_batch) >= max_items:
            break
        s_start, s_end, s_prev = slice_bounds(active_slice)
        q = f"after:{s_start} before:{s_end} {noise}"
        before_len = len(next_batch)
        err = _collect_from_query(q, f"backfill:{active_slice}", max_items)
        if err:
            return next_batch, active_slice, err
        if len(next_batch) == before_len and active_slice > "2015-01":
            # Entire slice is already classified -> advance slice cursor cleanly
            active_slice = s_prev
            if os.path.exists(gm_path):
                gm.setdefault("cursors", {})["backfill_next_slice"] = active_slice
                tmp_gm = f"{gm_path}.tmp.{os.getpid()}"
                with open(tmp_gm, "w", encoding="utf-8") as f:
                    json.dump(gm, f, indent=2, ensure_ascii=False)
                os.replace(tmp_gm, gm_path)
        else:
            break

    return next_batch, active_slice, None


def main():
    out = {}

    # 1. Gmail: exact unclassified next_batch via zero-token REST API (zero repetition)
    gm_path = f"{WIKI}/gmail_manifest.json"
    gm = load_json(gm_path)
    cursors = gm.get("cursors", {})
    noise = gm.get(
        "default_noise_filter",
        "-category:promotions -category:social -category:updates -in:spam -in:trash",
    )
    inc_after = cursors.get("incremental_after", "")
    inc_query = f"after:{inc_after.replace('-', '/')} {noise}" if inc_after else noise
    bf_slice = cursors.get("backfill_next_slice", "2026-12")
    gmail_next_batch, active_slice, gmail_err = _fetch_gmail_next_batch(
        gm, gm_path, inc_query, bf_slice, noise, MAX_GMAIL
    )
    _, _, bf_prev = slice_bounds(active_slice)

    out["gmail"] = {
        "cursors": gm.get("cursors", {}),
        "max_threads_this_run": MAX_GMAIL,
        "current_slice": active_slice,
        "next_slice_when_done": bf_prev,
        "total_known_threads": len(gm.get("threads", {})),
        "next_batch": gmail_next_batch,
    }
    if gmail_err:
        out["gmail"]["error"] = gmail_err

    # 2. Drive: sync Drive manifest (0 tokens) & return ONE complete folder per batch
    try:
        from sync_drive_manifest import sync_manifest as _sync_drive_manifest
        _sync_drive_manifest(wiki_dir=WIKI)
    except Exception:
        pass
    dm = load_json(f"{WIKI}/manifest.json")
    files = dm.get("files", {})
    priority_prefixes = tuple(dm.get("priority_prefixes", []))
    folders = {}
    total_pending = 0
    if isinstance(files, dict):
        items = files.items()
    else:
        items = [(f.get("id") or f.get("drive_id"), f) for f in files]

    for fid, info in items:
        if info.get("status") == "pending":
            total_pending += 1
            path = info.get("path") or info.get("drive_path") or info.get("name") or ""
            folder = os.path.dirname(path) or "(root)"
            prio = 0 if (priority_prefixes and any(path.startswith(p) for p in priority_prefixes)) else 1
            entry = folders.setdefault(folder, {"prio": prio, "files": []})
            entry["prio"] = min(entry["prio"], prio)
            mime = info.get("mimeType") or info.get("mime_type") or ""
            entry["files"].append((info.get("modifiedTime", ""), fid, info.get("name"), path, mime))

    ranked_folders = sorted(
        folders.items(),
        key=lambda kv: (kv[1]["prio"], len(kv[1]["files"]), kv[0]),
    )
    if ranked_folders:
        chosen_folder, fdata = ranked_folders[0]
        sorted_files = sorted(fdata["files"], key=lambda x: x[0])
        next_batch = [
            {"id": fid, "name": name, "path": path, "mimeType": mime}
            for _, fid, name, path, mime in sorted_files[:MAX_DRIVE_FOLDER_FILES]
        ]
        folder_total = len(sorted_files)
    else:
        chosen_folder, next_batch, folder_total = None, [], 0

    out["drive"] = {
        "total_pending": total_pending,
        "pending_folders_count": len(ranked_folders),
        "next_folder": chosen_folder,
        "folder_total_pending": folder_total,
        "next_batch": next_batch,
    }

    # 3. WhatsApp new messages since cursor + auto-sync missing chats + auto-requeue expanded chats
    wm_path = f"{WIKI}/whatsapp_manifest.json"
    try:
        from sync_whatsapp_manifest import sync_manifest as _sync_wa_manifest
        _sync_wa_manifest(wiki_dir=WIKI, db_path=os.environ.get("WA_DB_PATH") or DEFAULT_WA_DB)
    except Exception:
        pass
    wm = load_json(wm_path)
    wa_cursor = wm.get("cursors", {}).get("incremental_after", "")
    db_path = os.environ.get("WA_DB_PATH") or wm.get("db_path", DEFAULT_WA_DB)
    chats_map = wm.setdefault("chats", {})

    new_msgs = []
    requeued_expanded = []
    if os.path.exists(db_path):
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            # Reconcile real DB message counts vs manifest so history-synced chats get re-distilled in full
            db_stats = {
                jid: (cnt, min_ts, max_ts)
                for jid, cnt, min_ts, max_ts in conn.execute(
                    "SELECT chat_jid, COUNT(*), MIN(replace(timestamp, 'T', ' ')), MAX(replace(timestamp, 'T', ' ')) "
                    "FROM messages WHERE chat_jid NOT LIKE '%@broadcast' GROUP BY chat_jid"
                ).fetchall()
            }
            wm_dirty = False
            for jid, info in chats_map.items():
                if jid not in db_stats:
                    continue
                db_cnt, db_min, db_max = db_stats[jid]
                prev_cnt = info.get("msg_count") or 0
                prev_min = (info.get("oldest_message_at") or "").replace("T", " ")
                grew_older = bool(db_min and prev_min and db_min < prev_min)
                if db_cnt > prev_cnt or grew_older:
                    info["msg_count"] = db_cnt
                    info["oldest_message_at"] = db_min
                    if db_max:
                        info["last_message_at"] = db_max
                    wm_dirty = True
                    if info.get("status") == "compiled" and (db_cnt - prev_cnt >= 3 or prev_cnt == 0 or grew_older):
                        info["status"] = "pending_distill"
                        info["requeue_reason"] = f"history_expanded ({prev_cnt}->{db_cnt})"
                        requeued_expanded.append(info.get("name") or jid)
            if wm_dirty and os.path.exists(wm_path):
                tmp_wm = f"{wm_path}.tmp.{os.getpid()}"
                with open(tmp_wm, "w", encoding="utf-8") as f:
                    json.dump(wm, f, indent=2, ensure_ascii=False)
                os.replace(tmp_wm, wm_path)

            rows = []
            if wa_cursor:
                rows = conn.execute(
                    "SELECT id, chat_jid, timestamp, is_from_me, substr(content, 1, 240), "
                    "coalesce(media_type, ''), coalesce(filename, '') "
                    "FROM messages WHERE replace(timestamp, 'T', ' ') > replace(?, 'T', ' ') "
                    "AND (content != '' OR media_type IN ('image', 'document', 'audio')) "
                    "ORDER BY replace(timestamp, 'T', ' ') DESC LIMIT ?",
                    (wa_cursor, MAX_WA_NEW_MSGS),
                ).fetchall()
            wa_db = os.path.join(os.path.dirname(db_path), "whatsapp.db")
            contact_names = {}
            if os.path.exists(wa_db):
                try:
                    wconn = sqlite3.connect(f"file:{wa_db}?mode=ro", uri=True)
                    for cjid, full, first, push, biz in wconn.execute(
                        "SELECT their_jid, full_name, first_name, push_name, business_name FROM whatsmeow_contacts"
                    ):
                        best = next((x.strip() for x in (full, first, push, biz) if x and x.strip()), None)
                        if best and cjid:
                            contact_names[cjid] = best
                    for lid, pn in wconn.execute("SELECT lid, pn FROM whatsmeow_lid_map"):
                        if lid and pn and f"{pn}@s.whatsapp.net" in contact_names:
                            contact_names[f"{lid}@lid"] = contact_names[f"{pn}@s.whatsapp.net"]
                    wconn.close()
                except Exception:
                    pass
            # Track latest user reply per chat to suppress alerts for already-replied incoming messages
            last_me_by_chat = dict(
                conn.execute(
                    "SELECT chat_jid, MAX(replace(timestamp, 'T', ' ')) FROM messages "
                    "WHERE is_from_me = 1 GROUP BY chat_jid"
                ).fetchall()
            )
            latest_wa_ts = wa_cursor.replace("T", " ")
            for msg_id, jid, ts, from_me, txt, media_type, filename in rows:
                ts_norm = str(ts).replace("T", " ")
                if ts_norm > latest_wa_ts:
                    latest_wa_ts = ts_norm
                if not from_me and last_me_by_chat.get(jid, "") >= ts_norm:
                    continue
                raw_name = contact_names.get(jid) or chats_map.get(jid, {}).get("name") or jid
                cname = sanitize_text(raw_name, 80)
                item = {
                    "id": msg_id,
                    "chat": cname,
                    "jid": jid,
                    "ts": ts_norm,
                    "me": bool(from_me),
                    "text": sanitize_text(txt, 240),
                }
                if media_type in ("image", "document", "audio"):
                    item["media_type"] = media_type
                    item["filename"] = sanitize_text(filename, 80)
                new_msgs.append(item)
            # Pick up to MAX_WA_AUDIO_PER_BATCH downloadable voice notes (>= 15 KB) not yet analyzed
            processed_audio = set(wm.get("processed_audio_ids") or [])
            audio_rows = conn.execute(
                "SELECT id, chat_jid, timestamp, is_from_me, coalesce(file_length, 0) "
                "FROM messages "
                "WHERE media_type = 'audio' AND url IS NOT NULL AND url != '' "
                "AND media_key IS NOT NULL AND coalesce(file_length, 0) >= ? "
                "AND chat_jid NOT LIKE '%@broadcast' "
                "ORDER BY replace(timestamp, 'T', ' ') DESC LIMIT 500",
                (MIN_WA_AUDIO_BYTES,),
            ).fetchall()
            pending_audio = []
            for aid, ajid, ats, a_me, alen in audio_rows:
                if aid in processed_audio:
                    continue
                aname = contact_names.get(ajid) or chats_map.get(ajid, {}).get("name") or ajid
                pending_audio.append({
                    "id": aid,
                    "chat_jid": ajid,
                    "chat_name": sanitize_text(aname, 80),
                    "ts": str(ats).replace("T", " "),
                    "from_me": bool(a_me),
                    "kb": round(alen / 1024, 1),
                })
            conn.close()
        except Exception as e:
            out["whatsapp_error"] = str(e)
            latest_wa_ts = wa_cursor.replace("T", " ")
            pending_audio = []
    else:
        latest_wa_ts = wa_cursor.replace("T", " ")
        pending_audio = []

    prio_order = {"P1_recent_30d": 0, "P2_2026": 1, "P3_older": 2}
    wa_pending = [
        (prio_order.get(info.get("priority"), 9), info.get("last_message_at", ""), jid, info.get("name"), info.get("msg_count", 0))
        for jid, info in chats_map.items()
        if info.get("status") == "pending_distill"
    ]
    wa_pending.sort(key=lambda x: (x[0], x[1]))
    wa_pending = sorted(wa_pending, key=lambda x: x[0])
    next_wa_chats = []
    group_participants = {}
    wa_db = os.path.join(os.path.dirname(db_path), "whatsapp.db")
    if os.path.exists(wa_db):
        try:
            gconn = sqlite3.connect(f"file:{wa_db}?mode=ro", uri=True)
            direct_names = {
                r[0].split("@")[0]: r[1]
                for r in gconn.execute("SELECT jid, name FROM chats WHERE jid LIKE '%@s.whatsapp.net' AND name IS NOT NULL AND name != ''")
                if r[1].strip() and r[1].strip() != r[0].split("@")[0]
            }
            for _, _, jid, _, _ in wa_pending[:MAX_WA_CHATS]:
                if jid.endswith("@g.us"):
                    rows = gconn.execute(
                        "SELECT sender, COUNT(*) c FROM messages WHERE chat_jid=? AND is_from_me=0 AND sender IS NOT NULL GROUP BY sender ORDER BY c DESC LIMIT 12",
                        (jid,),
                    ).fetchall()
                    plist = []
                    for s, cnt in rows:
                        nm = direct_names.get(s) or chats_map.get(f"{s}@s.whatsapp.net", {}).get("name")
                        if nm and nm != s:
                            plist.append({"name": sanitize_text(nm, 60), "msgs": cnt})
                    if plist:
                        group_participants[jid] = plist
            gconn.close()
        except Exception:
            pass

    for _, _, jid, name, cnt in wa_pending[:MAX_WA_CHATS]:
        entry = {"jid": jid, "name": name, "msg_count": cnt, "window_limit": MAX_WA_WINDOW}
        if jid in group_participants:
            entry["participants"] = group_participants[jid]
        next_wa_chats.append(entry)

    out["whatsapp"] = {
        "incremental_after": wa_cursor,
        "latest_msg_ts": latest_wa_ts,
        "requeued_expanded_chats": requeued_expanded,
        "new_messages_count": len(new_msgs),
        "new_messages": new_msgs,
        "total_pending_chats": len(wa_pending),
        "next_backfill_chats": next_wa_chats,
        "total_pending_audio": len(pending_audio),
        "next_audio_batch": pending_audio[:MAX_WA_AUDIO_PER_BATCH],
    }

    # 3b. Telegram User DMs (read-only SQLite + manifest sync)
    tm_path = f"{WIKI}/telegram_manifest.json"
    tg_db_path = os.environ.get("TG_USER_DB_PATH") or DEFAULT_TG_USER_DB
    try:
        from sync_telegram_manifest import sync_manifest as _sync_tg_manifest
        _sync_tg_manifest(wiki_dir=WIKI, db_path=tg_db_path)
    except Exception:
        pass
    tm = load_json(tm_path)
    tg_cursor = (tm.get("cursors") or {}).get("incremental_after", "")
    tg_chats_map = tm.setdefault("chats", {})
    tg_new_msgs = []
    tg_requeued = []
    latest_tg_ts = tg_cursor.replace("T", " ")

    if tg_db_path and os.path.exists(tg_db_path):
        try:
            tconn = sqlite3.connect(f"file:{tg_db_path}?mode=ro", uri=True)
            tg_stats = {
                str(cid): (int(cnt), min_ts or "", max_ts or "")
                for cid, cnt, min_ts, max_ts in tconn.execute(
                    "SELECT chat_id, COUNT(*), MIN(replace(timestamp, 'T', ' ')), MAX(replace(timestamp, 'T', ' ')) "
                    "FROM messages GROUP BY chat_id"
                ).fetchall()
            }
            tm_dirty = False
            for cid, info in tg_chats_map.items():
                if cid not in tg_stats:
                    continue
                db_cnt, db_min, db_max = tg_stats[cid]
                prev_cnt = int(info.get("msg_count") or 0)
                prev_min = (info.get("first_message_time") or "").replace("T", " ")
                grew_older = bool(db_min and prev_min and db_min < prev_min)
                if db_cnt > prev_cnt or grew_older:
                    info["msg_count"] = db_cnt
                    if db_min and (not prev_min or db_min < prev_min):
                        info["first_message_time"] = db_min
                    if db_max:
                        info["last_message_time"] = db_max
                    tm_dirty = True
                    if info.get("status") == "compiled" and (db_cnt - prev_cnt >= 3 or prev_cnt == 0 or grew_older):
                        info["status"] = "pending_distill"
                        info["requeued_reason"] = f"history_expanded ({prev_cnt}->{db_cnt})"
                        tg_requeued.append(info.get("name") or cid)
            if tm_dirty and os.path.exists(tm_path):
                tmp_tm = f"{tm_path}.tmp.{os.getpid()}"
                with open(tmp_tm, "w", encoding="utf-8") as f:
                    json.dump(tm, f, indent=2, ensure_ascii=False)
                os.replace(tmp_tm, tm_path)

            trows = []
            if tg_cursor:
                trows = tconn.execute(
                    "SELECT id, chat_id, timestamp, is_from_me, coalesce(sender_name, ''), "
                    "substr(coalesce(content, ''), 1, 240), coalesce(media_type, ''), coalesce(filename, '') "
                    "FROM messages WHERE replace(timestamp, 'T', ' ') > replace(?, 'T', ' ') "
                    "AND (coalesce(content, '') != '' OR media_type IN ('image', 'document', 'audio')) "
                    "ORDER BY replace(timestamp, 'T', ' ') DESC LIMIT ?",
                    (tg_cursor, MAX_TG_NEW_MSGS),
                ).fetchall()
            else:
                max_row = tconn.execute("SELECT MAX(replace(timestamp, 'T', ' ')) FROM messages").fetchone()
                if max_row and max_row[0]:
                    latest_tg_ts = str(max_row[0])
            for msg_id, cid, ts, from_me, sname, txt, media_type, filename in trows:
                ts_norm = str(ts).replace("T", " ")
                if ts_norm > latest_tg_ts:
                    latest_tg_ts = ts_norm
                cname = sanitize_text(tg_chats_map.get(str(cid), {}).get("name") or sname or str(cid), 80)
                item = {
                    "id": msg_id,
                    "chat": cname,
                    "chat_id": str(cid),
                    "ts": ts_norm,
                    "me": bool(from_me),
                    "text": sanitize_text(txt, 240),
                }
                if media_type in ("image", "document", "audio"):
                    item["media_type"] = media_type
                    item["filename"] = sanitize_text(filename, 80)
                tg_new_msgs.append(item)
            tconn.close()
        except Exception as e:
            out["telegram_error"] = str(e)

    tg_pending = [
        (
            str(info.get("last_message_time") or ""),
            str(cid),
            info.get("name") or str(cid),
            info.get("username") or "",
            int(info.get("msg_count") or 0),
        )
        for cid, info in tg_chats_map.items()
        if info.get("status") == "pending_distill"
    ]
    tg_pending.sort(key=lambda x: x[0], reverse=True)
    out["telegram"] = {
        "incremental_after": tg_cursor,
        "latest_msg_ts": latest_tg_ts,
        "requeued_expanded_chats": tg_requeued,
        "new_messages_count": len(tg_new_msgs),
        "new_messages": tg_new_msgs,
        "total_pending_chats": len(tg_pending),
        "next_backfill_chats": [
            {"chat_id": cid, "name": name, "username": uname, "msg_count": cnt, "window_limit": MAX_TG_WINDOW}
            for _, cid, name, uname, cnt in tg_pending[:MAX_TG_CHATS]
        ],
    }

    def list_wiki_slugs(subdir):
        folder = os.path.join(WIKI, "wiki", subdir)
        if not os.path.isdir(folder):
            return []
        return sorted(
            os.path.splitext(os.path.basename(p))[0]
            for p in glob.glob(os.path.join(folder, "*.md"))
        )

    out["wiki_graph"] = {
        "existing_entities": list_wiki_slugs("entities"),
        "existing_concepts": list_wiki_slugs("concepts"),
    }

    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
