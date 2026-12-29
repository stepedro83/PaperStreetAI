#!/usr/bin/env python3
"""Modular Zero-Token Real-Time Event Watcher for Antigravity (agy).

Pluggable sources live under `event-watcher/sources/`:
  - WhatsAppSource : SQLite poller with short per-chat debounce (near real-time).
  - GmailSource    : OAuth2 REST poller with zero-token noise/OTP preflight.

Usage:
  python3 event_watcher.py             # Continuous daemon (Docker / systemd)
  python3 event_watcher.py --dry-run   # Single preflight pass, 0 LLM calls
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import CONFIG_DIR, STATE_PATH, can_trigger, load_config, load_state, record_trigger, save_json
from sources.frigate import FrigateSource
from sources.gmail import GmailSource
from sources.homeassistant import HomeAssistantSource
from sources.telegram_user import TelegramUserSource
from sources.whatsapp import WhatsAppSource
from triggers import trigger_agy, trigger_dashboard_trusted

SOURCE_REGISTRY = {
    "whatsapp": WhatsAppSource,
    "telegram_user": TelegramUserSource,
    "gmail": GmailSource,
    "homeassistant": HomeAssistantSource,
    "frigate": FrigateSource,
}


def build_sources(cfg):
    enabled = cfg.get("enabled_sources", ["whatsapp", "telegram_user", "gmail", "homeassistant", "frigate"])
    return [SOURCE_REGISTRY[name](cfg) for name in enabled if name in SOURCE_REGISTRY]


def main():
    parser = argparse.ArgumentParser(description="Modular WhatsApp + Gmail event watcher for Antigravity")
    parser.add_argument("--dry-run", action="store_true", help="Single preflight check without calling agy or writing state")
    args = parser.parse_args()

    cfg = load_config()
    state = load_state()
    sources = build_sources(cfg)

    if args.dry_run:
        allowed, reason = can_trigger(state, cfg)
        report = {
            "mode": cfg["mode"],
            "dry_run": True,
            "rate_limit": {"allowed": allowed, "reason": reason},
            "sources": {src.name: src.dry_run(state) for src in sources},
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    src_names = ", ".join(s.name for s in sources)
    print(
        f"[event_watcher] Started (mode={cfg['mode']}, sources=[{src_names}], "
        f"wa_poll={cfg['wa_poll_seconds']}s, wa_debounce={cfg['wa_debounce_seconds']}s, "
        f"gmail_poll={cfg['gmail_poll_seconds']}s)",
        flush=True,
    )

    os.makedirs(CONFIG_DIR, exist_ok=True)
    heartbeat_path = os.path.join(CONFIG_DIR, "heartbeat")

    while True:
        try:
            with open(heartbeat_path, "w", encoding="utf-8") as hb:
                hb.write(str(int(time.time())))

            now_epoch = time.time()
            for src in sources:
                try:
                    ready_events, dirty = src.collect_ready_events(state, now_epoch)
                    if dirty:
                        save_json(STATE_PATH, state)
                    for label, prompt in ready_events:
                        is_user_cmd = (
                            label.startswith("WA:/ai:")
                            or label.startswith("WA:/ai-contact:")
                            or label.startswith("TG:/ai:")
                            or label.startswith("TG:/ai-contact:")
                        )
                        is_frigate = label.startswith("Frigate:")
                        if not is_user_cmd and not is_frigate:
                            allowed, reason = can_trigger(state, cfg)
                            if not allowed:
                                print(f"[event_watcher] Skipping {label}: {reason}", flush=True)
                                continue
                        if not is_user_cmd and not is_frigate:
                            record_trigger(state)
                            save_json(STATE_PATH, state)
                        if is_user_cmd:
                            print(f"[event_watcher] Delegating trusted {label} to paperstreet-dashboard", flush=True)
                            rc, _, err = trigger_dashboard_trusted(prompt, label=label)
                        else:
                            print(f"[event_watcher] Triggering agy for {label}", flush=True)
                            rc, _, err = trigger_agy(cfg, prompt)
                        if rc != 0:
                            print(f"[event_watcher] agy exit={rc} ({label}): {err[:400]}", file=sys.stderr, flush=True)
                except Exception as e:
                    print(f"[event_watcher] Source '{src.name}' error: {e}", file=sys.stderr, flush=True)

        except Exception as e:
            print(f"[event_watcher] Loop error: {e}", file=sys.stderr, flush=True)

        time.sleep(cfg["wa_poll_seconds"])


if __name__ == "__main__":
    main()
