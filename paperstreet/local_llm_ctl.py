#!/usr/bin/env python3
"""Wake-on-LAN & live health helper for a local OpenAI-compatible GPU LLM server.

Zero external dependencies (stdlib only). All host/network settings are driven by
environment variables or the JSON file pointed to by `LLM_ROUTING_CONFIG`:
  - LLM_SERVER_ADDRESS       Host, `host:port`, or full base URL (default: unset)
  - LLM_SERVER_PORT          Port when address omits one (default: 8080)
  - LLM_SERVER_MAC           MAC address for Wake-on-LAN (default: unset)
  - LLM_SERVER_API_KEY       Optional Bearer token (falls back to OPENAI_API_KEY)
  - LLM_SERVER_BROADCAST_IPS Comma-separated UDP broadcast IPs (default: 255.255.255.255)
  - LLM_LOCAL_MODEL          Default local model id (falls back to OLLAMA_MODEL)
  - LLM_CLOUD_MODEL          Default cloud fallback model id (falls back to LLM_MODEL)
  - LLM_ROUTING_CONFIG       Path to routing JSON file
  - WOL_RELAY_URL            Optional host-network HTTP WoL relay URL

Usage:
    python3 -m paperstreet.local_llm_ctl --status
    python3 -m paperstreet.local_llm_ctl --wake [--wait 40]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import time
import urllib.parse
import urllib.request

DEFAULT_ADDRESS = os.environ.get("LLM_SERVER_ADDRESS", "").strip()
DEFAULT_PORT = int(os.environ.get("LLM_SERVER_PORT", "8080") or "8080")
DEFAULT_MAC = os.environ.get("LLM_SERVER_MAC", "").strip()
DEFAULT_API_KEY = (
    os.environ.get("LLM_SERVER_API_KEY", "").strip()
    or os.environ.get("OPENAI_API_KEY", "").strip()
)
DEFAULT_BROADCAST_IPS = tuple(
    ip.strip()
    for ip in os.environ.get("LLM_SERVER_BROADCAST_IPS", "255.255.255.255").split(",")
    if ip.strip()
) or ("255.255.255.255",)
DEFAULT_LOCAL_MODEL = (
    os.environ.get("LLM_LOCAL_MODEL", "").strip()
    or os.environ.get("OLLAMA_MODEL", "").strip()
    or "local-model"
)
DEFAULT_CLOUD_MODEL = (
    os.environ.get("LLM_CLOUD_MODEL", "").strip()
    or os.environ.get("LLM_MODEL", "").strip()
    or "gemini-helium-medium"
)
DEFAULT_ROUTING_PATH = os.environ.get(
    "LLM_ROUTING_CONFIG",
    os.path.join(
        os.environ.get("TELEGRAM_CONFIG_DIR", os.path.expanduser("~/.config/paperstreet-telegram")),
        "llm_routing.json",
    ),
)

DEFAULT_ROUTING = {
    "agents_mode": "cloud",
    "backfill_mode": "auto",
    "local_model": DEFAULT_LOCAL_MODEL,
    "cloud_model": DEFAULT_CLOUD_MODEL,
    "llm_server_address": DEFAULT_ADDRESS,
    "llm_server_port": DEFAULT_PORT,
    "llm_server_mac": DEFAULT_MAC,
    "wol_enabled": True,
    "wol_wait_seconds": 35,
    "auto_suspend_minutes": 25,
}


def _build_models_url(address: str, port: int = DEFAULT_PORT) -> str:
    raw = (address or "").strip().rstrip("/")
    if not raw:
        return ""
    if raw.startswith("http://") or raw.startswith("https://"):
        parsed = urllib.parse.urlparse(raw)
        base = f"{parsed.scheme}://{parsed.netloc}"
        if not parsed.port and port:
            base = f"{parsed.scheme}://{parsed.hostname}:{port}"
        return f"{base}/v1/models"
    if ":" in raw and not raw.startswith("["):
        return f"http://{raw}/v1/models"
    return f"http://{raw}:{int(port)}/v1/models"


def load_routing(path: str | None = None) -> dict:
    cfg = dict(DEFAULT_ROUTING)
    p = path or DEFAULT_ROUTING_PATH
    if p and os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                cfg.update(data)
        except Exception:
            pass
    return cfg


def save_routing(data: dict, path: str | None = None) -> dict:
    p = path or DEFAULT_ROUTING_PATH
    cfg = load_routing(p)
    for k in DEFAULT_ROUTING:
        if k in data:
            cfg[k] = data[k]
    parent = os.path.dirname(p)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{p}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
    os.replace(tmp, p)
    return cfg


def send_wol(
    mac: str = DEFAULT_MAC,
    broadcast_ips: tuple[str, ...] | None = None,
) -> bool:
    clean = re.sub(r"[^0-9a-f]", "", (mac or "").lower())
    if len(clean) != 12:
        raise ValueError(f"Invalid or unset MAC address: {mac!r} (set LLM_SERVER_MAC)")
    # Prefer host-network WoL relay when running inside a Docker bridge container
    relay_url = os.environ.get("WOL_RELAY_URL", "http://host.docker.internal:8197/wake").strip()
    if relay_url:
        try:
            req = urllib.request.Request(
                relay_url,
                data=json.dumps({"mac": mac}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    if data.get("ok"):
                        return True
        except Exception:
            pass
    # Fallback: direct UDP broadcast (works when run directly on host)
    ips = broadcast_ips if broadcast_ips is not None else DEFAULT_BROADCAST_IPS
    payload = b"\xff" * 6 + bytes.fromhex(clean) * 16
    sent = False
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for ip in ips:
            for port in (9, 7):
                try:
                    sock.sendto(payload, (ip, port))
                    sent = True
                except OSError:
                    pass
    finally:
        sock.close()
    return sent


def check_online(
    address: str = DEFAULT_ADDRESS,
    port: int = DEFAULT_PORT,
    api_key: str | None = None,
    timeout: float = 1.8,
) -> dict:
    url = _build_models_url(address, port=port)
    if not url:
        return {
            "online": False,
            "url": "",
            "models": [],
            "error": "LLM_SERVER_ADDRESS not configured",
        }
    key = (api_key if api_key is not None else DEFAULT_API_KEY).strip()
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        models = [m.get("id") for m in (body.get("data") or []) if m.get("id")]
        return {"online": True, "url": url, "models": models, "error": None}
    except Exception as exc:
        return {"online": False, "url": url, "models": [], "error": str(exc)[:180]}


def ensure_online(cfg: dict | None = None, wait_seconds: int | None = None) -> dict:
    c = cfg or load_routing()
    address = str(c.get("llm_server_address") or DEFAULT_ADDRESS)
    port = int(c.get("llm_server_port") or DEFAULT_PORT)
    st = check_online(address=address, port=port, timeout=1.5)
    if st["online"]:
        return {**st, "woke": False}
    if not c.get("wol_enabled", True):
        return {**st, "woke": False}
    mac = str(c.get("llm_server_mac") or DEFAULT_MAC)
    if not mac:
        return {**st, "woke": False}
    send_wol(mac)
    deadline = time.monotonic() + int(wait_seconds if wait_seconds is not None else c.get("wol_wait_seconds", 35))
    while time.monotonic() < deadline:
        time.sleep(2.0)
        st = check_online(address=address, port=port, timeout=1.8)
        if st["online"]:
            return {**st, "woke": True}
    return {**st, "woke": True}


def main() -> int:
    ap = argparse.ArgumentParser(description="Local GPU LLM Wake-on-LAN and health helper")
    ap.add_argument("--status", action="store_true", help="Check if LLM_SERVER_ADDRESS is online")
    ap.add_argument("--wake", action="store_true", help="Send WoL magic packet to LLM_SERVER_MAC")
    ap.add_argument("--wait", type=int, default=0, help="Seconds to wait after WoL")
    args = ap.parse_args()

    cfg = load_routing()
    address = str(cfg.get("llm_server_address") or DEFAULT_ADDRESS)
    port = int(cfg.get("llm_server_port") or DEFAULT_PORT)
    if args.wake:
        mac = str(cfg.get("llm_server_mac") or DEFAULT_MAC)
        sent = send_wol(mac)
        result = {"wol_sent": sent, "mac": mac}
        if args.wait > 0:
            deadline = time.monotonic() + args.wait
            st = {"online": False, "models": []}
            while time.monotonic() < deadline:
                time.sleep(2.0)
                st = check_online(address=address, port=port, timeout=1.8)
                if st["online"]:
                    break
            result.update(st)
        print(json.dumps(result, indent=2))
        return 0 if sent else 1

    st = check_online(address=address, port=port, timeout=2.0)
    print(json.dumps(st, indent=2))
    return 0 if st["online"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
