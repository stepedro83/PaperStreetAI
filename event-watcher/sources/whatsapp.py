"""Read-Only WhatsApp SQLite event source with per-chat debounce buffer."""
import os
import sqlite3
import time

from config import has_urgent_keyword, is_trivial_wa_message, load_json, now_iso
from triggers import build_whatsapp_ai_command_prompt, build_whatsapp_prompt


def _load_quoted_message(messages_db_path, chat_jid, quoted_id):
    """Look up the exact quoted/replied-to message by ID (read-only)."""
    if not quoted_id or not os.path.exists(messages_db_path):
        return None
    try:
        conn = sqlite3.connect(f"file:{messages_db_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT id, timestamp, is_from_me, substr(content, 1, 600), "
                "coalesce(media_type, ''), coalesce(filename, '') "
                "FROM messages WHERE id = ? AND chat_jid = ? LIMIT 1",
                (quoted_id, chat_jid),
            ).fetchone()
            if not row:
                row = conn.execute(
                    "SELECT id, timestamp, is_from_me, substr(content, 1, 600), "
                    "coalesce(media_type, ''), coalesce(filename, '') "
                    "FROM messages WHERE id = ? LIMIT 1",
                    (quoted_id,),
                ).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        mid, ts, from_me, txt, mtype, fname = row
        body = (txt or "").strip()
        if mtype in ("image", "document", "audio"):
            tag = f"[media: {mtype} {fname or 'file'} | msg_id={mid}]"
            body = f"{tag} {body}".strip()
        return {
            "id": mid,
            "ts": str(ts).replace("T", " "),
            "from_me": bool(from_me),
            "media_type": mtype,
            "filename": fname,
            "text": body,
        }
    except Exception:
        return None


def _load_recent_chat_context(messages_db_path, chat_jid, limit=15):
    """Fetch the last `limit` messages of chat_jid for /ai command context (read-only)."""
    if not os.path.exists(messages_db_path):
        return []
    try:
        conn = sqlite3.connect(f"file:{messages_db_path}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT id, timestamp, is_from_me, substr(content, 1, 400), "
                "coalesce(media_type, ''), coalesce(filename, '') "
                "FROM messages WHERE chat_jid = ? "
                "ORDER BY replace(timestamp, 'T', ' ') DESC LIMIT ?",
                (chat_jid, limit),
            ).fetchall()
        finally:
            conn.close()
        out = []
        for mid, ts, from_me, txt, mtype, fname in reversed(rows):
            body = (txt or "").strip()
            if mtype in ("image", "document", "audio"):
                tag = f"[media: {mtype} {fname or 'file'} | msg_id={mid}]"
                body = f"{tag} {body}".strip()
            if body:
                out.append({"ts": str(ts).replace("T", " "), "from_me": bool(from_me), "text": body})
        return out
    except Exception:
        return []


def _load_wa_contact_map(messages_db_path):
    """Resolve @lid and @s.whatsapp.net JIDs to real contact names, phone numbers & archived set (read-only)."""
    wa_db = os.path.join(os.path.dirname(messages_db_path), "whatsapp.db")
    if not os.path.exists(wa_db):
        return {}, {}, set()
    names = {}
    lid_to_pn = {}
    pn_to_lid = {}
    archived_jids = set()
    try:
        conn = sqlite3.connect(f"file:{wa_db}?mode=ro", uri=True)
        try:
            for jid, full, first, push, biz in conn.execute(
                "SELECT their_jid, full_name, first_name, push_name, business_name FROM whatsmeow_contacts"
            ):
                best = next((x.strip() for x in (full, first, push, biz) if x and x.strip()), None)
                if best and jid:
                    names[jid] = best
            for lid, pn in conn.execute("SELECT lid, pn FROM whatsmeow_lid_map"):
                if lid and pn:
                    lid_jid = f"{lid}@lid"
                    pn_jid = f"{pn}@s.whatsapp.net"
                    lid_to_pn[lid_jid] = pn
                    pn_to_lid[pn_jid] = lid_jid
                    if pn_jid in names:
                        names[lid_jid] = names[pn_jid]
            for (cjid,) in conn.execute("SELECT chat_jid FROM whatsmeow_chat_settings WHERE archived = 1"):
                if not cjid:
                    continue
                archived_jids.add(cjid)
                if cjid in lid_to_pn:
                    archived_jids.add(f"{lid_to_pn[cjid]}@s.whatsapp.net")
                if cjid in pn_to_lid:
                    archived_jids.add(pn_to_lid[cjid])
        finally:
            conn.close()
    except Exception:
        pass
    return names, lid_to_pn, archived_jids


def _user_already_replied(messages_db_path, chat_jid, latest_incoming_ts):
    """Return True if the user (is_from_me=1) has already replied after latest_incoming_ts."""
    if not os.path.exists(messages_db_path) or not latest_incoming_ts:
        return False
    try:
        conn = sqlite3.connect(f"file:{messages_db_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT MAX(replace(timestamp, 'T', ' ')) FROM messages "
                "WHERE chat_jid = ? AND is_from_me = 1",
                (chat_jid,),
            ).fetchone()
            last_me = (row[0] or "").replace("T", " ") if row else ""
            return bool(last_me and last_me >= latest_incoming_ts.replace("T", " "))
        finally:
            conn.close()
    except Exception:
        return False


def _is_trusted_contact(jid, pn, trusted_list):
    """Check if jid or resolved phone number is in WA_TRUSTED_JIDS."""
    if not trusted_list:
        return False
    jid_low = jid.lower().strip()
    jid_digits = jid_low.split("@")[0].lstrip("+")
    pn_digits = (pn or "").lstrip("+")
    for raw in trusted_list:
        entry = raw.lower().strip()
        if not entry:
            continue
        e_digits = entry.split("@")[0].lstrip("+")
        if entry == jid_low or (e_digits and e_digits in (jid_digits, pn_digits)):
            return True
    return False


class WhatsAppSource:
    name = "whatsapp"

    def __init__(self, cfg):
        self.cfg = cfg
        self.debounce_buf = {}  # jid -> {"bundle": ..., "last_seen_epoch": float}
        self._last_db_sig = None

    def _db_signature(self, db_path):
        sig = []
        for p in (db_path, db_path + "-wal", db_path + "-shm"):
            try:
                st = os.stat(p)
                sig.append((st.st_mtime_ns, st.st_size))
            except OSError:
                sig.append(None)
        return tuple(sig)

    def poll_new(self, state):
        db_path = self.cfg["wa_db_path"]
        if not os.path.exists(db_path):
            return {}, state.get("wa_last_ts", now_iso()), []

        sig = self._db_signature(db_path)
        if sig == self._last_db_sig:
            return {}, state.get("wa_last_ts", now_iso()), []
        self._last_db_sig = sig

        wa_manifest = load_json(self.cfg["wa_manifest_path"], {})
        chats_map = wa_manifest.get("chats", {})
        contact_names, lid_to_pn, archived_jids = _load_wa_contact_map(db_path)
        trusted_list = self.cfg.get("wa_trusted_jids", [])
        since_ts = state.get("wa_last_ts") or now_iso()

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
            q_col = "coalesce(quoted_id, '')" if "quoted_id" in cols else "''"
            rows = conn.execute(
                f"SELECT id, chat_jid, timestamp, is_from_me, substr(content, 1, 500), "
                f"coalesce(media_type, ''), coalesce(filename, ''), {q_col} "
                "FROM messages WHERE replace(timestamp, 'T', ' ') > replace(?, 'T', ' ') "
                "AND (content != '' OR media_type IN ('image', 'document', 'audio')) "
                "ORDER BY replace(timestamp, 'T', ' ') ASC LIMIT 100",
                (since_ts,),
            ).fetchall()
        finally:
            conn.close()

        latest_ts = since_ts.replace("T", " ")
        grouped = {}
        ai_commands = []
        ignored = set(self.cfg.get("ignored_jids", []))
        vip_jids = set(self.cfg.get("vip_jids", []))

        for msg_id, jid, ts, is_from_me, content, media_type, filename, quoted_id in rows:
            ts_norm = str(ts).replace("T", " ")
            if ts_norm > latest_ts:
                latest_ts = ts_norm
            chat_name = contact_names.get(jid) or chats_map.get(jid, {}).get("name") or jid
            if is_from_me:
                stripped = (content or "").strip()
                low_s = stripped.lower()
                if low_s.startswith("/ai ") or low_s.startswith("/ai\n") or low_s == "/ai":
                    cmd_text = stripped[3:].strip()
                    quoted_msg = _load_quoted_message(db_path, jid, quoted_id) if quoted_id else None
                    print(
                        f"[event_watcher] WA /ai self-command detected in {chat_name} (quoted={bool(quoted_msg)}): {cmd_text[:80]}",
                        flush=True,
                    )
                    ai_commands.append({
                        "jid": jid,
                        "reply_jid": jid,  # Use exact chat_jid so Go bridge /api/send matches the /ai anchor
                        "name": chat_name,
                        "ts": ts_norm,
                        "command": cmd_text or "Analizza il messaggio citato o gli ultimi messaggi e proponi cosa fare.",
                        "quoted_message": quoted_msg,
                        "context": _load_recent_chat_context(db_path, jid, limit=15),
                    })
                else:
                    print(f"[event_watcher] WA skip (self): {chat_name}", flush=True)
                continue
            if jid in ignored or jid.endswith("@broadcast") or jid == "status@broadcast":
                continue
            if jid in archived_jids:
                print(f"[event_watcher] WA skip (archived): {chat_name}", flush=True)
                continue
            has_rich_media = media_type in ("image", "document", "audio")
            display_content = content or ""
            if has_rich_media:
                tag = f"[media: {media_type} {filename or 'file'} | msg_id={msg_id}]"
                display_content = f"{tag} {display_content}".strip()
            is_group = jid.endswith("@g.us")
            trusted = (not is_group) and _is_trusted_contact(jid, lid_to_pn.get(jid), trusted_list)
            low_content = display_content.strip().lower()
            is_ai_ping = trusted and (
                low_content.startswith("/ai ") or low_content.startswith("/ai\n") or low_content == "/ai"
            )
            urgent = has_urgent_keyword(display_content, self.cfg) or is_ai_ping
            if not has_rich_media and not urgent and not is_ai_ping and jid not in vip_jids and is_trivial_wa_message(display_content):
                print(f"[event_watcher] WA skip (trivial): {chat_name}", flush=True)
                continue

            reply_jid = f"{lid_to_pn[jid]}@s.whatsapp.net" if jid in lid_to_pn else jid
            deb_sec = (
                0
                if is_ai_ping
                else (self.cfg.get("wa_group_debounce_seconds", 60) if (is_group and not urgent) else self.cfg["wa_debounce_seconds"])
            )
            print(
                f"[event_watcher] WA queued (debounce {deb_sec}s, group={is_group}, urgent={urgent}, trusted={trusted}, ai_ping={is_ai_ping}, media={media_type or 'none'}): {chat_name}",
                flush=True,
            )
            grouped.setdefault(
                jid,
                {
                    "jid": jid,
                    "reply_jid": reply_jid,
                    "name": chat_name,
                    "is_group": is_group,
                    "urgent": False,
                    "trusted": trusted,
                    "ai_ping": False,
                    "messages": [],
                },
            )
            grouped[jid]["messages"].append({"ts": ts_norm, "text": display_content})
            if urgent or jid in vip_jids:
                grouped[jid]["urgent"] = True
            if is_ai_ping:
                grouped[jid]["ai_ping"] = True

        return grouped, latest_ts, ai_commands

    def dry_run(self, state):
        grouped, _, ai_commands = self.poll_new(state)
        return {
            "db_exists": os.path.exists(self.cfg["wa_db_path"]),
            "since_ts": state.get("wa_last_ts"),
            "pending_chats": list(grouped.values()),
            "pending_ai_commands": len(ai_commands),
        }

    def collect_ready_events(self, state, now_epoch):
        """Poll SQLite, update debounce buffer, and return ready (label, prompt) tuples."""
        grouped, latest_ts, ai_commands = self.poll_new(state)
        state_changed = False
        if latest_ts != state.get("wa_last_ts"):
            state["wa_last_ts"] = latest_ts
            state_changed = True

        ready = []
        # Execute user's own `/ai ...` commands IMMEDIATELY (0s debounce, never suppressed)
        for cmd in ai_commands:
            ready.append((f"WA:/ai:{cmd['name']}", build_whatsapp_ai_command_prompt(cmd, self.cfg)))

        for jid, bundle in grouped.items():
            if jid not in self.debounce_buf:
                self.debounce_buf[jid] = {"bundle": bundle, "last_seen_epoch": now_epoch}
            else:
                self.debounce_buf[jid]["bundle"]["messages"].extend(bundle["messages"])
                self.debounce_buf[jid]["bundle"]["urgent"] = (
                    self.debounce_buf[jid]["bundle"]["urgent"] or bundle["urgent"]
                )
                self.debounce_buf[jid]["bundle"]["ai_ping"] = (
                    self.debounce_buf[jid]["bundle"].get("ai_ping", False) or bundle.get("ai_ping", False)
                )
                self.debounce_buf[jid]["last_seen_epoch"] = now_epoch

        ready_jids = []
        for jid, entry in self.debounce_buf.items():
            b = entry["bundle"]
            wait_s = (
                0
                if b.get("ai_ping")
                else (
                    self.cfg.get("wa_group_debounce_seconds", 60)
                    if (b.get("is_group") and not b.get("urgent"))
                    else self.cfg["wa_debounce_seconds"]
                )
            )
            if (now_epoch - entry["last_seen_epoch"]) >= wait_s:
                ready_jids.append(jid)
        for jid in ready_jids:
            entry = self.debounce_buf.pop(jid)
            bundle = entry["bundle"]
            latest_msg_ts = bundle["messages"][-1]["ts"] if bundle.get("messages") else ""
            if not bundle.get("ai_ping") and _user_already_replied(self.cfg["wa_db_path"], jid, latest_msg_ts):
                print(
                    f"[event_watcher] WA suppressed (user already replied after {latest_msg_ts}): {bundle['name']}",
                    flush=True,
                )
                continue
            label_prefix = "WA:/ai-contact:" if bundle.get("ai_ping") else "WA:"
            ready.append((f"{label_prefix}{bundle['name']}", build_whatsapp_prompt(bundle, self.cfg)))

        return ready, state_changed
