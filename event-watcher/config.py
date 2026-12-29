"""Shared configuration, state persistence, rate-limiting, and filtering helpers."""
import datetime
import json
import os
import re
import time

HOME = os.path.expanduser("~")
CONFIG_DIR = os.environ.get("WATCHER_CONFIG_DIR", os.path.join(HOME, ".config", "paperstreet-watcher"))
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
STATE_PATH = os.path.join(CONFIG_DIR, "state.json")
USER_EMAIL = os.environ.get("USER_EMAIL", "you@example.com")


def _env_list(var_name, default_list):
    raw = os.environ.get(var_name, "").strip()
    if not raw:
        return list(default_list)
    return [x.strip() for x in raw.split(",") if x.strip()]


DEFAULT_CONFIG = {
    "mode": "ampia",
    "enabled_sources": ["whatsapp", "telegram_user", "gmail", "homeassistant", "frigate"],
    "ha_poll_seconds": 60,
    "ha_watch_entities": _env_list("HA_WATCH_ENTITIES", []),
    "frigate_poll_seconds": int(os.environ.get("FRIGATE_POLL_SECONDS", "10")),
    "frigate_camera_cooldown_seconds": int(os.environ.get("FRIGATE_COOLDOWN_SECONDS", "120")),
    "frigate_min_score": float(os.environ.get("FRIGATE_MIN_SCORE", "0.60")),
    "frigate_event_settle_seconds": int(os.environ.get("FRIGATE_EVENT_SETTLE_SECONDS", "5")),
    "frigate_known_entities_path": os.environ.get(
        "FRIGATE_KNOWN_ENTITIES_PATH", os.path.join(CONFIG_DIR, "known_entities.json")
    ),
    "frigate_known_refs_dir": os.environ.get(
        "FRIGATE_KNOWN_REFS_DIR", os.path.join(CONFIG_DIR, "known_refs")
    ),
    "agy_bin": os.path.join(HOME, ".local", "bin", "agy"),
    "workspace_dir": HOME,
    "wiki_dir": os.environ.get("WIKI_DIR", os.path.join(HOME, "knowledge-wiki")),
    "notify_script": os.environ.get("NOTIFY_SCRIPT", os.path.join(HOME, ".config", "paperstreet-telegram", "notify.py")),
    "model": os.environ.get("AGY_CRON_MODEL", ""),
    "effort": "low",
    "wa_db_path": os.environ.get("WA_DB_PATH", os.path.join(HOME, "whatsapp-store", "messages.db")),
    "wa_manifest_path": os.path.join(os.environ.get("WIKI_DIR", os.path.join(HOME, "knowledge-wiki")), "whatsapp_manifest.json"),
    "gmail_creds_path": os.path.join(HOME, ".google_workspace_mcp", "credentials", f"{USER_EMAIL}.json"),
    "gmail_manifest_path": os.path.join(os.environ.get("WIKI_DIR", os.path.join(HOME, "knowledge-wiki")), "gmail_manifest.json"),
    "wa_poll_seconds": int(os.environ.get("WA_POLL_SECONDS", "3")),
    "wa_debounce_seconds": int(os.environ.get("WA_DEBOUNCE_SECONDS", "15")),
    "wa_group_debounce_seconds": int(os.environ.get("WA_GROUP_DEBOUNCE_SECONDS", "60")),
    "gmail_poll_seconds": int(os.environ.get("GMAIL_POLL_SECONDS", "60")),
    "max_triggers_per_hour": int(os.environ.get("MAX_TRIGGERS_PER_HOUR", "12")),
    "max_triggers_per_day": int(os.environ.get("MAX_TRIGGERS_PER_DAY", "60")),
    "gmail_query": "newer_than:1d -category:promotions -category:social -category:updates -in:spam -in:trash",
    "vip_jids": _env_list("WA_VIP_JIDS", []),
    "ignored_jids": _env_list("WA_IGNORED_JIDS", []),
    "wa_enable_send": os.environ.get("WA_ENABLE_SEND", "false").lower() == "true",
    "wa_trusted_jids": _env_list("WA_TRUSTED_JIDS", []),
    "tg_user_db_path": os.environ.get("TG_USER_DB_PATH", "/home/paperstreet/tg-user-store/messages.db"),
    "tg_user_enable_send": os.environ.get("TG_USER_ENABLE_SEND", "false").lower() == "true",
    "tg_user_trusted_peers": _env_list("TG_USER_TRUSTED_PEERS", []),
    "tg_user_ignored_peers": _env_list("TG_USER_IGNORED_PEERS", []),
    "vip_senders": _env_list("VIP_SENDERS", []),
    "urgent_keywords": _env_list(
        "URGENT_KEYWORDS",
        ["urgent", "deadline", "invoice", "legal", "bank", "school", "tax"],
    ),
    "noise_subject_patterns": [
        r"\b(otp|login code|verification code|codice di verifica|codice di accesso|one-time|2fa|security code)\b",
        r"\b(unsubscribe|newsletter|digest|weekly summary|promozione|offerta speciale)\b",
        r"\b(receipt for your payment|ordine confermato|spedizione in corso|tracking)\b",
    ],
    "noise_sender_patterns": [
        r"no-?reply@",
        r"noreply@",
        r"notifications?@",
        r"mailer-daemon@",
        r"donotreply@",
    ],
}

TRIVIAL_WA_RE = re.compile(
    r"^[\s\.,!?\-_:;()'\"👍👌🙏❤️😂🤣😊😁👋🙌🎉✅❌✨🔥💯😘🥰😍🤗👏]+$"
    r"|^(ok|okay|va bene|bene|grazie|grazie mille|perfetto|si|sì|no|ciao|buongiorno|buonasera|notte|buonanotte|a dopo|a presto|top|ottimo|ricevuto|capito|fatto|certo|esatto|bravo|brava)[.!?\s👍👌🙏❤️]*$",
    re.IGNORECASE,
)


def now_iso():
    """Return local ISO timestamp with space separator matching Go/SQLite format."""
    return datetime.datetime.now().astimezone().isoformat(sep=" ", timespec="seconds")


def load_json(path, default):
    if not path or not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.chmod(path, 0o600)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(load_json(CONFIG_PATH, {}))
    return cfg


def load_state():
    return load_json(
        STATE_PATH,
        {
            "wa_last_ts": now_iso(),
            "gmail_seen_threads": [],
            "trigger_timestamps": [],
        },
    )


def can_trigger(state, cfg):
    now = time.time()
    recent = [t for t in state.get("trigger_timestamps", []) if now - t < 86400]
    state["trigger_timestamps"] = recent
    last_hour = [t for t in recent if now - t < 3600]
    if len(recent) >= cfg["max_triggers_per_day"]:
        return False, f"daily cap reached ({len(recent)}/{cfg['max_triggers_per_day']})"
    if len(last_hour) >= cfg["max_triggers_per_hour"]:
        return False, f"hourly cap reached ({len(last_hour)}/{cfg['max_triggers_per_hour']})"
    return True, "ok"


def record_trigger(state):
    state.setdefault("trigger_timestamps", []).append(time.time())


def is_trivial_wa_message(text):
    t = (text or "").strip()
    return len(t) < 4 or bool(TRIVIAL_WA_RE.match(t))


def has_urgent_keyword(text, cfg):
    low = (text or "").lower()
    return any(k.lower() in low for k in cfg.get("urgent_keywords", []))


def is_vip_sender(sender, cfg):
    low = (sender or "").lower()
    return any(v.lower() in low for v in cfg.get("vip_senders", []))


def is_noise_email(sender, subject, has_list_unsubscribe, cfg):
    if is_vip_sender(sender, cfg) or has_urgent_keyword(subject, cfg):
        return False
    if has_list_unsubscribe:
        return True
    for pat in cfg.get("noise_subject_patterns", []):
        if re.search(pat, subject or "", re.IGNORECASE):
            return True
    for pat in cfg.get("noise_sender_patterns", []):
        if re.search(pat, sender or "", re.IGNORECASE):
            return True
    return False
