#!/usr/bin/env python3
"""Minimal Telegram notifier, file sender & chat_id discovery helper for paperstreet-ai.

Usage:
  notify.py --discover
  notify.py --send <message>
  notify.py --send-file <file_path> [caption]
"""
import datetime
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.request
import uuid

CONFIG_DIR = os.environ.get("TELEGRAM_CONFIG_DIR", os.path.expanduser("~/.config/paperstreet-telegram"))
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
STATE_PATH = os.path.join(CONFIG_DIR, "state.json")
PENDING_CTX_PATH = os.path.join(CONFIG_DIR, "pending_context.json")
PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tg_format import send_formatted_message


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def tg_call(token, method, payload=None, timeout=20):
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def tg_upload_file(token, chat_id, file_path, caption=None, timeout=60):
    file_path = os.path.expanduser(file_path)
    if not os.path.isfile(file_path):
        raise FileNotFoundError(f"File not found: {file_path}")

    ext = os.path.splitext(file_path)[1].lower()
    is_photo = ext in PHOTO_EXTS and os.path.getsize(file_path) < 9_500_000
    method = "sendPhoto" if is_photo else "sendDocument"
    field_name = "photo" if is_photo else "document"
    filename = os.path.basename(file_path)
    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"

    boundary = f"----PaperStreet{uuid.uuid4().hex}"
    parts = []

    def add_field(name, value):
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )

    add_field("chat_id", str(chat_id))
    if caption:
        add_field("caption", caption[:1024])

    with open(file_path, "rb") as f:
        file_bytes = f.read()

    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("utf-8")
        + file_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    url = f"https://api.telegram.org/bot{token}/{method}"
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def record_pending_context(text):
    """Append proactive notification to dedicated pending_context.json (no race with state.json)."""
    pending = load_json(PENDING_CTX_PATH, [])
    if not isinstance(pending, list):
        pending = []
    pending.append({
        "id": uuid.uuid4().hex[:12],
        "sent_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "text": text,
    })
    save_json(PENDING_CTX_PATH, pending[-10:])


def main():
    cfg = load_json(CONFIG_PATH, {})
    token = cfg["bot_token"]

    if len(sys.argv) >= 2 and sys.argv[1] == "--discover":
        me = tg_call(token, "getMe")
        updates = tg_call(token, "getUpdates", {"limit": 20})
        chats = []
        for u in updates.get("result", []):
            msg = u.get("message") or u.get("edited_message") or {}
            chat = msg.get("chat")
            if chat and chat.get("id") not in [c["id"] for c in chats]:
                chats.append({
                    "id": chat.get("id"),
                    "username": chat.get("username"),
                    "first_name": chat.get("first_name"),
                    "type": chat.get("type"),
                })
        if len(chats) == 1 and cfg.get("allowed_chat_id") is None:
            cfg["allowed_chat_id"] = chats[0]["id"]
            save_json(CONFIG_PATH, cfg)
        print(json.dumps({
            "bot": me.get("result", {}).get("username"),
            "chats_found": chats,
            "allowed_chat_id": cfg.get("allowed_chat_id"),
        }, indent=2))
        return

    if len(sys.argv) >= 3 and sys.argv[1] == "--send":
        chat_id = cfg.get("allowed_chat_id")
        if not chat_id:
            print("ERROR: allowed_chat_id not set.", file=sys.stderr)
            sys.exit(1)
        text = " ".join(sys.argv[2:])
        res = send_formatted_message(tg_call, token, chat_id, text, timeout=20)
        record_pending_context(text)
        print(json.dumps({"ok": (res or {}).get("ok"), "message_id": (res or {}).get("result", {}).get("message_id")}))
        return

    if len(sys.argv) >= 3 and sys.argv[1] == "--send-file":
        chat_id = cfg.get("allowed_chat_id")
        if not chat_id:
            print("ERROR: allowed_chat_id not set.", file=sys.stderr)
            sys.exit(1)
        file_path = sys.argv[2]
        caption = " ".join(sys.argv[3:]) if len(sys.argv) > 3 else None
        res = tg_upload_file(token, chat_id, file_path, caption=caption)
        record_pending_context(f"[Allegato inviato: {os.path.basename(file_path)}] {caption or ''}".strip())
        print(json.dumps({"ok": res.get("ok"), "message_id": res.get("result", {}).get("message_id")}))
        return

    print("Usage: notify.py --discover | --send <message> | --send-file <file_path> [caption]")


if __name__ == "__main__":
    main()
