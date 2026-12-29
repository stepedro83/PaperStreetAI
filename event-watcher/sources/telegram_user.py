"""Read-Only DM-Only Telegram User SQLite event source with debounce & /ai support."""
import os
import sqlite3

from config import has_urgent_keyword, is_trivial_wa_message, now_iso
from triggers import build_telegram_user_ai_command_prompt, build_telegram_user_prompt


def _load_quoted_message(db_path, chat_id, quoted_id):
    if not quoted_id or not os.path.exists(db_path):
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT id, timestamp, is_from_me, substr(content, 1, 600), "
                "coalesce(media_type, ''), coalesce(filename, '') "
                "FROM messages WHERE id = ? AND chat_id = ? LIMIT 1",
                (quoted_id, chat_id),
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
            "ts": str(ts),
            "from_me": bool(from_me),
            "media_type": mtype,
            "filename": fname,
            "text": body,
        }
    except Exception:
        return None


def _load_recent_chat_context(db_path, chat_id, limit=15):
    if not os.path.exists(db_path):
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT id, timestamp, is_from_me, substr(content, 1, 400), "
                "coalesce(media_type, ''), coalesce(filename, '') "
                "FROM messages WHERE chat_id = ? "
                "ORDER BY timestamp DESC LIMIT ?",
                (chat_id, limit),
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
                out.append({"ts": str(ts), "from_me": bool(from_me), "text": body})
        return out
    except Exception:
        return []


def _user_already_replied(db_path, chat_id, latest_incoming_ts):
    if not os.path.exists(db_path) or not latest_incoming_ts:
        return False
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT MAX(timestamp) FROM messages WHERE chat_id = ? AND is_from_me = 1",
                (chat_id,),
            ).fetchone()
            last_me = row[0] if row and row[0] else ""
            return bool(last_me and last_me >= latest_incoming_ts)
        finally:
            conn.close()
    except Exception:
        return False


def _is_trusted_peer(chat_id, username, phone, trusted_list):
    if not trusted_list:
        return False
    cands = {
        str(chat_id).lower().strip(),
        str(username or "").lower().strip().lstrip("@"),
        str(phone or "").lower().strip().lstrip("+"),
    }
    cands.discard("")
    for raw in trusted_list:
        tok = raw.lower().strip().lstrip("@+")
        if tok and tok in cands:
            return True
    return False


class TelegramUserSource:
    name = "telegram_user"

    def __init__(self, cfg):
        self.cfg = cfg
        self.debounce_buf = {}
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
        db_path = self.cfg.get("tg_user_db_path", "/home/paperstreet/tg-user-store/messages.db")
        if not os.path.exists(db_path):
            return {}, state.get("tg_user_last_ts", now_iso()), []

        sig = self._db_signature(db_path)
        if sig == self._last_db_sig:
            return {}, state.get("tg_user_last_ts", now_iso()), []
        self._last_db_sig = sig

        since_ts = state.get("tg_user_last_ts") or now_iso()
        trusted_list = self.cfg.get("tg_user_trusted_peers", [])
        ignored = set(self.cfg.get("tg_user_ignored_peers", []))

        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                chats_meta = {
                    str(r[0]): {"name": r[1] or str(r[0]), "username": r[2] or "", "phone": r[3] or "", "archived": bool(r[4])}
                    for r in conn.execute("SELECT chat_id, name, username, phone, is_archived FROM chats").fetchall()
                }
                rows = conn.execute(
                    "SELECT id, chat_id, timestamp, is_from_me, substr(content, 1, 500), "
                    "coalesce(media_type, ''), coalesce(filename, ''), coalesce(quoted_id, 0) "
                    "FROM messages WHERE timestamp > ? "
                    "AND (content != '' OR media_type IN ('image', 'document', 'audio')) "
                    "ORDER BY timestamp ASC LIMIT 100",
                    (since_ts,),
                ).fetchall()
            finally:
                conn.close()
        except Exception:
            return {}, since_ts, []

        latest_ts = since_ts
        grouped = {}
        ai_commands = []

        for msg_id, chat_id, ts, is_from_me, content, media_type, filename, quoted_id in rows:
            cid = str(chat_id)
            ts_str = str(ts)
            if ts_str > latest_ts:
                latest_ts = ts_str
            meta = chats_meta.get(cid, {"name": cid, "username": "", "phone": "", "archived": False})
            chat_name = meta["name"]

            if is_from_me:
                stripped = (content or "").strip()
                low_s = stripped.lower()
                if low_s.startswith("/ai ") or low_s.startswith("/ai\n") or low_s == "/ai":
                    cmd_text = stripped[3:].strip()
                    quoted_msg = _load_quoted_message(db_path, cid, quoted_id) if quoted_id else None
                    print(f"[event_watcher] TG /ai self-command in {chat_name}: {cmd_text[:80]}", flush=True)
                    ai_commands.append(
                        {
                            "chat_id": cid,
                            "name": chat_name,
                            "ts": ts_str,
                            "command": cmd_text or "Analizza il messaggio citato o gli ultimi messaggi e proponi cosa fare.",
                            "quoted_message": quoted_msg,
                            "context": _load_recent_chat_context(db_path, cid, limit=15),
                        }
                    )
                continue

            if cid in ignored or meta["archived"]:
                continue

            has_rich_media = media_type in ("image", "document", "audio")
            display_content = content or ""
            if has_rich_media:
                tag = f"[media: {media_type} {filename or 'file'} | msg_id={msg_id}]"
                display_content = f"{tag} {display_content}".strip()

            trusted = _is_trusted_peer(cid, meta["username"], meta["phone"], trusted_list)
            low_c = display_content.strip().lower()
            is_ai_ping = trusted and (low_c.startswith("/ai ") or low_c.startswith("/ai\n") or low_c == "/ai")
            urgent = has_urgent_keyword(display_content, self.cfg) or is_ai_ping
            if not has_rich_media and not urgent and not is_ai_ping and is_trivial_wa_message(display_content):
                continue

            grouped.setdefault(
                cid,
                {
                    "chat_id": cid,
                    "name": chat_name,
                    "urgent": False,
                    "trusted": trusted,
                    "ai_ping": False,
                    "messages": [],
                },
            )
            grouped[cid]["messages"].append({"ts": ts_str, "text": display_content})
            if urgent:
                grouped[cid]["urgent"] = True
            if is_ai_ping:
                grouped[cid]["ai_ping"] = True

        return grouped, latest_ts, ai_commands

    def dry_run(self, state):
        db_path = self.cfg.get("tg_user_db_path", "/home/paperstreet/tg-user-store/messages.db")
        grouped, _, ai_commands = self.poll_new(state)
        return {
            "db_exists": os.path.exists(db_path),
            "since_ts": state.get("tg_user_last_ts"),
            "pending_chats": list(grouped.values()),
            "pending_ai_commands": len(ai_commands),
        }

    def collect_ready_events(self, state, now_epoch):
        grouped, latest_ts, ai_commands = self.poll_new(state)
        state_changed = False
        if latest_ts != state.get("tg_user_last_ts"):
            state["tg_user_last_ts"] = latest_ts
            state_changed = True

        ready = []
        for cmd in ai_commands:
            ready.append((f"TG:/ai:{cmd['name']}", build_telegram_user_ai_command_prompt(cmd, self.cfg)))

        for cid, bundle in grouped.items():
            if cid not in self.debounce_buf:
                self.debounce_buf[cid] = {"bundle": bundle, "last_seen_epoch": now_epoch}
            else:
                self.debounce_buf[cid]["bundle"]["messages"].extend(bundle["messages"])
                self.debounce_buf[cid]["bundle"]["urgent"] = (
                    self.debounce_buf[cid]["bundle"]["urgent"] or bundle["urgent"]
                )
                self.debounce_buf[cid]["bundle"]["ai_ping"] = (
                    self.debounce_buf[cid]["bundle"].get("ai_ping", False) or bundle.get("ai_ping", False)
                )
                self.debounce_buf[cid]["last_seen_epoch"] = now_epoch

        ready_ids = []
        for cid, entry in self.debounce_buf.items():
            wait_s = 0 if entry["bundle"].get("ai_ping") else self.cfg["wa_debounce_seconds"]
            if (now_epoch - entry["last_seen_epoch"]) >= wait_s:
                ready_ids.append(cid)

        db_path = self.cfg.get("tg_user_db_path", "/home/paperstreet/tg-user-store/messages.db")
        for cid in ready_ids:
            bundle = self.debounce_buf.pop(cid)["bundle"]
            latest_msg_ts = bundle["messages"][-1]["ts"] if bundle.get("messages") else ""
            if not bundle.get("ai_ping") and _user_already_replied(db_path, cid, latest_msg_ts):
                continue
            label_prefix = "TG:/ai-contact:" if bundle.get("ai_ping") else "TG:"
            ready.append((f"{label_prefix}{bundle['name']}", build_telegram_user_prompt(bundle, self.cfg)))

        return ready, state_changed
