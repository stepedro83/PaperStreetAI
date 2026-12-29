#!/usr/bin/env python3
"""1-tap Telegram inline confirmation helper for outbound non-whitelisted messages.

Pure Python stdlib, zero external dependencies.
Uses HMAC-SHA256 tokens signed with SEND_CONFIRM_SECRET (held strictly by
telegram-bridge in memory, telegram-user-bridge, and whatsapp-bridge — NEVER
exposed to dashboard, cron, event-watcher, or LLM subprocesses).

Canonical signed payload (identical across Python & Go bridges):
    "{channel}|{recipient}|{sha256_hex(message.strip())}|{nonce}|{expires_ts}"
Token wire format:
    "{expires_ts}:{nonce}:{hmac_hex}"
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
import urllib.request
from typing import Any

_REQ_ID_RE = re.compile(r"^[0-9a-f]{12}$")


def get_confirm_ttl_minutes() -> int:
    try:
        val = int(os.environ.get("SEND_CONFIRM_TTL_MINUTES", "10") or "10")
    except ValueError:
        val = 10
    return max(1, min(120, val))


def get_telegram_config_dir() -> str:
    return os.environ.get("TELEGRAM_CONFIG_DIR", os.path.expanduser("~/.config/paperstreet-telegram"))


def _pending_dir() -> str:
    d = os.path.join(get_telegram_config_dir(), "pending_sends")
    os.makedirs(d, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _prune_expired(pdir: str, now_ts: float) -> None:
    try:
        for fn in os.listdir(pdir):
            if not fn.endswith(".json"):
                continue
            path = os.path.join(pdir, fn)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if float(data.get("expires_at") or 0) < now_ts:
                    os.unlink(path)
            except Exception:
                try:
                    if now_ts - os.path.getmtime(path) > 7200:
                        os.unlink(path)
                except OSError:
                    pass
    except OSError:
        pass


def make_confirm_token(
    secret: str,
    channel: str,
    recipient: str,
    message: str,
    ttl_minutes: int | None = None,
) -> str:
    if not secret:
        raise ValueError("SEND_CONFIRM_SECRET is empty")
    ttl = ttl_minutes if ttl_minutes is not None else get_confirm_ttl_minutes()
    ttl = max(1, min(120, int(ttl)))
    expires_ts = int(time.time()) + ttl * 60
    nonce = secrets.token_hex(8)
    msg_hash = hashlib.sha256((message or "").strip().encode("utf-8")).hexdigest()
    payload = f"{channel}|{recipient.strip()}|{msg_hash}|{nonce}|{expires_ts}"
    sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{expires_ts}:{nonce}:{sig}"


def _tg_send_inline(bot_token: str, chat_id: Any, text: str, req_id: str) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    body = {
        "chat_id": chat_id,
        "text": text[:3900],
        "reply_markup": {
            "inline_keyboard": [
                [
                    {"text": "✅ Conferma invio", "callback_data": f"confirm_send:{req_id}"},
                    {"text": "❌ Annulla", "callback_data": f"cancel_send:{req_id}"},
                ]
            ]
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def queue_pending_send(
    channel: str,
    recipient: str,
    message: str,
    recipient_label: str = "",
    reply_to: int | None = None,
) -> dict[str, Any]:
    if channel not in ("telegram", "whatsapp"):
        return {"ok": False, "error": f"Unsupported channel: {channel}"}

    cfg_path = os.path.join(get_telegram_config_dir(), "config.json")
    try:
        with open(cfg_path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    except Exception as exc:
        return {"ok": False, "error": f"Telegram config unavailable for 1-tap confirmation: {exc}"}

    bot_token = (cfg.get("bot_token") or "").strip()
    allowed_chat_id = cfg.get("allowed_chat_id")
    if not bot_token or not allowed_chat_id:
        return {"ok": False, "error": "bot_token or allowed_chat_id missing in Telegram config.json"}

    now_ts = time.time()
    ttl = get_confirm_ttl_minutes()
    pdir = _pending_dir()
    _prune_expired(pdir, now_ts)

    req_id = secrets.token_hex(6)
    rec_clean = str(recipient).strip()
    msg_clean = (message or "").strip()
    record = {
        "id": req_id,
        "channel": channel,
        "recipient": rec_clean,
        "recipient_label": (recipient_label or "").strip(),
        "message": msg_clean,
        "reply_to": int(reply_to) if reply_to else None,
        "created_at": int(now_ts),
        "expires_at": int(now_ts) + ttl * 60,
        "ttl_minutes": ttl,
    }
    path = os.path.join(pdir, f"{req_id}.json")
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(record, fh, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)

    channel_label = "Telegram DM" if channel == "telegram" else "WhatsApp"
    display = f"{recipient_label} ({rec_clean})" if recipient_label and recipient_label != rec_clean else rec_clean
    preview = msg_clean if len(msg_clean) <= 1000 else msg_clean[:1000] + "…"
    prompt_text = (
        f"✉️ Conferma invio ({channel_label})\n"
        f"Destinatario: {display}\n"
        f"Messaggio:\n{preview}\n\n"
        f"⏱ Valido per {ttl} min"
    )
    try:
        tg_res = _tg_send_inline(bot_token, allowed_chat_id, prompt_text, req_id)
        if not tg_res.get("ok"):
            os.unlink(path)
            return {"ok": False, "error": f"Telegram API rejected confirmation prompt: {tg_res}"}
    except Exception as exc:
        try:
            os.unlink(path)
        except OSError:
            pass
        return {"ok": False, "error": f"Failed to send 1-tap confirmation on Telegram: {exc}"}

    return {
        "ok": False,
        "pending_confirmation": True,
        "request_id": req_id,
        "expires_in_minutes": ttl,
        "message": (
            f"Richiesta di conferma 1-tap inviata su Telegram per {display} ({channel_label}), "
            f"valida {ttl} min. Attendi che l'utente prema ✅ Conferma invio (non chiedere di modificare .env)."
        ),
    }


def consume_pending_send(req_id: str) -> tuple[dict[str, Any] | None, str]:
    rid = (req_id or "").strip().lower()
    if not _REQ_ID_RE.fullmatch(rid):
        return None, "not_found"
    pdir = _pending_dir()
    path = os.path.join(pdir, f"{rid}.json")
    if not os.path.isfile(path):
        return None, "not_found"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        return None, "not_found"
    try:
        os.unlink(path)
    except OSError:
        return None, "not_found"
    if time.time() > float(data.get("expires_at") or 0):
        return None, "expired"
    return data, "ok"
