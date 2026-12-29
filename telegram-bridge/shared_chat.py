#!/usr/bin/env python3
"""Cross-container 2-way shared chat store & Telegram mirror for AGY (Web + Android + Telegram)."""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import json
import os
import sys

CONFIG_DIR = os.environ.get("TELEGRAM_CONFIG_DIR") or os.path.expanduser("~/.config/paperstreet-telegram")
SHARED_CHAT_PATH = os.path.join(CONFIG_DIR, "mobile_chat.json")
SHARED_LOCK_PATH = os.path.join(CONFIG_DIR, "mobile_chat.lock")
TG_CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")


@contextlib.contextmanager
def _file_lock():
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(SHARED_LOCK_PATH, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _read_unlocked() -> dict:
    default = {
        "conversation_id": None,
        "next_id": 1,
        "turns_since_reset": 0,
        "last_activity_ts": None,
        "messages": [],
    }
    if not os.path.isfile(SHARED_CHAT_PATH):
        return default
    try:
        with open(SHARED_CHAT_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return default
        data.setdefault("conversation_id", None)
        data.setdefault("next_id", 1)
        data.setdefault("turns_since_reset", 0)
        data.setdefault("last_activity_ts", None)
        data.setdefault("messages", [])
        return data
    except Exception:
        return default


def _write_unlocked(data: dict) -> None:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = SHARED_CHAT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SHARED_CHAT_PATH)


def get_shared_conversation_id(auto_reset_max_turns: int = 40) -> str | None:
    with _file_lock():
        chat = _read_unlocked()
        cid = chat.get("conversation_id")
        if cid and auto_reset_max_turns > 0 and int(chat.get("turns_since_reset", 0)) >= auto_reset_max_turns:
            chat["conversation_id"] = None
            chat["turns_since_reset"] = 0
            _write_unlocked(chat)
            print(
                f"[shared_chat] Auto-reset conversation_id after {auto_reset_max_turns} turns (0 tokens)",
                file=sys.stderr,
                flush=True,
            )
            return None
        return cid


def reset_shared_conversation() -> None:
    with _file_lock():
        chat = _read_unlocked()
        chat["conversation_id"] = None
        chat["turns_since_reset"] = 0
        _write_unlocked(chat)


def maybe_auto_reset_shared_conversation(
    min_idle_hours: float = 4.0,
    max_turns: int = 40,
) -> tuple[bool, str]:
    """Zero-token nightly/idle session reset. Preserves visible UI history, clears model conversation_id."""
    now = datetime.datetime.now().astimezone()
    with _file_lock():
        chat = _read_unlocked()
        cid = chat.get("conversation_id")
        if not cid:
            return False, "No active conversation_id (already clean)"

        turns = int(chat.get("turns_since_reset", 0))
        last_ts_str = chat.get("last_activity_ts")
        if not last_ts_str:
            msgs = chat.get("messages") or []
            if msgs and isinstance(msgs[-1], dict):
                last_ts_str = msgs[-1].get("ts")

        idle_hours = None
        if last_ts_str:
            try:
                last_dt = datetime.datetime.fromisoformat(last_ts_str)
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=now.tzinfo)
                idle_hours = (now - last_dt).total_seconds() / 3600.0
            except Exception:
                idle_hours = None

        reason = None
        if turns >= max_turns:
            reason = f"turns={turns} >= {max_turns}"
        elif idle_hours is None or idle_hours >= min_idle_hours:
            idle_label = "unknown" if idle_hours is None else f"{idle_hours:.1f}h"
            reason = f"idle={idle_label} >= {min_idle_hours}h"

        if not reason:
            return False, f"Active conversation kept (turns={turns}, idle={idle_hours:.1f}h < {min_idle_hours}h)"

        chat["conversation_id"] = None
        chat["turns_since_reset"] = 0
        _write_unlocked(chat)
        return True, f"Reset conversation_id ({reason}); UI history preserved ({len(chat.get('messages') or [])} msgs)"


def append_shared_turn(
    user_text: str,
    reply_text: str,
    new_conv_id: str | None,
    audio_id: str | None = None,
    source: str = "web",
) -> tuple[int, str]:
    now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    with _file_lock():
        chat = _read_unlocked()
        uid = int(chat.get("next_id", 1))
        aid = uid + 1
        chat["next_id"] = aid + 1
        if new_conv_id:
            if new_conv_id != chat.get("conversation_id"):
                chat["turns_since_reset"] = 1
            else:
                chat["turns_since_reset"] = int(chat.get("turns_since_reset", 0)) + 1
            chat["conversation_id"] = new_conv_id
        else:
            chat["turns_since_reset"] = int(chat.get("turns_since_reset", 0)) + 1
        chat["last_activity_ts"] = now_iso
        msgs = chat.setdefault("messages", [])
        msgs.append({
            "id": uid,
            "role": "user",
            "text": user_text,
            "audio_id": None,
            "source": source,
            "ts": now_iso,
        })
        msgs.append({
            "id": aid,
            "role": "assistant",
            "text": reply_text,
            "audio_id": audio_id,
            "source": source,
            "ts": now_iso,
        })
        if len(msgs) > 200:
            chat["messages"] = msgs[-200:]
        _write_unlocked(chat)
        return aid, now_iso


def mirror_to_telegram(user_text: str, reply_text: str, source_label: str = "Web/App") -> None:
    """Best-effort mirror of a Web/Mobile AGY turn to the owner's Telegram bot chat (0 AI tokens)."""
    try:
        if not os.path.isfile(TG_CONFIG_PATH):
            return
        with open(TG_CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        token = cfg.get("bot_token")
        chat_id = cfg.get("allowed_chat_id")
        if not token or not chat_id:
            return
        tg_dir = os.path.dirname(os.path.abspath(__file__))
        if tg_dir not in sys.path:
            sys.path.insert(0, tg_dir)
        from notify import tg_call
        from tg_format import send_formatted_message

        u_short = (user_text or "").strip()
        if len(u_short) > 600:
            u_short = u_short[:600] + "…"
        msg = f"💬 **[{source_label}] You:** {u_short}\n\n🤖 **PaperStreetAI:**\n{(reply_text or '').strip()}"
        send_formatted_message(tg_call, token, chat_id, msg, timeout=15)
    except Exception as exc:
        print(f"[shared_chat] Telegram mirror warning: {exc}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="PaperStreetAI shared chat store utilities (0 AI tokens)")
    parser.add_argument("--auto-reset", action="store_true", help="Reset conversation_id if idle or max turns reached")
    parser.add_argument("--min-idle-hours", type=float, default=4.0, help="Idle hours threshold (default: 4.0)")
    parser.add_argument("--max-turns", type=int, default=40, help="Max turns threshold (default: 40)")
    args = parser.parse_args()

    if args.auto_reset:
        did_reset, detail = maybe_auto_reset_shared_conversation(
            min_idle_hours=args.min_idle_hours,
            max_turns=args.max_turns,
        )
        print(f"[shared_chat] auto-reset={'YES' if did_reset else 'NO'}: {detail}", flush=True)
    else:
        print(f"[shared_chat] cid={get_shared_conversation_id()}", flush=True)
