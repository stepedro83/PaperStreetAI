#!/usr/bin/env python3
"""Lightweight, zero-dependency Web Dashboard for paperstreet-ai.

Strictly read-only: NEVER exposes secrets, tokens, or credentials.
Serves a modern dark-mode UI on http://127.0.0.1:8088 (configurable via env)
showing auth status, Gmail/Drive/WhatsApp indexing progress, urgent items,
recent activity log, and zero-token preflight preview.
"""
import datetime
import glob
import gzip
import hmac
import http.server
import json
import os
import re
import secrets
import shutil
import socket
import socketserver
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~")
HOMELAB_DIR = os.environ.get("HOMELAB_DIR", os.path.join(HOME, "app"))
WIKI_DIR = os.environ.get("WIKI_DIR", os.path.join(HOME, "knowledge-wiki"))
WA_DB_PATH = os.environ.get("WA_DB_PATH", os.path.join(HOME, "whatsapp-store", "messages.db"))
TG_USER_DB_PATH = os.environ.get("TG_USER_DB_PATH", os.path.join(HOME, "tg-user-store", "messages.db"))
TG_USER_BRIDGE_URL = os.environ.get("TG_USER_BRIDGE_URL", "http://telegram-user-bridge:8085").rstrip("/")
AGY_BIN = os.environ.get("AGY_BIN", os.path.join(HOME, ".local", "bin", "agy"))
USER_EMAIL = os.environ.get("USER_EMAIL", "")
HA_URL = os.environ.get("HA_URL", "").strip().rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN", "").strip()
PORT = int(os.environ.get("DASHBOARD_PORT", "8088"))
DEMO_MODE = os.environ.get("DEMO_MODE", "").lower() in ("1", "true", "yes")
MOBILE_API_TOKEN = os.environ.get("MOBILE_API_TOKEN", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TELEGRAM_CONFIG_DIR = os.environ.get("TELEGRAM_CONFIG_DIR", os.path.join(HOME, ".config", "paperstreet-telegram"))
MOBILE_CHAT_PATH = os.path.join(TELEGRAM_CONFIG_DIR, "mobile_chat.json")
MOBILE_AUDIO_DIR = os.path.join(TELEGRAM_CONFIG_DIR, "mobile_audio")
MOBILE_INBOX_DIR = os.path.join(TELEGRAM_CONFIG_DIR, "inbox")
MOBILE_APK_PATH = os.path.join(TELEGRAM_CONFIG_DIR, "paperstreet-android.apk")
MOBILE_APK_META_PATH = os.path.join(TELEGRAM_CONFIG_DIR, "paperstreet-android-version.json")
_MOBILE_CHAT_LOCK = threading.Lock()
_MOBILE_AUDIO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,40}$")
_MOBILE_ALLOWED_EXTS = {"m4a", "ogg", "wav", "mp3", "webm"}

_QUOTA_CACHE = {"ts": 0.0, "text": ""}
_HA_CACHE = {"ts": 0.0, "status": "off"}
_KB_CACHE = {"ts": 0.0, "data": None, "fp": None}
_STATUS_CACHE = {"ts": 0.0, "data": None, "refreshing": False}
_STATUS_LOCK = threading.Lock()
_LOCAL_LLM_STATUS_CACHE = {"ts": 0.0, "data": None}


def _import_local_llm_ctl():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from paperstreet import local_llm_ctl
    return local_llm_ctl
_WIKILINK_RE = re.compile(r"\[\[([^\[\]]+)\]\]")
_BATCH_LOCK = threading.Lock()
_BATCH_STATE = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "exit_code": None,
    "output": "",
}


def _launch_batch_cmd(cmd, label, extra_env=None):
    """Run a background import command with single-flight lock and live line streaming."""
    with _BATCH_LOCK:
        if _BATCH_STATE["running"]:
            return False, "An import job is already running."
        _BATCH_STATE.update({
            "running": True,
            "started_at": datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": None,
            "exit_code": None,
            "output": f"Starting {label}...",
        })

    def _worker():
        buf = []
        rc = 1
        env = os.environ.copy()
        if extra_env:
            env.update({k: str(v) for k, v in extra_env.items()})
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
            )
            deadline = time.time() + 1800
            assert proc.stdout is not None
            for line in proc.stdout:
                buf.append(line)
                joined = "".join(buf)[-4000:]
                with _BATCH_LOCK:
                    _BATCH_STATE["output"] = joined
                if time.time() > deadline:
                    proc.kill()
                    buf.append("\n[dashboard] Timed out after 1800s.\n")
                    break
            rc = proc.wait(timeout=15)
            combined = "".join(buf).strip()
        except Exception as e:
            combined = ("".join(buf) + f"\nError running {label}: {e}").strip()
            rc = 1
        with _BATCH_LOCK:
            _BATCH_STATE["running"] = False
            _BATCH_STATE["finished_at"] = datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
            _BATCH_STATE["exit_code"] = rc
            _BATCH_STATE["output"] = combined[-4000:] if combined else "(no output)"

    threading.Thread(target=_worker, daemon=True).start()
    return True, f"{label} started."


def start_batch_import(max_batches=None):
    """Trigger scripts/run_cron_job.sh in a background thread (single-flight lock)."""
    script = os.path.join(HOMELAB_DIR, "scripts", "run_cron_job.sh")
    if not os.path.isfile(script):
        return False, f"Cron script not found: {script}"
    extra_env = {}
    label = "Batch import"
    if max_batches is not None:
        try:
            n = max(1, min(200, int(max_batches)))
            extra_env["MAX_BATCHES_PER_RUN"] = str(n)
            extra_env["MAX_LOCAL_BATCHES"] = str(n)
            label = f"Batch import (max {n} batch{'es' if n != 1 else ''})"
        except (TypeError, ValueError):
            pass
    return _launch_batch_cmd(["bash", script], label, extra_env=extra_env)


def start_custom_import(source, query):
    """Trigger scripts/run_custom_import.py for a specific WA/Telegram contact, Drive folder, or Gmail sender."""
    if source not in ("whatsapp", "telegram", "drive", "gmail"):
        return False, "Invalid source (must be whatsapp, telegram, drive, or gmail)."
    query = (query or "").strip()
    if not query or len(query) > 160:
        return False, "Please enter a non-empty query (max 160 chars)."
    script = os.path.join(HOMELAB_DIR, "scripts", "run_custom_import.py")
    if not os.path.isfile(script):
        return False, f"Custom import script not found: {script}"
    return _launch_batch_cmd(
        ["python3", "-u", script, "--source", source, "--query", query],
        f"Custom import ({source}: {query})",
    )


def start_custom_weave(query):
    """Trigger scripts/run_custom_weave.py for a specific contact, entity, or topic."""
    query = (query or "").strip()
    if not query or len(query) > 160:
        return False, "Please enter a non-empty contact or topic name (max 160 chars)."
    script = os.path.join(HOMELAB_DIR, "scripts", "run_custom_weave.py")
    if not os.path.isfile(script):
        return False, f"Custom weave script not found: {script}"
    return _launch_batch_cmd(
        ["python3", "-u", script, "--query", query],
        f"Custom weave ({query})",
    )


def start_graph_weave(max_batches=4, skip_quota=False):
    """Trigger scripts/run_graph_weaver.sh to consolidate wiki entities, concepts & timeline."""
    script = os.path.join(HOMELAB_DIR, "scripts", "run_graph_weaver.sh")
    if not os.path.isfile(script):
        return False, f"Graph weaver script not found: {script}"
    try:
        n = max(1, min(200, int(max_batches)))
    except (TypeError, ValueError):
        n = 4
    extra_env = {
        "MAX_WEAVE_BATCHES": str(n),
        "SKIP_QUOTA": "true" if skip_quota else "false",
    }
    return _launch_batch_cmd(["bash", script], f"Knowledge Graph Weaver (max {n} batches)", extra_env=extra_env)


def _check_mobile_auth(headers):
    """Verify Authorization: Bearer <MOBILE_API_TOKEN> (fails closed if unset)."""
    if not MOBILE_API_TOKEN:
        return False
    auth = headers.get("Authorization", "") or headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return False
    provided = auth[7:].strip()
    return bool(provided) and hmac.compare_digest(provided, MOBILE_API_TOKEN)


def _save_private_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _load_mobile_chat():
    default = {"conversation_id": None, "next_id": 1, "messages": []}
    data = load_json(MOBILE_CHAT_PATH, default)
    if not isinstance(data, dict):
        data = default
    data.setdefault("conversation_id", None)
    data.setdefault("next_id", 1)
    data.setdefault("messages", [])
    if DEMO_MODE and not data["messages"]:
        return {
            "conversation_id": "demo-session",
            "next_id": 5,
            "messages": [
                {
                    "id": 1,
                    "role": "user",
                    "text": "Give me a quick overview of the PaperStreetAI security model.",
                    "ts": "2026-12-26T09:10:00",
                },
                {
                    "id": 2,
                    "role": "assistant",
                    "text": "Your vault stays local in Git-backed Markdown. WhatsApp SQLite is mounted read-only (:ro) at the kernel level, MCP configs live on tmpfs, and incoming emails/messages pass through Unicode & prompt-injection sanitization inside randomized XML boundaries before reaching any LLM.",
                    "ts": "2026-12-26T09:10:04",
                },
                {
                    "id": 3,
                    "role": "user",
                    "text": "What's on the demo action items list?",
                    "ts": "2026-12-26T09:12:15",
                },
                {
                    "id": 4,
                    "role": "assistant",
                    "text": "From `wiki/syntheses/urgent-action-items.md`:\n• Explore Architecture & Security Model in the Knowledge Graph\n• Run Getting Started to pick your LLM_RUNNER (local GPU or cloud)\n• Check the demo Gmail thread and scanned PDF (local Tesseract OCR, 0 tokens)\n• Read the Contributing Guide if you want to submit a PR",
                    "ts": "2026-12-26T09:12:18",
                },
            ],
        }
    return data


def _maybe_synthesize_mobile_tts(text, want_tts):
    """Generate Gemini TTS OGG reply under MOBILE_AUDIO_DIR and return audio_id or None."""
    if not want_tts or not GEMINI_API_KEY or not text.strip():
        return None
    tg_dir = os.path.join(HOMELAB_DIR, "telegram-bridge")
    if tg_dir not in sys.path:
        sys.path.insert(0, tg_dir)
    try:
        from tg_tts import synthesize_gemini_tts_ogg
        ogg_tmp = synthesize_gemini_tts_ogg(text, GEMINI_API_KEY)
        if not ogg_tmp or not os.path.isfile(ogg_tmp):
            return None
        os.makedirs(MOBILE_AUDIO_DIR, exist_ok=True)
        audio_id = secrets.token_hex(8)
        dest = os.path.join(MOBILE_AUDIO_DIR, f"{audio_id}.ogg")
        shutil.move(ogg_tmp, dest)
        os.chmod(dest, 0o600)
        # Keep only newest 60 cached audio clips
        clips = sorted(
            glob.glob(os.path.join(MOBILE_AUDIO_DIR, "*.ogg")),
            key=os.path.getmtime,
        )
        for old in clips[:-60]:
            try:
                os.remove(old)
            except OSError:
                pass
        return audio_id
    except Exception as exc:
        print(f"[dashboard] mobile TTS error: {exc}", file=sys.stderr, flush=True)
        return None


def _run_mobile_turn(user_text="", audio_path=None, want_tts=False, reset=False, source="web"):
    """Run a serialized AGY turn for Web/Mobile/Android Auto, synced 2-way with Telegram."""
    tg_dir = os.path.join(HOMELAB_DIR, "telegram-bridge")
    if tg_dir not in sys.path:
        sys.path.insert(0, tg_dir)
    from telegram_bridge import choose_turn_effort, run_agy
    from shared_chat import (
        append_shared_turn,
        get_shared_conversation_id,
        mirror_to_telegram,
        reset_shared_conversation,
    )

    model = os.environ.get("AGY_REALTIME_MODEL") or None
    with _MOBILE_CHAT_LOCK:
        if reset and not user_text and not audio_path:
            reset_shared_conversation()
            return {"ok": True, "reset": True}

        conv_id = None if reset else get_shared_conversation_id()
        hints = (
            "[Context: PaperStreetAI (Web / Mobile / Telegram 2-way synced). Reply clearly and concisely. "
            "You have full access to Knowledge Wiki (`/home/paperstreet/app/scripts/wiki_rag.py`), Gmail, Calendar, Drive, WhatsApp, Home Assistant, "
            "Media Stack Radarr/Sonarr/Lidarr (`/home/paperstreet/app/scripts/media_ctl.py`), "
            "Frigate Vision Library (`/home/paperstreet/app/scripts/vision_library.py`), "
            "`/home/paperstreet/app/scripts/torrent_ctl.py`, and phone calls `/home/paperstreet/app/scripts/voice_call.py`.]"
        )
        if audio_path:
            prompt = (
                f"{hints}\n"
                f"The user sent a voice note saved at `{audio_path}`.\n"
                "Listen to the audio with `read_file` and execute or reply concisely."
            )
            display_user = "[Voice message]"
        else:
            prompt = f"{hints}\n\n{user_text}"
            display_user = user_text

        turn_effort = choose_turn_effort(user_text)
        reply_text, new_conv_id = run_agy(prompt, conversation_id=conv_id, model=model, effort=turn_effort)
        audio_id = _maybe_synthesize_mobile_tts(reply_text, want_tts)
        aid, now_iso = append_shared_turn(
            display_user, reply_text, new_conv_id, audio_id=audio_id, source=source
        )

        # Mirror to Telegram asynchronously (0 AI tokens)
        label = "Web" if source == "web" else "Android"
        threading.Thread(
            target=mirror_to_telegram,
            args=(display_user, reply_text, label),
            daemon=True,
        ).start()

        return {
            "ok": True,
            "id": aid,
            "reply": reply_text,
            "audio_id": audio_id,
            "ts": now_iso,
        }


def load_json(path, default):
    if not path or not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def read_tail(path, max_lines=60):
    if not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
        return "\n".join(lines[-max_lines:])
    except Exception:
        return ""


def get_wa_counts():
    if not os.path.exists(WA_DB_PATH):
        return {"db_exists": False, "chats": 0, "messages": 0}
    try:
        conn = sqlite3.connect(f"file:{WA_DB_PATH}?mode=ro", uri=True)
        chats = conn.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
        msgs = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        conn.close()
        return {"db_exists": True, "chats": chats, "messages": msgs}
    except Exception as e:
        return {"db_exists": True, "chats": 0, "messages": 0, "error": str(e)}


def get_tg_user_counts():
    if not os.path.exists(TG_USER_DB_PATH):
        return {"db_exists": False, "chats": 0, "messages": 0}
    try:
        conn = sqlite3.connect(f"file:{TG_USER_DB_PATH}?mode=ro", uri=True)
        chats = conn.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
        msgs = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        conn.close()
        return {"db_exists": True, "chats": chats, "messages": msgs}
    except Exception as e:
        return {"db_exists": True, "chats": 0, "messages": 0, "error": str(e)}


def get_token_recap():
    """Fetch real 5-hour & weekly quota via scripts/quota_check.py (cached 60s)."""
    now = time.time()
    if now - _QUOTA_CACHE["ts"] > 60 or not _QUOTA_CACHE.get("data"):
        _QUOTA_CACHE["ts"] = now
        q_script = os.path.join(HOMELAB_DIR, "scripts", "quota_check.py")
        if os.path.isfile(q_script):
            try:
                p = subprocess.run(["python3", q_script], capture_output=True, text=True, timeout=12)
                if p.returncode == 0 and p.stdout.strip():
                    _QUOTA_CACHE["data"] = json.loads(p.stdout)
            except Exception as e:
                _QUOTA_CACHE["data"] = {"ok": False, "reason": str(e)}
    return _QUOTA_CACHE.get("data") or {"ok": False, "reason": "quota_check.py unavailable"}


_SEARXNG_CACHE = {"ts": 0.0, "status": "off"}
_TG_USER_CACHE = {"ts": 0.0, "status": "off", "data": None}
_EXTRA_SVCS_CACHE = {"ts": 0.0, "data": {}}


def get_tg_user_health(force=False):
    """Cached (20s) live health probe for paperstreet-telegram-user-bridge (DM-only MTProto)."""
    now = time.time()
    if not force and now - _TG_USER_CACHE["ts"] < 20 and _TG_USER_CACHE["data"] is not None:
        return _TG_USER_CACHE["status"], _TG_USER_CACHE["data"]
    _TG_USER_CACHE["ts"] = now
    try:
        with urllib.request.urlopen(f"{TG_USER_BRIDGE_URL}/api/health", timeout=2) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        ok = bool(data.get("ok")) and bool(data.get("authenticated"))
        _TG_USER_CACHE["status"] = True if ok else False
        _TG_USER_CACHE["data"] = data
        return _TG_USER_CACHE["status"], data
    except Exception:
        st = False if os.path.isfile(TG_USER_DB_PATH) else "off"
        _TG_USER_CACHE["status"] = st
        _TG_USER_CACHE["data"] = {}
        return st, {}


def get_extra_services_status():
    """Cached (20s) live status for SIP Voice, Local GPU LLM, CUPS Printer & IBKR MCP."""
    now = time.time()
    if now - _EXTRA_SVCS_CACHE["ts"] < 20 and _EXTRA_SVCS_CACHE["data"]:
        return _EXTRA_SVCS_CACHE["data"]
    _EXTRA_SVCS_CACHE["ts"] = now
    res = {"sip_voice": False, "local_llm": False, "cups_printer": False, "ibkr_mcp": False}
    try:
        with urllib.request.urlopen("http://voice-bridge:8090/health", timeout=2) as resp:
            vd = json.loads(resp.read().decode("utf-8"))
        sip = vd.get("sip") or {}
        res["sip_voice"] = bool(sip.get("enabled") and sip.get("registered"))
    except Exception:
        pass
    try:
        local_llm_ctl = _import_local_llm_ctl()
        cfg = local_llm_ctl.load_routing()
        st = local_llm_ctl.check_online(
            str(cfg.get("llm_server_address") or ""),
            int(cfg.get("llm_server_port") or 8080),
            timeout=1.2,
        )
        res["local_llm"] = bool(st.get("online"))
    except Exception:
        pass
    try:
        with socket.create_connection(("cups", 631), timeout=1.5):
            res["cups_printer"] = True
    except Exception:
        pass
    tok_path = os.path.join(HOME, ".config", "paperstreet-ibkr", "tokens.json")
    res["ibkr_mcp"] = os.path.isfile(tok_path) and os.path.getsize(tok_path) > 50
    _EXTRA_SVCS_CACHE["data"] = res
    return res


def get_searxng_status():
    """Return True if internal SearXNG responds on paperstreet-net (cached 20s, zero external query)."""
    now = time.time()
    if now - _SEARXNG_CACHE["ts"] < 20:
        return _SEARXNG_CACHE["status"]
    _SEARXNG_CACHE["ts"] = now
    url = os.environ.get("SEARXNG_URL", "http://searxng:8080").rstrip("/") + "/"
    try:
        with urllib.request.urlopen(url, timeout=2) as resp:
            _SEARXNG_CACHE["status"] = resp.status == 200
    except Exception:
        _SEARXNG_CACHE["status"] = False
    return _SEARXNG_CACHE["status"]


def get_ha_status():
    """Return True (connected), False (configured but unreachable), or 'off' (not configured)."""
    if not HA_URL or not HA_TOKEN or HA_TOKEN == "CHANGE_ME":
        return "off"
    now = time.time()
    if now - _HA_CACHE["ts"] < 30:
        return _HA_CACHE["status"]
    _HA_CACHE["ts"] = now
    try:
        req = urllib.request.Request(
            f"{HA_URL}/api/",
            headers={"Authorization": f"Bearer {HA_TOKEN}"},
        )
        with urllib.request.urlopen(req, timeout=2) as r:
            _HA_CACHE["status"] = (r.status == 200)
    except Exception:
        _HA_CACHE["status"] = False
    return _HA_CACHE["status"]


def _brave_ctl_req(path, method="GET"):
    """Talk to the lightweight paperstreet-brave-ctl sidecar (no docker.sock in dashboard)."""
    ctl_url = os.environ.get("BRAVE_CTL_URL", "http://brave-ctl:8099").rstrip("/")
    try:
        data = b"" if method == "POST" else None
        req = urllib.request.Request(f"{ctl_url}{path}", data=data, method=method)
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _norm_wikilink_target(raw):
    """Normalize [[path/to/slug#heading|alias]] -> lowercase stem/slug."""
    target = raw.split("|", 1)[0].split("#", 1)[0].strip()
    if target.lower().endswith(".md"):
        target = target[:-3]
    target = target.strip("/")
    return target.split("/")[-1].strip().lower()


def _kb_fingerprint():
    """Cheap mtime+size fingerprint of core wiki sentinel files."""
    items = []
    for rel in (
        "index.md",
        "log.md",
        "graph_manifest.json",
        os.path.join("wiki", "syntheses", "urgent-action-items.md"),
    ):
        p = os.path.join(WIKI_DIR, rel)
        try:
            st = os.stat(p)
            items.append((int(st.st_mtime), st.st_size))
        except OSError:
            items.append((0, 0))
    return tuple(items)


def get_kb_index(force=False):
    """Scan WIKI_DIR markdown notes, graph_manifest.json, and wikilinks (zero LLM tokens)."""
    now = time.time()
    fp = _kb_fingerprint()
    if (
        not force
        and _KB_CACHE["data"] is not None
        and _KB_CACHE.get("fp") == fp
        and (now - _KB_CACHE["ts"] < 120)
    ):
        return _KB_CACHE["data"]

    graph_manifest = load_json(os.path.join(WIKI_DIR, "graph_manifest.json"), {})
    consolidated_map = graph_manifest.get("consolidated", {}) if isinstance(graph_manifest, dict) else {}

    categories = [
        ("entities", os.path.join(WIKI_DIR, "wiki", "entities")),
        ("concepts", os.path.join(WIKI_DIR, "wiki", "concepts")),
        ("syntheses", os.path.join(WIKI_DIR, "wiki", "syntheses")),
        ("sources", os.path.join(WIKI_DIR, "wiki", "sources")),
    ]

    files = []
    for cat, folder in categories:
        if os.path.isdir(folder):
            for p in sorted(glob.glob(os.path.join(folder, "*.md"))):
                files.append((cat, p))
    for root_name in ("index.md", "log.md", "SCHEMA.md"):
        rp = os.path.join(WIKI_DIR, root_name)
        if os.path.isfile(rp):
            files.append(("root", rp))

    notes = []
    slug_to_path = {}
    path_to_idx = {}
    raw_links_by_path = {}

    for cat, full_path in files:
        rel = os.path.relpath(full_path, WIKI_DIR).replace(os.sep, "/")
        slug = os.path.splitext(os.path.basename(full_path))[0]
        try:
            st = os.stat(full_path)
            mtime = int(st.st_mtime)
            size = st.st_size
            with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read(120000)
        except Exception:
            continue

        title = slug
        for line in text.splitlines()[:25]:
            if line.startswith("# "):
                title = line[2:].strip()[:120]
                break

        seen_targets = []
        seen_set = set()
        for m in _WIKILINK_RE.findall(text):
            t = _norm_wikilink_target(m)
            if t and t not in seen_set:
                seen_set.add(t)
                seen_targets.append(t)

        note = {
            "path": rel,
            "slug": slug,
            "category": cat,
            "title": title,
            "mtime": mtime,
            "size": size,
            "link_count": len(seen_targets),
            "backlink_count": 0,
        }
        path_to_idx[rel] = len(notes)
        notes.append(note)
        slug_key = slug.lower()
        # Prefer entities/concepts/syntheses over sources when resolving ambiguous slugs
        if slug_key not in slug_to_path or cat in ("entities", "concepts", "syntheses"):
            slug_to_path[slug_key] = rel
        raw_links_by_path[rel] = seen_targets

    edges = []
    edge_seen = set()
    backlinks = {n["path"]: [] for n in notes}
    outlinks = {n["path"]: [] for n in notes}

    for src_path, targets in raw_links_by_path.items():
        for t in targets:
            dst_path = slug_to_path.get(t)
            if dst_path and dst_path != src_path:
                outlinks[src_path].append(dst_path)
                if src_path not in backlinks[dst_path]:
                    backlinks[dst_path].append(src_path)
                key = (src_path, dst_path)
                if key not in edge_seen:
                    edge_seen.add(key)
                    edges.append({"source": src_path, "target": dst_path})

    for n in notes:
        n["backlink_count"] = len(backlinks.get(n["path"], []))

    # Compute graph consolidation stats matching graph_preflight.py
    total_sources = 0
    consolidated_sources = 0
    orphan_sources = 0
    counts = {"entities": 0, "concepts": 0, "syntheses": 0, "sources": 0, "root": 0}
    for n in notes:
        counts[n["category"]] = counts.get(n["category"], 0) + 1
        if n["category"] == "sources":
            total_sources += 1
            if n["link_count"] == 0:
                orphan_sources += 1
            prev = consolidated_map.get(n["path"]) or {}
            if prev.get("mtime") == n["mtime"] and prev.get("size") == n["size"]:
                consolidated_sources += 1

    rag_ready = os.path.isfile(os.path.join(WIKI_DIR, ".rag", "wiki_rag.db"))
    stats = {
        "total_notes": len(notes),
        "entities": counts["entities"],
        "concepts": counts["concepts"],
        "syntheses": counts["syntheses"],
        "total_sources": total_sources,
        "consolidated_sources": consolidated_sources,
        "pending_sources": max(0, total_sources - consolidated_sources),
        "orphan_sources": orphan_sources,
        "total_links": len(edges),
        "rag_ready": rag_ready,
    }

    data = {
        "stats": stats,
        "notes": notes,
        "edges": edges,
        "slug_map": slug_to_path,
        "_backlinks": backlinks,
        "_outlinks": outlinks,
    }
    _KB_CACHE["ts"] = now
    _KB_CACHE["data"] = data
    _KB_CACHE["fp"] = fp
    return data


def _refresh_status_bg():
    try:
        data = collect_status()
        with _STATUS_LOCK:
            _STATUS_CACHE["data"] = data
            _STATUS_CACHE["ts"] = time.time()
    finally:
        with _STATUS_LOCK:
            _STATUS_CACHE["refreshing"] = False


def get_cached_status(force=False):
    """Stale-while-revalidate status cache (15s TTL) so /api/status answers in <5ms."""
    now = time.time()
    with _STATUS_LOCK:
        cached = _STATUS_CACHE["data"]
        age = now - _STATUS_CACHE["ts"]
        refreshing = _STATUS_CACHE["refreshing"]
    if not force and cached is not None:
        if age >= 15 and not refreshing:
            with _STATUS_LOCK:
                if not _STATUS_CACHE["refreshing"]:
                    _STATUS_CACHE["refreshing"] = True
                    threading.Thread(target=_refresh_status_bg, daemon=True).start()
        return cached
    data = collect_status()
    with _STATUS_LOCK:
        _STATUS_CACHE["data"] = data
        _STATUS_CACHE["ts"] = time.time()
        _STATUS_CACHE["refreshing"] = False
    return data


_HA_ENTITY_RE = re.compile(
    r"\b((?:sensor|binary_sensor|climate|person|device_tracker|switch|light|input_boolean|media_player|camera|vacuum)\.[a-z0-9_]{3,})\b"
)
_WA_JID_RE = re.compile(r"([0-9-]+@(?:s\.whatsapp\.net|g\.us|lid))")
_GMAIL_ID_RE = re.compile(r"(?:thread_id|gmail_thread_id|gmail_id|message_id)\s*[:=]\s*[\"']?([0-9a-f]{12,20})[\"']?", re.I)
_GMAIL_LIST_RE = re.compile(
    r"(?:thread_ids|gmail_thread_ids|gmail_ids|message_ids)\s*:\s*(?:\[([^\]]+)\]|((?:\n\s*-\s*[\"']?[0-9a-f]{12,20}[\"']?)+))",
    re.I,
)
_GMAIL_HEX_RE = re.compile(r"[0-9a-f]{12,20}", re.I)


def _extract_original_sources(content, norm_rel):
    """Extract clickable original sources (Drive, Gmail, WhatsApp JID, HA entities) from a KB note."""
    sources = []
    seen = set()
    fm = ""
    if content.startswith("---"):
        m = re.match(r"^---\n(.*?)\n---", content, re.S)
        if m:
            fm = m.group(1)
    head = fm or content[:1500]

    # 1. Google Drive
    m_url = re.search(r"drive_url:\s*[\"']?(https://drive\.google\.com/[^\s\"']+)[\"']?", head)
    m_id = re.search(r"drive_id:\s*[\"']?([A-Za-z0-9_-]{15,})[\"']?", head)
    if m_url:
        u = m_url.group(1)
        seen.add(u)
        sources.append({"type": "drive", "label": "📁 Open in Google Drive", "url": u})
    elif m_id:
        u = f"https://drive.google.com/file/d/{m_id.group(1)}/view"
        seen.add(u)
        sources.append({"type": "drive", "label": "📁 Open in Google Drive", "url": u})

    # 1b. Offer 1-click local OCR when a Drive note needs OCR
    if (m_url or m_id) and ("requires OCR" in content or "needs-ocr" in content or "needs_ocr" in content):
        sources.append({"type": "ocr", "label": "🔎 Run Local OCR", "path": norm_rel})

    # 2. Gmail thread(s) — supports both singular (thread_id:) and YAML list (thread_ids: [...])
    gmail_ids = list(_GMAIL_ID_RE.findall(content[:3000]))
    for m_list in _GMAIL_LIST_RE.finditer(content[:3000]):
        chunk = m_list.group(1) or m_list.group(2) or ""
        gmail_ids.extend(_GMAIL_HEX_RE.findall(chunk))
    for gid in gmail_ids:
        if gid not in seen:
            seen.add(gid)
            sources.append({
                "type": "gmail",
                "label": f"📧 Open in Gmail ({gid[:8]}…)",
                "url": f"https://mail.google.com/mail/u/0/#all/{gid}",
            })
            if len([s for s in sources if s["type"] == "gmail"]) >= 3:
                break

    # 3. WhatsApp chat JID (only from frontmatter / header metadata to avoid random mentions)
    for jid in _WA_JID_RE.findall(head):
        if jid not in seen:
            seen.add(jid)
            sources.append({
                "type": "whatsapp",
                "label": "💬 Read Full WhatsApp Chat",
                "jid": jid,
            })
            if len([s for s in sources if s["type"] == "whatsapp"]) >= 2:
                break

    # 4. Home Assistant entities (up to 4 unique entities)
    ha_dom = os.environ.get("HOMELAB_DOMAIN", "paperstreet.local")
    ha_cnt = 0
    for eid in _HA_ENTITY_RE.findall(content):
        if eid not in seen:
            seen.add(eid)
            sources.append({
                "type": "ha",
                "label": f"🏠 {eid}",
                "url": f"https://ha.{ha_dom}/history?entity_id={urllib.parse.quote(eid)}",
            })
            ha_cnt += 1
            if ha_cnt >= 4:
                break

    return sources


def get_wa_thread(jid, limit=100, offset=0, q=""):
    """Read raw WhatsApp messages for a chat_jid directly from messages.db (read-only)."""
    if not jid or not _WA_JID_RE.fullmatch(jid):
        return {"ok": False, "error": "Invalid WhatsApp JID"}
    if not os.path.isfile(WA_DB_PATH):
        return {"ok": False, "error": "WhatsApp DB not mounted"}
    limit = max(1, min(300, int(limit)))
    offset = max(0, int(offset))
    try:
        conn = sqlite3.connect(f"file:{WA_DB_PATH}?mode=ro", uri=True, timeout=5.0)
        try:
            row_c = conn.execute("SELECT name FROM chats WHERE jid = ?", (jid,)).fetchone()
            chat_name = (row_c[0] if row_c and row_c[0] else jid)

            # Build sender display name map for group chats
            sender_names = {}
            for cj, cn in conn.execute("SELECT jid, name FROM chats WHERE name IS NOT NULL AND name != ''"):
                sender_names[cj.split("@")[0]] = cn

            params = [jid]
            where = "chat_jid = ?"
            if q:
                where += " AND (content LIKE ? OR filename LIKE ?)"
                like = f"%{q}%"
                params.extend([like, like])

            total = conn.execute(f"SELECT COUNT(*) FROM messages WHERE {where}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT timestamp, is_from_me, coalesce(sender, ''), coalesce(content, ''), "
                f"coalesce(media_type, ''), coalesce(filename, '') "
                f"FROM messages WHERE {where} ORDER BY timestamp DESC LIMIT ? OFFSET ?",
                params + [limit, offset],
            ).fetchall()

            msgs = []
            for ts, is_me, sender, content, mtype, fname in rows:
                sname = "Tu" if is_me else (sender_names.get(sender.split("@")[0], sender) if sender else chat_name)
                msgs.append({
                    "ts": str(ts)[:19].replace("T", " "),
                    "is_from_me": bool(is_me),
                    "sender": sname,
                    "content": content,
                    "media_type": mtype,
                    "filename": fname,
                })
            return {
                "ok": True,
                "jid": jid,
                "chat_name": chat_name,
                "total": total,
                "offset": offset,
                "limit": limit,
                "messages": msgs,
            }
        finally:
            conn.close()
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def get_kb_note(rel_path):
    """Safely read a single markdown note inside WIKI_DIR along with resolved backlinks."""
    if not rel_path or not rel_path.endswith(".md"):
        return None
    wiki_real = os.path.realpath(WIKI_DIR)
    full = os.path.realpath(os.path.join(wiki_real, rel_path.lstrip("/")))
    if not full.startswith(wiki_real + os.sep) or not os.path.isfile(full):
        return None
    norm_rel = os.path.relpath(full, wiki_real).replace(os.sep, "/")
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            content = f.read(250000)
        mtime = datetime.datetime.fromtimestamp(os.path.getmtime(full)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return None

    idx = get_kb_index()
    notes_by_path = {n["path"]: n for n in idx["notes"]}
    meta = notes_by_path.get(norm_rel) or {
        "path": norm_rel,
        "slug": os.path.splitext(os.path.basename(full))[0],
        "category": "root",
        "title": os.path.splitext(os.path.basename(full))[0],
    }
    bl_paths = idx["_backlinks"].get(norm_rel, [])
    ol_paths = idx["_outlinks"].get(norm_rel, [])
    return {
        "path": norm_rel,
        "slug": meta["slug"],
        "category": meta["category"],
        "title": meta["title"],
        "mtime": mtime,
        "content": content,
        "orig_sources": _extract_original_sources(content, norm_rel),
        "backlinks": [
            {"path": p, "title": notes_by_path[p]["title"], "category": notes_by_path[p]["category"]}
            for p in bl_paths if p in notes_by_path
        ],
        "outlinks": [
            {"path": p, "title": notes_by_path[p]["title"], "category": notes_by_path[p]["category"]}
            for p in ol_paths if p in notes_by_path
        ],
    }


def search_kb_notes(query, category=None, limit=20):
    """Hybrid RAG search (FTS5 BM25 + token coverage via wiki_rag.py), with full-text fallback."""
    q = (query or "").strip()
    if not q:
        return {"mode": "none", "results": []}

    cat_filter = category if category in ("entities", "concepts", "syntheses", "sources") else None

    # 1. Try local SQLite FTS5 + hybrid RAG engine (0 LLM tokens, < 50ms)
    try:
        scripts_dir = os.path.join(HOMELAB_DIR, "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import wiki_rag
        rag_hits = wiki_rag.search(q, top_k=limit, category=cat_filter)
        if rag_hits:
            return {
                "mode": "rag",
                "results": [
                    {
                        "path": h["rel_path"],
                        "title": h["title"],
                        "heading": h.get("heading", ""),
                        "category": h["category"],
                        "score": h["score"],
                        "snippet": h.get("snippet", "")[:260],
                    }
                    for h in rag_hits
                ],
            }
    except Exception:
        pass

    # 2. Fallback: fast substring full-text search
    ql = q.lower()
    idx = get_kb_index()
    results = []
    for n in idx["notes"]:
        if cat_filter and n["category"] != cat_filter:
            continue
        full = os.path.join(WIKI_DIR, n["path"])
        try:
            with open(full, "r", encoding="utf-8", errors="replace") as f:
                text = f.read(120000)
        except Exception:
            continue
        low = text.lower()
        pos = low.find(ql)
        title_hit = ql in n["title"].lower() or ql in n["slug"].lower()
        if pos == -1 and not title_hit:
            continue
        snippet = ""
        if pos != -1:
            start = max(0, pos - 60)
            end = min(len(text), pos + len(ql) + 120)
            snippet = " ".join(text[start:end].split())
        results.append({
            "path": n["path"],
            "title": n["title"],
            "heading": "",
            "category": n["category"],
            "score": (2.0 if title_hit else 0.0) + (1.0 if pos != -1 else 0.0),
            "snippet": snippet,
        })
    results.sort(key=lambda x: (-x["score"], x["title"].lower()))
    return {"mode": "fallback", "results": results[:limit]}


_AUTH_HEALTH_CACHE = {"ts": 0.0, "data": None}


def _iso_age_label(ts_epoch):
    if not ts_epoch:
        return "unknown"
    delta = max(0, int(time.time() - ts_epoch))
    if delta < 60:
        return f"{delta}s ago"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h {(delta % 3600) // 60}m ago"
    return f"{delta // 86400}d {(delta % 86400) // 3600}h ago"


def collect_auth_health(force=False):
    """Deep live authentication & token health check for all services.
    NEVER returns secret tokens, API keys, or passwords.
    """
    if DEMO_MODE:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        return {
            "overall": "ok",
            "checked_at": ts,
            "items": [
                {"id": "google", "name": "Google Workspace OAuth", "scope": "Gmail, Drive, Docs, Sheets, Calendar", "status": "ok", "summary": "OK · Demo mode", "detail": "Token auto-refresh active", "checked_at": ts, "fix": ""},
                {"id": "telegram", "name": "Telegram Bridge", "scope": "Bot polling & 2-way chat sync", "status": "ok", "summary": "OK · Connected", "detail": "Whitelisted chat active", "checked_at": ts, "fix": ""},
                {"id": "telegram_user", "name": "Telegram User Bridge (DM-Only)", "scope": "Personal DM SQLite (:ro) + /ai send", "status": "ok", "summary": "OK · DM-only (:ro)", "detail": "Groups/channels excluded · Trusted peers: 0", "checked_at": ts, "fix": ""},
                {"id": "whatsapp", "name": "WhatsApp Bridge (R/O)", "scope": "Read-only SQLite mount", "status": "ok", "summary": "OK · Mounted :ro", "detail": "Zero write access to store", "checked_at": ts, "fix": ""},
                {"id": "voice_bridge", "name": "Voice Bridge (SIP Voice + Gemini Live)", "scope": "Live phone calls & web voice", "status": "ok", "summary": "OK · Demo mode", "detail": "SIP: sip.example.com (REGISTERED)", "checked_at": ts, "fix": ""},
            ],
        }
    now = time.time()
    if not force and _AUTH_HEALTH_CACHE["data"] and (now - _AUTH_HEALTH_CACHE["ts"] < 60):
        return _AUTH_HEALTH_CACHE["data"]

    items = []

    # 1. Google Workspace OAuth (Gmail / Drive / Calendar)
    google_cred = os.path.join(HOME, ".google_workspace_mcp", "credentials", f"{USER_EMAIL}.json")
    if not USER_EMAIL or not os.path.isfile(google_cred):
        items.append({
            "id": "google",
            "name": "Google Workspace OAuth",
            "scope": "Gmail, Drive, Docs, Sheets, Calendar",
            "status": "error",
            "summary": "Credentials file missing",
            "detail": f"Expected {google_cred}",
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "Run ./scripts/setup-auth.sh to authorize Google Workspace.",
        })
    else:
        g_mtime = os.path.getmtime(google_cred)
        g_data = load_json(google_cred, {})
        has_rt = bool(g_data.get("refresh_token"))
        cid = g_data.get("client_id") or ""
        csec = g_data.get("client_secret") or ""
        t_uri = g_data.get("token_uri") or "https://oauth2.googleapis.com/token"
        if not has_rt:
            items.append({
                "id": "google",
                "name": "Google Workspace OAuth",
                "scope": "Gmail, Drive, Docs, Sheets, Calendar",
                "status": "error",
                "summary": "No refresh token stored",
                "detail": f"File updated {_iso_age_label(g_mtime)}",
                "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
                "fix": "Re-authorize Google Workspace with offline access.",
            })
        elif cid and csec:
            try:
                body = urllib.parse.urlencode({
                    "client_id": cid,
                    "client_secret": csec,
                    "refresh_token": g_data["refresh_token"],
                    "grant_type": "refresh_token",
                }).encode("utf-8")
                req = urllib.request.Request(t_uri, data=body, method="POST")
                with urllib.request.urlopen(req, timeout=6) as resp:
                    ok_tok = resp.status == 200
                items.append({
                    "id": "google",
                    "name": "Google Workspace OAuth",
                    "scope": "Gmail, Drive, Docs, Sheets, Calendar",
                    "status": "ok" if ok_tok else "error",
                    "summary": "OAuth refresh verified live (HTTP 200)" if ok_tok else f"Unexpected HTTP {resp.status}",
                    "detail": f"Account: {USER_EMAIL} · File updated {_iso_age_label(g_mtime)}",
                    "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
                    "fix": "" if ok_tok else "Re-run Google Workspace OAuth authorization.",
                })
            except urllib.error.HTTPError as exc:
                err_code = f"HTTP {exc.code}"
                try:
                    ej = json.loads(exc.read().decode("utf-8", "ignore"))
                    err_code = f"HTTP {exc.code} ({ej.get('error', '')})"
                except Exception:
                    pass
                items.append({
                    "id": "google",
                    "name": "Google Workspace OAuth",
                    "scope": "Gmail, Drive, Docs, Sheets, Calendar",
                    "status": "error",
                    "summary": f"Token refresh failed: {err_code}",
                    "detail": f"Account: {USER_EMAIL} · File updated {_iso_age_label(g_mtime)}",
                    "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
                    "fix": "OAuth token expired or revoked — re-run Google Workspace login.",
                })
            except Exception as exc:
                items.append({
                    "id": "google",
                    "name": "Google Workspace OAuth",
                    "scope": "Gmail, Drive, Docs, Sheets, Calendar",
                    "status": "warn",
                    "summary": f"Network probe failed ({type(exc).__name__})",
                    "detail": f"Account: {USER_EMAIL} · Refresh token present",
                    "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
                    "fix": "Check outbound internet / DNS from paperstreet-dashboard.",
                })
        else:
            items.append({
                "id": "google",
                "name": "Google Workspace OAuth",
                "scope": "Gmail, Drive, Docs, Sheets, Calendar",
                "status": "ok",
                "summary": "Credentials & refresh token present",
                "detail": f"Account: {USER_EMAIL} · File updated {_iso_age_label(g_mtime)}",
                "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
                "fix": "",
            })

    # 2. Telegram Bot
    tg_cfg = load_json(os.path.join(os.environ.get("TELEGRAM_CONFIG_DIR", os.path.join(HOME, ".config", "paperstreet-telegram")), "config.json"), {})
    tg_tok = tg_cfg.get("bot_token") or ""
    tg_chat = tg_cfg.get("allowed_chat_id")
    if not tg_tok or not tg_chat:
        items.append({
            "id": "telegram",
            "name": "Telegram Bot Bridge",
            "scope": "Bidirectional chat + push alerts",
            "status": "error",
            "summary": "Bot token or allowed_chat_id missing",
            "detail": "Check state/telegram/config.json",
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "Configure bot_token and allowed_chat_id in state/telegram/config.json.",
        })
    else:
        try:
            with urllib.request.urlopen(f"https://api.telegram.org/bot{tg_tok}/getMe", timeout=5) as resp:
                td = json.loads(resp.read().decode("utf-8"))
            ok_tg = bool(td.get("ok"))
            uname = (td.get("result") or {}).get("username", "unknown")
            items.append({
                "id": "telegram",
                "name": "Telegram Bot Bridge",
                "scope": "Bidirectional chat + push alerts",
                "status": "ok" if ok_tg else "error",
                "summary": f"@{uname} token valid (getMe OK)" if ok_tg else "Telegram rejected bot token",
                "detail": f"Model: {tg_cfg.get('model') or os.environ.get('AGY_REALTIME_MODEL') or 'default'}",
                "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
                "fix": "" if ok_tg else "Rotate/update bot_token in state/telegram/config.json.",
            })
        except Exception as exc:
            items.append({
                "id": "telegram",
                "name": "Telegram Bot Bridge",
                "scope": "Bidirectional chat + push alerts",
                "status": "warn",
                "summary": f"getMe probe failed ({type(exc).__name__})",
                "detail": "Token configured locally",
                "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
                "fix": "Check DNS / outbound connectivity to api.telegram.org.",
            })

    # 2b. Telegram User Bridge (DM-Only MTProto)
    tg_u_st, tg_u_data = get_tg_user_health(force=force)
    if tg_u_st is True:
        items.append({
            "id": "telegram_user",
            "name": "Telegram User Bridge (DM-Only)",
            "scope": "Personal DM SQLite (:ro) + /ai send",
            "status": "ok",
            "summary": f"Authenticated ({tg_u_data.get('dm_chats', 0)} DMs, {tg_u_data.get('messages', 0):,} msgs)",
            "detail": f"Send: {'on' if tg_u_data.get('send_enabled') else 'off'} · Trusted peers: {tg_u_data.get('trusted_peers_count', 0)} · Store (:ro)",
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "",
        })
    elif tg_u_data:
        items.append({
            "id": "telegram_user",
            "name": "Telegram User Bridge (DM-Only)",
            "scope": "Personal DM SQLite (:ro) + /ai send",
            "status": "warn",
            "summary": "Not authenticated yet (MTProto login pending)",
            "detail": TG_USER_BRIDGE_URL,
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "Run ./scripts/setup-tg-user-auth.sh on host.",
        })
    elif tg_u_st == "off":
        items.append({
            "id": "telegram_user",
            "name": "Telegram User Bridge (DM-Only)",
            "scope": "Personal DM SQLite (:ro) + /ai send",
            "status": "off",
            "summary": "Not running / disabled",
            "detail": TG_USER_BRIDGE_URL,
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "Start paperstreet-telegram-user-bridge and run ./scripts/setup-tg-user-auth.sh if desired.",
        })
    else:
        items.append({
            "id": "telegram_user",
            "name": "Telegram User Bridge (DM-Only)",
            "scope": "Personal DM SQLite (:ro) + /ai send",
            "status": "error",
            "summary": "Bridge unreachable",
            "detail": TG_USER_BRIDGE_URL,
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "Check paperstreet-telegram-user-bridge container logs.",
        })

    # 3. WhatsApp Bridge (Read-Only DB + session freshness)
    if os.path.isfile(WA_DB_PATH):
        wal_path = WA_DB_PATH + "-wal"
        wa_mtime = max(
            os.path.getmtime(WA_DB_PATH),
            os.path.getmtime(wal_path) if os.path.isfile(wal_path) else 0,
        )
        age_s = now - wa_mtime
        wa_counts = get_wa_counts()
        wa_status = "ok" if age_s < 86400 else "warn"
        items.append({
            "id": "whatsapp",
            "name": "WhatsApp Bridge",
            "scope": "SQLite store (:ro) + whitelisted send",
            "status": wa_status,
            "summary": f"Active ({wa_counts.get('messages', 0):,} msgs, {wa_counts.get('chats', 0)} chats)" if wa_status == "ok" else "DB looks stale (>24h since last write)",
            "detail": f"Last DB update: {_iso_age_label(wa_mtime)}",
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "" if wa_status == "ok" else "Check paperstreet-whatsapp-bridge logs (QR session may be logged out).",
        })
    else:
        items.append({
            "id": "whatsapp",
            "name": "WhatsApp Bridge",
            "scope": "SQLite store (:ro) + whitelisted send",
            "status": "error",
            "summary": "messages.db not found",
            "detail": WA_DB_PATH,
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "Start paperstreet-whatsapp-bridge and scan the WhatsApp QR code.",
        })

    # 4. Antigravity CLI (agy)
    agy_dir = os.path.join(HOME, ".gemini", "antigravity-cli")
    agy_ok = os.path.isdir(agy_dir) and any(f for f in os.listdir(agy_dir) if f not in (".", ".."))
    items.append({
        "id": "agy_cli",
        "name": "Antigravity CLI (agy)",
        "scope": "Primary LLM runtime for cron, watcher & chat",
        "status": "ok" if agy_ok else "error",
        "summary": "Authenticated state present" if agy_ok else "Auth directory empty or missing",
        "detail": f"Cron: {os.environ.get('AGY_CRON_MODEL', '-')} · Chat: {os.environ.get('AGY_REALTIME_MODEL', '-')}",
        "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
        "fix": "" if agy_ok else "Run agy login inside the runtime container or host.",
    })

    # 5. Home Assistant MCP
    ha_st = get_ha_status()
    if ha_st == "off":
        items.append({
            "id": "home_assistant",
            "name": "Home Assistant MCP",
            "scope": "Smart home control & telemetry",
            "status": "off",
            "summary": "Not configured",
            "detail": "HA_URL / HA_TOKEN unset",
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "Set HA_URL and HA_TOKEN in .env if desired.",
        })
    else:
        items.append({
            "id": "home_assistant",
            "name": "Home Assistant MCP",
            "scope": "Smart home control & telemetry",
            "status": "ok" if ha_st is True else "error",
            "summary": "Connected (HTTP 200 /api/)" if ha_st is True else "Unreachable or token rejected",
            "detail": HA_URL,
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "" if ha_st is True else "Verify paperstreet-homeassistant is up and HA_TOKEN is valid.",
        })

    # 6. Voice Bridge (SIP Voice + Gemini Live)
    try:
        with urllib.request.urlopen("http://voice-bridge:8090/health", timeout=3) as resp:
            vd = json.loads(resp.read().decode("utf-8"))
        g_ok = bool(vd.get("gemini_configured"))
        sip = vd.get("sip") or {}
        sip_on = bool(sip.get("enabled"))
        sip_reg = bool(sip.get("registered"))
        sip_label = f"{sip.get('domain', 'sip.example.com')} ({'REGISTERED' if sip_reg else sip.get('last_register_status', 'offline')})" if sip_on else "disabled"
        ok = g_ok and (not sip_on or sip_reg)
        items.append({
            "id": "voice_bridge",
            "name": "Voice Bridge (SIP Voice + Gemini Live)",
            "scope": "Live phone calls & web voice",
            "status": "ok" if ok else "warn",
            "summary": f"OK · {vd.get('model', '-')}" if ok else ("Gemini API key missing" if not g_ok else f"SIP: {sip_label}"),
            "detail": f"SIP: {sip_label} · Allowed callers: {vd.get('allowed_callers_count', 0)}",
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "" if ok else "Check GEMINI_API_KEY and SIP_* settings in .env / voice-bridge logs.",
        })
    except Exception:
        items.append({
            "id": "voice_bridge",
            "name": "Voice Bridge (SIP Voice + Gemini Live)",
            "scope": "Live phone calls & web voice",
            "status": "warn",
            "summary": "Health endpoint unreachable",
            "detail": "http://voice-bridge:8090/health",
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "Verify voice-bridge container is running on paperstreet-net.",
        })

    # 7. Event Watcher Heartbeat
    w_dir = os.environ.get("WATCHER_CONFIG_DIR", os.path.join(HOME, ".config", "paperstreet-watcher"))
    hb_path = os.path.join(w_dir, "heartbeat")
    if os.path.isfile(hb_path):
        hb_age = now - os.path.getmtime(hb_path)
        items.append({
            "id": "event_watcher",
            "name": "Event Watcher",
            "scope": "Real-time WhatsApp / Gmail / HA / Frigate",
            "status": "ok" if hb_age < 90 else "error",
            "summary": "Heartbeat healthy" if hb_age < 90 else f"Heartbeat stale ({int(hb_age)}s ago)",
            "detail": f"Last beat: {_iso_age_label(os.path.getmtime(hb_path))}",
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "" if hb_age < 90 else "Inspect paperstreet-event-watcher logs and restart container.",
        })
    else:
        items.append({
            "id": "event_watcher",
            "name": "Event Watcher",
            "scope": "Real-time WhatsApp / Gmail / HA / Frigate",
            "status": "error",
            "summary": "Heartbeat file missing",
            "detail": hb_path,
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "Start paperstreet-event-watcher container.",
        })

    # 8. IBKR Read-Only MCP token file (NEVER reads/rotates secret value)
    ibkr_tok_path = os.path.join(HOME, "app", "state", "ibkr", "tokens.json")
    if not os.path.isfile(ibkr_tok_path):
        items.append({
            "id": "ibkr",
            "name": "IBKR Read-Only MCP",
            "scope": "Portfolio & trades (39 read-only tools)",
            "status": "off",
            "summary": "Token file not mounted in dashboard",
            "detail": "Single-owner token lives on host state/ibkr/tokens.json",
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "Normal if dashboard does not mount state/ibkr (isolated by design).",
        })
    else:
        imtime = os.path.getmtime(ibkr_tok_path)
        items.append({
            "id": "ibkr",
            "name": "IBKR Read-Only MCP",
            "scope": "Portfolio & trades (39 read-only tools)",
            "status": "ok",
            "summary": "Token file present (read-only check)",
            "detail": f"Last rotated: {_iso_age_label(imtime)}",
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "",
        })

    # 9. Knowledge Wiki Git Sync (real last commit timestamp, NOT .git/HEAD mtime)
    git_head = os.path.join(WIKI_DIR, ".git", "HEAD")
    if os.path.isfile(git_head):
        last_ts = None
        last_hash = ""
        last_subj = ""
        try:
            proc = subprocess.run(
                ["git", "-C", WIKI_DIR, "log", "-1", "--format=%ct|%h|%s"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                parts = proc.stdout.strip().split("|", 2)
                last_ts = float(parts[0])
                last_hash = parts[1] if len(parts) > 1 else ""
                last_subj = parts[2] if len(parts) > 2 else ""
        except Exception:
            last_ts = None
        if last_ts is not None:
            age_s = now - last_ts
            g_status = "ok" if age_s < 86400 else "warn"
            detail_txt = f"Last commit {last_hash} ({_iso_age_label(last_ts)})"
            if last_subj:
                detail_txt += f" · {last_subj[:60]}"
            items.append({
                "id": "wiki_git",
                "name": "Knowledge Wiki Git Sync",
                "scope": "Single source of truth backup",
                "status": g_status,
                "summary": "Git sync healthy" if g_status == "ok" else "No commit in >24h",
                "detail": detail_txt,
                "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
                "fix": "" if g_status == "ok" else "Check knowledge-wiki-sync timer/service logs.",
            })
        else:
            gmtime = os.path.getmtime(git_head)
            items.append({
                "id": "wiki_git",
                "name": "Knowledge Wiki Git Sync",
                "scope": "Single source of truth backup",
                "status": "warn",
                "summary": "Git repo found (could not read git log)",
                "detail": f"HEAD file mtime: {_iso_age_label(gmtime)}",
                "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
                "fix": "Check git safe.directory or permissions on WIKI_DIR.",
            })
    else:
        items.append({
            "id": "wiki_git",
            "name": "Knowledge Wiki Git Sync",
            "scope": "Single source of truth backup",
            "status": "warn",
            "summary": "No .git directory in WIKI_DIR",
            "detail": WIKI_DIR,
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "fix": "Initialize Git repo and enable scripts/wiki_git_sync.sh.",
        })

    ok_c = sum(1 for x in items if x["status"] == "ok")
    warn_c = sum(1 for x in items if x["status"] == "warn")
    err_c = sum(1 for x in items if x["status"] == "error")
    overall = "error" if err_c > 0 else ("warn" if warn_c > 0 else "ok")
    result = {
        "ok": True,
        "overall": overall,
        "counts": {"ok": ok_c, "warn": warn_c, "error": err_c},
        "checked_at": datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z"),
        "items": items,
    }
    _AUTH_HEALTH_CACHE["ts"] = now
    _AUTH_HEALTH_CACHE["data"] = result
    return result


def collect_status():
    # Auth & component checks (booleans only — NEVER return secret values)
    agy_dir = os.path.join(HOME, ".gemini", "antigravity-cli")
    agy_ok = os.path.isdir(agy_dir) and any(
        f for f in os.listdir(agy_dir) if f not in (".", "..")
    )
    google_cred = os.path.join(HOME, ".google_workspace_mcp", "credentials", f"{USER_EMAIL}.json")
    google_ok = bool(USER_EMAIL) and os.path.isfile(google_cred)
    tg_cfg = load_json(os.path.join(os.environ.get("TELEGRAM_CONFIG_DIR", os.path.join(HOME, ".config", "paperstreet-telegram")), "config.json"), {})
    tg_ok = bool(tg_cfg.get("bot_token")) and bool(tg_cfg.get("allowed_chat_id"))
    wa_db_ok = os.path.isfile(WA_DB_PATH)
    brave_enabled = os.environ.get("ENABLE_BRAVE_MCP", "false").lower() == "true"

    # Gmail manifest stats + realistic timeline backfill progress (now -> 2015-01)
    gm = load_json(os.path.join(WIKI_DIR, "gmail_manifest.json"), {})
    gm_threads = gm.get("threads", {})
    gm_compiled = sum(1 for v in gm_threads.values() if v.get("status") == "compiled")
    gm_ignored = sum(1 for v in gm_threads.values() if v.get("status") == "ignored_noise")
    gm_pending = sum(1 for v in gm_threads.values() if v.get("status") == "pending_distill")
    gm_slice = (gm.get("cursors") or {}).get("backfill_next_slice", "")
    gm_target = "2015-01"
    now_dt = datetime.datetime.now()
    now_ym = now_dt.year * 12 + now_dt.month
    tgt_ym = 2015 * 12 + 1
    gm_months_total = max(1, now_ym - tgt_ym + 1)
    gm_months_done = 0
    if re.match(r"^\d{4}-\d{2}$", gm_slice):
        sy, sm = int(gm_slice[:4]), int(gm_slice[5:7])
        gm_months_done = max(0, min(gm_months_total, now_ym - (sy * 12 + sm)))
    gm_months_left = max(0, gm_months_total - gm_months_done)
    gm_backfill_pct = round((gm_months_done / gm_months_total) * 100)

    # Drive manifest stats
    dm = load_json(os.path.join(WIKI_DIR, "manifest.json"), {})
    dm_files = dm.get("files", {})
    dm_vals = dm_files.values() if isinstance(dm_files, dict) else dm_files
    dm_compiled = sum(1 for v in dm_vals if v.get("status") == "compiled")
    dm_pending = sum(1 for v in dm_vals if v.get("status") == "pending")
    dm_total = dm_compiled + dm_pending

    # WhatsApp manifest stats
    wm = load_json(os.path.join(WIKI_DIR, "whatsapp_manifest.json"), {})
    wm_chats = wm.get("chats", {})
    wm_compiled = sum(1 for v in wm_chats.values() if v.get("status") == "compiled")
    wm_pending = sum(1 for v in wm_chats.values() if v.get("status") == "pending_distill")
    wm_ignored = sum(1 for v in wm_chats.values() if v.get("status") == "ignored_noise")
    wa_db = get_wa_counts()

    # Telegram User DM manifest stats
    tm = load_json(os.path.join(WIKI_DIR, "telegram_manifest.json"), {})
    tm_chats = tm.get("chats", {})
    tm_compiled = sum(1 for v in tm_chats.values() if v.get("status") == "compiled")
    tm_pending = sum(1 for v in tm_chats.values() if v.get("status") == "pending_distill")
    tm_ignored = sum(1 for v in tm_chats.values() if v.get("status") == "ignored_noise")
    tg_db = get_tg_user_counts()
    if not tm_chats and tg_db.get("chats", 0) > 0:
        tm_pending = tg_db["chats"]

    # Watcher heartbeat & trigger stats
    w_dir = os.environ.get("WATCHER_CONFIG_DIR", os.path.join(HOME, ".config", "paperstreet-watcher"))
    w_state = load_json(os.path.join(w_dir, "state.json"), {})
    hb_path = os.path.join(w_dir, "heartbeat")
    now_ts = datetime.datetime.now().timestamp()
    watcher_alive = os.path.isfile(hb_path) and (now_ts - os.path.getmtime(hb_path) < 90)
    triggers_24h = sum(1 for t in w_state.get("trigger_timestamps", []) if now_ts - t < 86400)

    # Urgent items & recent log
    urgent_md = read_tail(os.path.join(WIKI_DIR, "wiki", "syntheses", "urgent-action-items.md"), max_lines=45)
    recent_log = read_tail(os.path.join(WIKI_DIR, "log.md"), max_lines=40)

    if DEMO_MODE:
        demo_tokens = {
            "ok": True,
            "active_family": "gemini",
            "can_run_backfill": True,
            "reason": "Demo mode · local GPU routing enabled",
            "gemini": {
                "five_hour_used": 18,
                "five_hour_remaining": 82,
                "five_hour_reset": "",
                "weekly_used": 27,
                "weekly_remaining": 73,
                "weekly_reset": "",
            },
            "claude_gpt": {
                "five_hour_remaining": 91,
                "weekly_remaining": 84,
            },
        }
        return {
            "timestamp": datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z"),
            "timezone": os.environ.get("TZ", "UTC"),
            "auth": {
                "antigravity_cli": True,
                "google_workspace": True,
                "telegram_bridge": True,
                "telegram_user": True,
                "whatsapp_ro": True,
                "brave_mcp": True,
                "home_assistant": True,
                "searxng": True,
                "sip_voice": True,
                "local_llm": True,
                "cups_printer": True,
                "ibkr_mcp": False,
            },
            "gmail": {
                "compiled": gm_compiled or 428,
                "ignored": gm_ignored or 196,
                "pending": gm_pending or 14,
                "backfill_slice": gm_slice if gm_slice else "2024-03",
                "backfill_target": gm_target,
                "months_done": gm_months_done or 110,
                "months_total": gm_months_total or 144,
                "months_left": gm_months_left if gm_slice else 34,
                "backfill_pct": gm_backfill_pct or 76,
                "incremental_after": gm.get("cursors", {}).get("incremental_after", "2026-12-26"),
                "last_sync": gm.get("last_sync_at", "2026-12-26 09:00"),
            },
            "drive": {
                "compiled": dm_compiled or 142,
                "pending": dm_pending or 8,
                "total": dm_total or 150,
            },
            "whatsapp": {
                "compiled": wm_compiled or 64,
                "pending": wm_pending or 3,
                "ignored": wm_ignored or 18,
                "db_chats": wa_db.get("chats", 0) or 112,
                "db_messages": wa_db.get("messages", 0) or 18420,
                "incremental_after": wm.get("cursors", {}).get("incremental_after", "2026-12-26"),
            },
            "telegram": {
                "compiled": tm_compiled or 42,
                "pending": tm_pending or 6,
                "ignored": tm_ignored or 4,
                "db_chats": tg_db.get("chats", 0) or 52,
                "db_messages": tg_db.get("messages", 0) or 1840,
                "incremental_after": tm.get("cursors", {}).get("incremental_after", "2026-12-26"),
            },
            "graph": get_kb_index()["stats"],
            "watcher": {
                "alive": True,
                "triggers_24h": 7,
            },
            "tokens": demo_tokens,
            "batch_job": dict(_BATCH_STATE),
            "urgent_md": urgent_md,
            "recent_log": recent_log,
            "brave_http_port": os.environ.get("BRAVE_HTTP_PORT", "3000"),
            "brave_ui_port": os.environ.get("BRAVE_UI_PORT", "3001"),
        }

    tg_user_status, _ = get_tg_user_health()

    return {
        "timestamp": datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z"),
        "timezone": os.environ.get("TZ", "UTC"),
        "auth": {
            "antigravity_cli": agy_ok,
            "google_workspace": google_ok,
            "telegram_bridge": tg_ok,
            "telegram_user": tg_user_status,
            "whatsapp_ro": wa_db_ok,
            "brave_mcp": brave_enabled,
            "home_assistant": get_ha_status(),
            "searxng": get_searxng_status(),
            **get_extra_services_status(),
        },
        "gmail": {
            "compiled": gm_compiled,
            "ignored": gm_ignored,
            "pending": gm_pending,
            "backfill_slice": gm_slice or "-",
            "backfill_target": gm_target,
            "months_done": gm_months_done,
            "months_total": gm_months_total,
            "months_left": gm_months_left,
            "backfill_pct": gm_backfill_pct,
            "incremental_after": gm.get("cursors", {}).get("incremental_after", "-"),
            "last_sync": gm.get("last_sync_at", "-"),
        },
        "drive": {
            "compiled": dm_compiled,
            "pending": dm_pending,
            "total": dm_total,
        },
        "whatsapp": {
            "compiled": wm_compiled,
            "pending": wm_pending,
            "ignored": wm_ignored,
            "db_chats": wa_db.get("chats", 0),
            "db_messages": wa_db.get("messages", 0),
            "incremental_after": wm.get("cursors", {}).get("incremental_after", "-"),
        },
        "telegram": {
            "compiled": tm_compiled,
            "pending": tm_pending,
            "ignored": tm_ignored,
            "db_chats": tg_db.get("chats", 0),
            "db_messages": tg_db.get("messages", 0),
            "incremental_after": tm.get("cursors", {}).get("incremental_after", "-"),
        },
        "graph": get_kb_index()["stats"],
        "watcher": {
            "alive": watcher_alive,
            "triggers_24h": triggers_24h,
        },
        "tokens": get_token_recap(),
        "batch_job": dict(_BATCH_STATE),
        "urgent_md": urgent_md,
        "recent_log": recent_log,
        "brave_http_port": os.environ.get("BRAVE_HTTP_PORT", "3000"),
        "brave_ui_port": os.environ.get("BRAVE_UI_PORT", "3001"),
    }


def get_service_log(service_name, max_lines=120):
    """Read tail of a whitelisted service log file (never exposes secrets)."""
    logs_dir = os.path.join(HOME, "state-logs")
    if service_name == "wiki":
        return read_tail(os.path.join(WIKI_DIR, "log.md"), max_lines=max_lines) or "(wiki log empty)"
    if service_name in ("telegram-bridge", "telegram-user-bridge", "cron", "agy-cron", "event-watcher", "whatsapp-bridge"):
        return read_tail(os.path.join(logs_dir, f"{service_name}.log"), max_lines=max_lines) or f"(no logs yet for {service_name})"
    if service_name == "agy-cli":
        cli_log_dir = os.path.join(HOME, ".gemini", "antigravity-cli", "log")
        if os.path.isdir(cli_log_dir):
            files = sorted(
                (os.path.join(cli_log_dir, f) for f in os.listdir(cli_log_dir) if f.startswith("cli-")),
                key=os.path.getmtime,
                reverse=True,
            )
            if files:
                return f"# {os.path.basename(files[0])}\n" + read_tail(files[0], max_lines=max_lines)
        return "(no agy CLI logs yet)"
    return "(unknown service)"


def run_preflight():
    if DEMO_MODE:
        return {
            "mode": "demo",
            "gmail_pending": 14,
            "drive_pending": 8,
            "whatsapp_pending": 3,
            "telegram_pending": 6,
            "total_pending": 31,
            "action": "run_local_backfill",
            "summary": "31 items queued for zero-quota local GPU backfill (14 Gmail · 8 Drive · 3 WhatsApp · 6 Telegram)",
            "telegram": {
                "total_pending_chats": 6,
                "new_messages_count": 2,
                "requeued_expanded_chats": [],
                "next_backfill_chats": [
                    {"chat_id": "1001", "name": "Alex Rivera", "username": "arivera", "msg_count": 124, "window_limit": 400},
                ],
            },
        }
    script = os.path.join(HOMELAB_DIR, "scripts", "cron_preflight.py")
    if not os.path.isfile(script):
        return {"error": "cron_preflight.py not found"}
    try:
        proc = subprocess.run(
            ["python3", script],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode == 0:
            return json.loads(proc.stdout)
        return {"error": proc.stderr.strip() or f"exit {proc.returncode}"}
    except Exception as e:
        return {"error": str(e)}


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<meta name="theme-color" content="#0b0f17" />
<meta name="apple-mobile-web-app-capable" content="yes" />
<title>PaperStreetAI — Dashboard</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg" />
<link rel="apple-touch-icon" href="/icon-192.png" />
<link rel="manifest" href="/site.webmanifest" />
<style>
  :root {
    --bg: #140b11;
    --card: rgba(29, 17, 25, 0.88);
    --border: rgba(244, 114, 182, 0.18);
    --text: #fdf2f8;
    --muted: #b89aab;
    --accent: #f472b6;
    --ok: #22c55e;
    --warn: #f59e0b;
    --err: #ef4444;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 20px 24px;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
    background:
      radial-gradient(760px circle at 10% -5%, rgba(244, 114, 182, 0.24), transparent 60%),
      radial-gradient(640px circle at 92% 10%, rgba(251, 113, 133, 0.17), transparent 56%),
      linear-gradient(160deg, #1b0e17 0%, #140b11 55%, #0f080d 100%);
    background-attachment: fixed;
    color: var(--text);
    line-height: 1.5;
  }
  .wrap { max-width: 1180px; margin: 0 auto; }
  header {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 12px; margin-bottom: 14px;
  }
  h1 { margin: 0; font-size: 1.35rem; letter-spacing: -0.02em; display: flex; align-items: center; gap: 10px; }
  .pill { font-size: 0.72rem; padding: 3px 9px; border-radius: 999px; background: #1c273a; color: var(--accent); font-weight: 600; }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  button, a.btn {
    background: #1c273a; color: var(--text); border: 1px solid var(--border);
    padding: 7px 13px; border-radius: 8px; cursor: pointer; font-size: 0.84rem;
    text-decoration: none; transition: background 0.15s, border-color 0.15s;
  }
  button:hover, a.btn:hover { background: #26344d; border-color: var(--accent); }
  button:disabled { opacity: 0.6; cursor: wait; }
  .meta { color: var(--muted); font-size: 0.8rem; }
  .badges-row { display: flex; flex-wrap: wrap; align-items: center; gap: 12px 20px; margin-bottom: 16px; }
  .badge-group { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .group-label {
    font-size: 0.7rem; font-weight: 700; letter-spacing: 0.08em; text-transform: uppercase;
    color: var(--muted); padding: 4px 8px; border-radius: 6px; background: #101622;
    border: 1px solid var(--border);
  }
  .badge {
    display: inline-flex; align-items: center; gap: 7px;
    background: var(--card); border: 1px solid var(--border);
    padding: 6px 11px; border-radius: 9px; font-size: 0.8rem;
  }
  .badge.clickable { cursor: pointer; transition: border-color 0.15s, background 0.15s; }
  .badge.clickable:hover, .badge.clickable.open { border-color: var(--accent); background: #1c273a; }
  #led-log-popup {
    display: none; background: var(--card); border: 1px solid var(--accent);
    border-radius: 12px; padding: 14px 16px; margin-bottom: 16px;
    box-shadow: 0 10px 28px rgba(0, 0, 0, 0.45);
  }
  #led-log-popup.open { display: block; }
  .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
  .dot.ok { background: var(--ok); box-shadow: 0 0 8px var(--ok); }
  .dot.miss { background: var(--err); }
  .dot.off { background: var(--muted); }
  .tabs {
    display: flex; gap: 6px; border-bottom: 1px solid var(--border);
    margin-bottom: 18px; padding-bottom: 0;
  }
  .tab-btn {
    background: transparent; border: none; border-bottom: 2px solid transparent;
    border-radius: 8px 8px 0 0; padding: 9px 16px; color: var(--muted);
    font-weight: 600; font-size: 0.88rem; cursor: pointer;
  }
  .tab-btn:hover { color: var(--text); background: #131a26; border-color: transparent; }
  .tab-btn.active { color: var(--accent); border-bottom-color: var(--accent); background: #131a26; }
  .tab-pane { display: none; }
  .tab-pane.active { display: block; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 14px; margin-bottom: 16px; }
  .card {
    background: var(--card); border: 1px solid var(--border);
    border-radius: 14px; padding: 18px; margin-bottom: 16px;
  }
  .card.urgent { border-color: rgba(245, 158, 11, 0.45); }
  .card h2 { margin: 0 0 10px; font-size: 0.88rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }
  .card.urgent h2 { color: var(--warn); }
  .big { font-size: 1.75rem; font-weight: 700; margin-bottom: 4px; }
  .sub { font-size: 0.82rem; color: var(--muted); }
  .bar { position: relative; height: 8px; background: #1e293b; border-radius: 999px; overflow: hidden; margin: 10px 0 8px; }
  .bar-cap::after { content: ""; position: absolute; left: 50%; top: 0; bottom: 0; width: 2px; background: rgba(255, 255, 255, 0.45); pointer-events: none; }
  .bar > div { height: 100%; background: linear-gradient(90deg, #3b82f6, #22c55e); transition: width 0.3s; }
  pre {
    background: #0d131f; border: 1px solid var(--border); border-radius: 10px;
    padding: 14px; font-size: 0.8rem; color: #cbd5e1; overflow-x: auto;
    max-height: 460px; white-space: pre-wrap; margin: 0;
  }
  .panel-hdr { display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 10px; }
  .panel-hdr h2 { margin: 0; }
  .brave-frame-wrap { border-radius: 10px; overflow: hidden; border: 1px solid var(--border); background: #000; }
  .brave-frame-wrap iframe { width: 100%; height: 74vh; border: 0; display: block; transition: height 0.2s; }
  .brave-frame-wrap.tall iframe { height: 88vh; }
  /* Obsidian-style Knowledge Base Explorer */
  .kb-shell { display: grid; grid-template-columns: 290px 1fr; gap: 14px; align-items: start; }
  @media (max-width: 860px) { .kb-shell { grid-template-columns: 1fr; } }
  .kb-side { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 12px; display: flex; flex-direction: column; gap: 10px; max-height: 78vh; }
  .kb-search { width: 100%; box-sizing: border-box; background: #0d1117; color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; font-size: 0.82rem; }
  .kb-filters { display: flex; flex-wrap: wrap; gap: 5px; }
  .kb-pill { background: #0d131f; border: 1px solid var(--border); color: var(--muted); border-radius: 999px; padding: 3px 9px; font-size: 0.72rem; cursor: pointer; }
  .kb-pill.active { border-color: var(--accent); color: var(--accent); background: rgba(56,189,248,0.12); }
  .kb-list { overflow-y: auto; flex: 1; display: flex; flex-direction: column; gap: 3px; min-height: 220px; }
  .kb-orig-bar { display: flex; flex-wrap: wrap; gap: 6px; padding: 8px 0 10px; border-bottom: 1px solid var(--border); margin-bottom: 8px; }
  .kb-orig-btn { display: inline-flex; align-items: center; gap: 5px; padding: 5px 10px; border-radius: 999px; font-size: 0.76rem; font-weight: 600; text-decoration: none; cursor: pointer; border: 1px solid var(--border); background: #0f172a; color: var(--text); }
  .kb-orig-btn:hover { border-color: var(--accent); color: var(--accent); }
  .kb-orig-btn.wa { border-color: rgba(34,197,94,0.45); background: rgba(34,197,94,0.12); color: #86efac; }
  .kb-orig-btn.drive { border-color: rgba(56,189,248,0.45); background: rgba(56,189,248,0.12); color: #7dd3fc; }
  .kb-orig-btn.gmail { border-color: rgba(248,113,113,0.45); background: rgba(248,113,113,0.12); color: #fca5a5; }
  .kb-orig-btn.ha { border-color: rgba(167,139,250,0.45); background: rgba(167,139,250,0.12); color: #ddd6fe; }
  .wa-modal-bg { position: fixed; inset: 0; background: rgba(2,6,23,0.78); z-index: 9999; display: none; align-items: center; justify-content: center; padding: 16px; }
  .wa-modal { width: 100%; max-width: 780px; max-height: 86vh; background: #0f172a; border: 1px solid var(--border); border-radius: 16px; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 24px 60px rgba(0,0,0,0.6); }
  .wa-modal-hdr { display: flex; justify-content: space-between; align-items: center; gap: 10px; padding: 12px 16px; border-bottom: 1px solid var(--border); background: #111827; }
  .wa-modal-search { display: flex; gap: 8px; padding: 10px 14px; border-bottom: 1px solid var(--border); background: #0b1120; }
  .wa-modal-body { flex: 1; overflow-y: auto; padding: 14px; display: flex; flex-direction: column; gap: 8px; }
  .wa-msg { max-width: 82%; padding: 8px 12px; border-radius: 12px; font-size: 0.83rem; line-height: 1.42; word-break: break-word; }
  .wa-msg.me { align-self: flex-end; background: #14532d; border: 1px solid rgba(34,197,94,0.35); color: #f0fdf4; }
  .wa-msg.them { align-self: flex-start; background: #1e293b; border: 1px solid var(--border); color: #f1f5f9; }
  .wa-msg-meta { font-size: 0.69rem; color: var(--muted); margin-bottom: 3px; display: flex; justify-content: space-between; gap: 10px; }
  /* Overview AGY Chat (App replica) */
  .overview-split { display: grid; grid-template-columns: 1.25fr 1fr; gap: 14px; align-items: start; }
  @media (max-width: 920px) { .overview-split { grid-template-columns: 1fr; } }
  .ps-chat-card { display: flex; flex-direction: column; height: 64vh; min-height: 420px; max-height: 760px; padding: 0; overflow: hidden; }
  .ps-chat-hdr { display: flex; justify-content: space-between; align-items: center; gap: 8px; padding: 12px 15px; border-bottom: 1px solid var(--border); background: #0f172a; }
  .ps-chat-msgs { flex: 1; overflow-y: auto; padding: 14px; display: flex; flex-direction: column; gap: 9px; background: #0b1120; }
  .ps-bubble { max-width: 84%; padding: 10px 13px; border-radius: 14px; font-size: 0.86rem; line-height: 1.45; white-space: pre-wrap; word-break: break-word; }
  .ps-bubble.user { align-self: flex-end; background: #1d4ed8; color: #fff; border-bottom-right-radius: 4px; }
  .ps-bubble.assistant { align-self: flex-start; background: #1e293b; color: #f1f5f9; border: 1px solid var(--border); border-bottom-left-radius: 4px; }
  .ps-chat-status { font-size: 0.75rem; color: #fde68a; background: #1f2937; padding: 6px 14px; display: none; }
  .ps-chat-input { display: flex; gap: 8px; align-items: center; padding: 10px 12px; border-top: 1px solid var(--border); background: #111827; }
  .ps-chat-input input { flex: 1; background: #0b1120; color: var(--text); border: 1px solid var(--border); border-radius: 999px; padding: 10px 15px; font-size: 0.88rem; outline: none; }
  .ps-chat-input input:focus { border-color: #38bdf8; }
  .ps-circle-btn { width: 42px; height: 42px; border-radius: 50%; border: none; color: #fff; font-size: 1.05rem; display: inline-flex; align-items: center; justify-content: center; cursor: pointer; flex-shrink: 0; padding: 0; }
  .ps-circle-btn.send { background: #0284c7; }
  .ps-circle-btn.mic { background: #7c3aed; }
  .ps-circle-btn.rec { background: #dc2626; }
  .kb-item { display: flex; align-items: center; justify-content: space-between; gap: 6px; padding: 6px 8px; border-radius: 7px; cursor: pointer; font-size: 0.8rem; color: #cbd5e1; border: 1px solid transparent; }
  .kb-item:hover { background: #131c2e; }
  .kb-item.active { background: rgba(56,189,248,0.14); border-color: rgba(56,189,248,0.4); color: #fff; }
  .kb-item-title { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; }
  .kb-dot { width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; }
  .kb-dot.entities { background: #a78bfa; }
  .kb-dot.concepts { background: #38bdf8; }
  .kb-dot.syntheses { background: #f59e0b; }
  .kb-dot.sources { background: #64748b; }
  .kb-dot.root { background: #22c55e; }
  .kb-cnt { font-size: 0.68rem; color: var(--muted); flex-shrink: 0; }
  .kb-main { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 16px; min-height: 74vh; display: flex; flex-direction: column; }
  .kb-bar { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; border-bottom: 1px solid var(--border); padding-bottom: 10px; margin-bottom: 12px; }
  .kb-crumb { font-size: 0.82rem; color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .kb-crumb b { color: var(--text); }
  .kb-md { font-size: 0.88rem; line-height: 1.6; color: #dbe4f0; overflow-y: auto; max-height: 62vh; padding-right: 6px; }
  .kb-md h1 { font-size: 1.35rem; margin: 0 0 10px; color: #f8fafc; border-bottom: 1px solid var(--border); padding-bottom: 6px; }
  .kb-md h2 { font-size: 1.05rem; margin: 16px 0 8px; color: var(--accent); text-transform: none; letter-spacing: 0; }
  .kb-md h3 { font-size: 0.94rem; margin: 12px 0 6px; color: #c4b5fd; }
  .kb-md ul, .kb-md ol { margin: 6px 0 10px 20px; padding: 0; }
  .kb-md li { margin-bottom: 4px; }
  .kb-md code { background: #0d131f; border: 1px solid var(--border); border-radius: 4px; padding: 1px 5px; font-size: 0.8rem; color: #93c5fd; }
  .kb-md pre { margin: 10px 0; max-height: 300px; }
  .kb-md blockquote { border-left: 3px solid var(--accent); margin: 8px 0; padding: 4px 12px; color: var(--muted); background: rgba(56,189,248,0.05); border-radius: 0 6px 6px 0; }
  .kb-md table { border-collapse: collapse; width: 100%; margin: 10px 0; font-size: 0.8rem; }
  .kb-md th, .kb-md td { border: 1px solid var(--border); padding: 6px 8px; text-align: left; }
  .kb-md th { background: #0d131f; color: var(--accent); }
  .kb-md a { color: var(--accent); }
  .wikilink { display: inline-block; background: rgba(167,139,250,0.16); color: #c4b5fd; border: 1px solid rgba(167,139,250,0.35); border-radius: 5px; padding: 0 6px; font-size: 0.82rem; cursor: pointer; text-decoration: none; }
  .wikilink:hover { background: rgba(167,139,250,0.3); color: #fff; }
  .wikilink.missing { background: rgba(100,116,139,0.15); color: #94a3b8; border-style: dashed; border-color: rgba(148,163,184,0.35); cursor: default; }
  .kb-backlinks { margin-top: 16px; border-top: 1px solid var(--border); padding-top: 12px; }
  .kb-backlinks h3 { margin: 0 0 8px; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); }
  .kb-bl-wrap { display: flex; flex-wrap: wrap; gap: 6px; }
  .kb-graph-wrap { position: relative; flex: 1; min-height: 62vh; background: #090e1a; border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }
  .kb-graph-wrap canvas { width: 100%; height: 62vh; display: block; cursor: grab; }
  .kb-graph-wrap canvas:active { cursor: grabbing; }
  .kb-graph-ctrl { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; font-size: 0.76rem; color: var(--muted); margin-bottom: 8px; }
  .kb-graph-ctrl label { display: inline-flex; align-items: center; gap: 4px; cursor: pointer; }
  .kb-legend { display: inline-flex; gap: 10px; align-items: center; margin-left: auto; flex-wrap: wrap; }
  .kb-legend span { display: inline-flex; align-items: center; gap: 4px; }
  .kb-snippet { font-size: 0.72rem; color: var(--muted); white-space: normal; line-height: 1.35; margin-top: 2px; }
  /* Mobile-friendly responsive layout */
  @media (max-width: 768px) {
    body { padding: 12px 12px 24px; }
    header { gap: 8px; margin-bottom: 10px; }
    h1 { font-size: 1.15rem; }
    button, a.btn { min-height: 40px; padding: 8px 12px; font-size: 0.85rem; }
    .badges-row { gap: 8px; margin-bottom: 12px; }
    .badge { font-size: 0.76rem; padding: 5px 9px; }
    .tabs {
      overflow-x: auto; flex-wrap: nowrap; -webkit-overflow-scrolling: touch;
      scrollbar-width: none; gap: 4px; margin-bottom: 14px; padding-bottom: 2px;
    }
    .tabs::-webkit-scrollbar { display: none; }
    .tab-btn { white-space: nowrap; flex-shrink: 0; padding: 10px 12px; font-size: 0.84rem; min-height: 42px; }
    .grid { grid-template-columns: 1fr; gap: 10px; margin-bottom: 12px; }
    .card { padding: 14px; border-radius: 12px; margin-bottom: 12px; }
    .big { font-size: 1.45rem; }
    .panel-hdr { flex-wrap: wrap; gap: 8px; }
    pre { padding: 10px; font-size: 0.74rem; max-height: 360px; word-break: break-word; }
    .brave-frame-wrap iframe { height: 65vh; }
    .kb-side { max-height: 42vh; }
    .kb-list { min-height: 120px; }
    .kb-main { min-height: 55vh; padding: 12px; }
    .kb-md { max-height: none; font-size: 0.86rem; }
    .kb-md table { display: block; overflow-x: auto; white-space: nowrap; }
    .kb-graph-wrap, .kb-graph-wrap canvas { min-height: 50vh; height: 50vh; }
    .kb-legend { margin-left: 0; }
  }
  @media (max-width: 480px) {
    body { padding: 10px 10px 20px; }
    .group-label { width: 100%; text-align: center; }
    #voice-call-bar button { flex: 1; }
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>PaperStreetAI <span class="pill">Dashboard</span></h1>
      <div class="meta" id="ts">Loading...</div>
    </div>
    <div class="actions">
      <button onclick="loadStatus()">Refresh</button>
    </div>
  </header>

  <nav class="tabs">
    <button class="tab-btn active" data-tab="overview" onclick="switchTab('overview')">🫧 Marla</button>
    <button class="tab-btn" data-tab="kb" onclick="switchTab('kb')">🧠 Knowledge Base</button>
    <button class="tab-btn" data-tab="browser" id="tab-browser-btn" onclick="switchTab('browser')" style="display:none">Brave Browser</button>
    <button class="tab-btn" data-tab="log" onclick="switchTab('log')">Activity Log</button>
    <button class="tab-btn" data-tab="batch" onclick="switchTab('batch')">📥 Imports &amp; Batch</button>
    <button class="tab-btn" data-tab="auth" id="tab-auth-btn" onclick="switchTab('auth')">🔐 Auth <span id="tab-auth-dot" style="display:inline-block;width:7px;height:7px;border-radius:50%;margin-left:5px;background:#64748b;vertical-align:middle;"></span></button>
  </nav>

  <!-- TAB 1: ASSISTANT (AGY Chat + Live Voice + Agent Services/MCPs + Urgent Items) -->
  <section id="pane-overview" class="tab-pane active">
    <div class="overview-split">
      <div style="display:flex;flex-direction:column;gap:12px;">
        <div class="card ps-chat-card" style="margin-bottom:0;">
          <div class="ps-chat-hdr">
            <div style="display:flex;align-items:center;gap:8px;">
              <span style="font-size:1.1rem;">🫧</span>
              <h2 style="margin:0;">Marla</h2>
              <span class="pill" style="font-size:.66rem;">Synced</span>
            </div>
            <div style="display:flex;align-items:center;gap:6px;">
              <label style="font-size:.74rem;color:var(--muted);display:flex;align-items:center;gap:4px;cursor:pointer;" title="Auto voice reply (TTS)">
                <input type="checkbox" id="ps-chat-tts" /> TTS
              </label>
              <button onclick="resetPsWebChat()" style="padding:4px 9px;font-size:.73rem;" title="Start a new chat session">↺ Reset</button>
            </div>
          </div>
          <div id="ps-chat-status" class="ps-chat-status"></div>
          <div id="ps-chat-msgs" class="ps-chat-msgs">
            <div style="color:var(--muted);font-size:.82rem;text-align:center;padding:24px 0;">Loading conversation…</div>
          </div>
          <div class="ps-chat-input">
            <input id="ps-chat-in" type="text" placeholder="Ask Marla…" autocomplete="off" oninput="updatePsActionBtn()" onkeydown="if(event.key==='Enter')sendPsWebChat()" />
            <button id="ps-chat-action" class="ps-circle-btn mic" onclick="onPsActionClick()" title="Send / Voice">🎤</button>
          </div>
        </div>

        <!-- Live Voice + AI Agent Services & MCPs underneath the chat form -->
        <div class="card" style="margin-bottom:0;padding:12px 14px;">
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:10px;">
            <span style="font-size:.74rem;font-weight:700;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);">Marla Voice, Services &amp; MCPs</span>
            <button id="voice-call-toggle-btn" onclick="toggleVoiceCall()" style="color:#34d399;border:1px solid #1f3a33;background:#0d1a18;border-radius:8px;padding:6px 12px;font-weight:600;">📞 Talk to Marla</button>
          </div>

          <div id="voice-call-bar" style="display:none;margin-bottom:12px;padding:10px 12px;border-radius:10px;border:1px solid #1f3a33;background:#0d1a18;">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
              <div style="display:flex;align-items:center;gap:10px;">
                <span id="voice-dot" style="width:10px;height:10px;border-radius:50%;background:#64748b;display:inline-block;"></span>
                <strong style="font-size:.88rem;color:#e2e8f0;">Talk to Marla (Live Voice • Gemini Live HD)</strong>
                <span id="voice-status" style="font-size:.8rem;color:#94a3b8;">Ready</span>
              </div>
              <div style="display:flex;gap:8px;">
                <button id="voice-mute-btn" onclick="toggleVoiceMute()" style="display:none;">🎙️ Mute</button>
                <button onclick="stopVoiceCall()" style="background:#7f1d1d;border-color:#991b1b;color:#fecaca;">🛑 Hang up</button>
              </div>
            </div>
            <div id="voice-log" style="margin-top:8px;font-family:monospace;font-size:.75rem;color:#94a3b8;max-height:90px;overflow:auto;"></div>
          </div>

          <div class="badges-row" style="margin-bottom:0;">
            <div class="badge-group" id="service-badges"></div>
            <div class="badge-group" id="mcp-badges"></div>
          </div>

          <div id="led-log-popup" style="margin-top:12px;margin-bottom:0;">
            <div class="panel-hdr">
              <h2 id="led-log-title" style="color:var(--accent); font-size:0.85rem;">Service Logs</h2>
              <div class="actions">
                <button onclick="refreshLedLog()">Refresh</button>
                <button onclick="closeLedLog()">Close</button>
              </div>
            </div>
            <pre id="led-log-pre" style="max-height:300px;">Loading...</pre>
          </div>
        </div>
      </div>

      <div style="display:flex;flex-direction:column;gap:14px;">
        <div class="card urgent" style="margin-bottom:0;">
          <div class="panel-hdr" style="margin-bottom:8px;">
            <h2>Urgent Action Items</h2>
            <button onclick="openKBNote('wiki/syntheses/urgent-action-items.md')" style="padding:3px 9px;font-size:.72rem;">Open Note →</button>
          </div>
          <div id="urgent-md" class="kb-md" style="padding:2px 4px;max-height:260px;overflow-y:auto;">No urgent items recorded.</div>
        </div>

        <div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(210px,1fr));margin-bottom:0;">
          <div class="card" style="margin-bottom:0">
            <h2>Token Quota (Cap: 50% of 5h)</h2>
            <div class="big" id="tk-pct">-</div>
            <div class="sub" id="tk-sub">5-Hour window: -</div>
            <div class="bar bar-cap" title="50% cron backfill floor"><div id="tk-bar-5h" style="width:0%"></div></div>
            <div class="sub" id="tk-wk-sub" style="margin-top:8px;">Weekly window: -</div>
            <div class="bar"><div id="tk-bar-wk" style="width:0%"></div></div>
            <div class="sub" id="tk-meta"></div>
          </div>
        </div>
      </div>
    </div>
  </section>

  <!-- TAB KB: OBSIDIAN-STYLE KNOWLEDGE BASE + RAG SEARCH + GRAPH VIEW -->
  <section id="pane-kb" class="tab-pane">
    <div class="card" style="margin-bottom:12px;">
      <div class="panel-hdr" style="margin-bottom:6px;">
        <h2>Knowledge Graph</h2>
        <button onclick="loadStatus();loadKB(false);" style="padding:3px 9px;font-size:.72rem;">Refresh</button>
      </div>
      <div class="big" id="gr-woven">-</div>
      <div class="sub" id="gr-sub">Entities: - • Concepts: - • Syntheses: -</div>
      <div class="bar"><div id="gr-bar" style="width:0%"></div></div>
      <div class="sub" id="gr-meta"></div>
    </div>
    <div class="kb-shell">
      <aside class="kb-side">
        <div style="display:flex;gap:6px;">
          <input id="kb-search" class="kb-search" type="text" placeholder="Filter or press Enter for RAG search..." oninput="onKBFilterInput()" onkeydown="if(event.key==='Enter')runKBRagSearch()" />
          <button onclick="runKBRagSearch()" title="Hybrid RAG search (BM25 + TF-IDF)" style="padding:6px 10px;white-space:nowrap;">🔍 RAG</button>
        </div>
        <div class="kb-filters" id="kb-filters">
          <button class="kb-pill active" data-cat="all" onclick="setKBCategory('all')">All</button>
          <button class="kb-pill" data-cat="entities" onclick="setKBCategory('entities')"><i class="kb-dot entities" style="display:inline-block;margin-right:5px;vertical-align:middle;"></i>Entities</button>
          <button class="kb-pill" data-cat="concepts" onclick="setKBCategory('concepts')"><i class="kb-dot concepts" style="display:inline-block;margin-right:5px;vertical-align:middle;"></i>Concepts</button>
          <button class="kb-pill" data-cat="syntheses" onclick="setKBCategory('syntheses')"><i class="kb-dot syntheses" style="display:inline-block;margin-right:5px;vertical-align:middle;"></i>Syntheses</button>
          <button class="kb-pill" data-cat="sources" onclick="setKBCategory('sources')"><i class="kb-dot sources" style="display:inline-block;margin-right:5px;vertical-align:middle;"></i>Sources</button>
        </div>
        <div id="kb-search-banner" style="display:none;font-size:.73rem;color:var(--accent);display:none;justify-content:space-between;align-items:center;">
          <span id="kb-search-info"></span>
          <a href="#" onclick="clearKBRagSearch();return false;" style="color:var(--muted);text-decoration:underline;">Clear</a>
        </div>
        <div class="kb-list" id="kb-list">
          <div style="color:var(--muted);font-size:.8rem;padding:8px;">Loading Knowledge Base...</div>
        </div>
      </aside>
      <main class="kb-main">
        <div class="kb-bar">
          <div class="kb-crumb" id="kb-crumb">Select a note or switch to Graph View</div>
          <div class="actions" style="display:flex;gap:6px;flex-wrap:wrap;">
            <button id="kb-back-btn" onclick="kbGoBack()" disabled>◀ Back</button>
            <button id="kb-mode-note" onclick="setKBMode('note')" style="border-color:var(--accent);color:var(--accent);">📄 Note</button>
            <button id="kb-mode-graph" onclick="setKBMode('graph')">🕸️ Graph</button>
            <button onclick="loadKB(true)">Refresh</button>
          </div>
        </div>
        <div id="kb-note-view">
          <div class="kb-orig-bar" id="kb-orig-bar" style="display:none;"></div>
          <div class="kb-md" id="kb-md">
            <div style="color:var(--muted);padding:24px 8px;">Select a note from the sidebar, run a <b>🔍 RAG</b> semantic/hybrid query, or open <b>🕸️ Graph</b> to explore links visually.</div>
          </div>
          <div class="kb-backlinks" id="kb-backlinks" style="display:none;">
            <h3 id="kb-bl-title">Linked Mentions (Backlinks)</h3>
            <div class="kb-bl-wrap" id="kb-bl-wrap"></div>
          </div>
        </div>
        <div id="kb-graph-view" style="display:none;flex-direction:column;flex:1;">
          <div class="kb-graph-ctrl">
            <label><input type="checkbox" id="kb-g-isolated" onchange="initKBGraph()" /> Show isolated</label>
            <button onclick="resetKBGraphView()" style="padding:3px 8px;font-size:.72rem;">Reset Zoom</button>
            <span style="font-size:.72rem;margin-left:auto;">Drag nodes • Scroll zoom • Click node to open</span>
          </div>
          <div class="kb-graph-wrap">
            <canvas id="kb-canvas"></canvas>
          </div>
        </div>
      </main>
    </div>
    <div class="wa-modal-bg" id="wa-modal-bg" onclick="if(event.target===this)closeWaModal()">
      <div class="wa-modal">
        <div class="wa-modal-hdr">
          <div>
            <b id="wa-modal-title">💬 WhatsApp Chat</b>
            <div id="wa-modal-sub" style="font-size:.73rem;color:var(--muted);"></div>
          </div>
          <button onclick="closeWaModal()" style="padding:5px 10px;">✕ Close</button>
        </div>
        <div class="wa-modal-search">
          <input id="wa-modal-q" type="search" placeholder="Search messages in this chat…" style="flex:1;background:#0f172a;color:var(--text);border:1px solid var(--border);border-radius:8px;padding:7px 10px;font-size:.82rem;" onkeydown="if(event.key==='Enter')openWaThread(WA_VIEW.jid, true)" />
          <button onclick="openWaThread(WA_VIEW.jid, true)">🔍 Search</button>
        </div>
        <div class="wa-modal-body" id="wa-modal-body"></div>
        <div style="padding:10px 14px;border-top:1px solid var(--border);display:flex;justify-content:center;background:#111827;">
          <button id="wa-more-btn" onclick="openWaThread(WA_VIEW.jid, false)" style="display:none;">⬆️ Load older messages</button>
        </div>
      </div>
    </div>
  </section>

  <!-- TAB 2: BRAVE BROWSER -->
  <section id="pane-browser" class="tab-pane">
    <div class="card">
      <div class="panel-hdr">
        <h2>Brave Browser (KasmVNC + Internal CDP MCP)</h2>
        <div class="actions">
          <span class="badge" id="brave-state-pill"><span class="dot off"></span>Checking…</span>
          <button onclick="toggleBravePower()" id="brave-power-btn">Start / Stop</button>
          <button onclick="toggleBraveSize()" id="brave-size-btn">Expand Tall</button>
          <a class="btn" id="brave-link" href="#" target="_blank">Open in New Tab</a>
        </div>
      </div>
      <div class="brave-frame-wrap" id="brave-frame-wrap">
        <iframe id="brave-iframe" allow="clipboard-read; clipboard-write; fullscreen"></iframe>
      </div>
    </div>
  </section>

  <!-- TAB 3: ACTIVITY & SERVICE LOGS -->
  <section id="pane-log" class="tab-pane">
    <div class="card">
      <div class="panel-hdr">
        <h2 id="log-title">Service &amp; Activity Logs</h2>
        <div class="actions">
          <button onclick="selectLog('telegram-bridge')">Telegram Bridge</button>
          <button onclick="selectLog('telegram-user-bridge')">Telegram User</button>
          <button onclick="selectLog('whatsapp-bridge')">WhatsApp Bridge</button>
          <button onclick="selectLog('cron')">Cron</button>
          <button onclick="selectLog('event-watcher')">Event Watcher</button>
          <button onclick="selectLog('agy-cli')">Antigravity CLI</button>
          <button onclick="selectLog('wiki')">Wiki log.md</button>
        </div>
      </div>
      <pre id="log-pre" style="max-height:72vh;">Loading logs...</pre>
    </div>
  </section>

  <!-- TAB 4: BATCH & PREFLIGHT -->
  <section id="pane-batch" class="tab-pane">
    <div class="grid" style="margin-bottom:14px;">
      <div class="card" style="margin-bottom:0">
        <h2>Gmail Backfill</h2>
        <div class="big" id="gm-compiled">-</div>
        <div class="sub" id="gm-sub">Slice: -</div>
        <div class="bar"><div id="gm-bar" style="width:0%"></div></div>
        <div class="sub" id="gm-meta"></div>
      </div>
      <div class="card" style="margin-bottom:0">
        <h2>Google Drive</h2>
        <div class="big" id="dr-compiled">-</div>
        <div class="sub" id="dr-sub">Pending: -</div>
        <div class="bar"><div id="dr-bar" style="width:0%"></div></div>
        <div class="sub" id="dr-meta"></div>
      </div>
      <div class="card" style="margin-bottom:0">
        <h2>WhatsApp (Read-Only)</h2>
        <div class="big" id="wa-compiled">-</div>
        <div class="sub" id="wa-sub">Synced DB: -</div>
        <div class="bar"><div id="wa-bar" style="width:0%"></div></div>
        <div class="sub" id="wa-meta"></div>
      </div>
      <div class="card" style="margin-bottom:0">
        <h2>Telegram DMs (Read-Only)</h2>
        <div class="big" id="tg-compiled">-</div>
        <div class="sub" id="tg-sub">Synced DB: -</div>
        <div class="bar"><div id="tg-bar" style="width:0%"></div></div>
        <div class="sub" id="tg-meta"></div>
      </div>
    </div>
    <div class="card" id="llm-routing-card">
      <div class="panel-hdr">
        <h2 style="margin:0;">🧠 LLM Routing &amp; Local GPU LLM</h2>
        <div class="actions" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
          <span id="local-llm-status-badge" class="badge"><span class="dot off"></span>Checking…</span>
          <button onclick="wakeLocalLlmNow()" id="local-llm-wake-btn" style="padding:5px 10px;font-size:.76rem;">⚡ Wake GPU (WoL)</button>
          <button onclick="loadLLMRouting()" style="padding:5px 10px;font-size:.76rem;">Refresh</button>
        </div>
      </div>
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px;margin-top:8px;">
        <label style="font-size:.78rem;color:var(--muted);display:flex;flex-direction:column;gap:4px;">
          Agents (Chat / Telegram / Voice)
          <select id="llm-agents-mode" style="background:#0d1117;color:var(--text);border:1px solid var(--border);border-radius:7px;padding:7px 10px;font-size:.82rem;">
            <option value="cloud">☁️ Cloud (gemini-helium-medium)</option>
            <option value="cloud_first">🔁 Cloud → Local fallback</option>
            <option value="auto">🔄 Local → Cloud fallback</option>
            <option value="local">⚡ Local (GPU only)</option>
          </select>
        </label>
        <label style="font-size:.78rem;color:var(--muted);display:flex;flex-direction:column;gap:4px;">
          Backfill &amp; Graph Weaver
          <select id="llm-backfill-mode" style="background:#0d1117;color:var(--text);border:1px solid var(--border);border-radius:7px;padding:7px 10px;font-size:.82rem;">
            <option value="cloud">☁️ Cloud (gemini-helium-medium)</option>
            <option value="cloud_first">🔁 Cloud → Local fallback</option>
            <option value="auto">🔄 Local → Cloud fallback</option>
            <option value="local">⚡ Local (GPU only)</option>
          </select>
        </label>
        <label style="font-size:.78rem;color:var(--muted);display:flex;flex-direction:column;gap:4px;">
          Local Model (GPU)
          <select id="llm-local-model" style="background:#0d1117;color:var(--text);border:1px solid var(--border);border-radius:7px;padding:7px 10px;font-size:.82rem;">
            <option value="inkling-2-mini-gsq-rco-iq3_s">Inkling 2 Mini (IQ3_S · VRAM fast)</option>
            <option value="qwen4-35b-a3b-ud-iq3_xxs">Qwen4 35B-A3B (UD-IQ3_XXS)</option>
          </select>
        </label>
        <label style="font-size:.78rem;color:var(--muted);display:flex;flex-direction:column;gap:4px;">
          Auto-suspend GPU (idle)
          <select id="llm-suspend-min" style="background:#0d1117;color:var(--text);border:1px solid var(--border);border-radius:7px;padding:7px 10px;font-size:.82rem;">
            <option value="0">Off (never auto-suspend)</option>
            <option value="15">15 min</option>
            <option value="25">25 min</option>
            <option value="45">45 min</option>
            <option value="60">60 min</option>
          </select>
        </label>
      </div>
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-top:12px;">
        <label style="font-size:.78rem;color:var(--muted);display:flex;align-items:center;gap:6px;cursor:pointer;">
          <input type="checkbox" id="llm-wol-enabled" />
          Enable Wake-on-LAN fallback if Local GPU is asleep (MAC <code id="llm-wol-mac" style="color:var(--accent);">not configured</code>)
        </label>
        <div style="display:flex;gap:8px;align-items:center;">
          <span id="llm-save-msg" style="font-size:.76rem;color:var(--muted);"></span>
          <button onclick="saveLLMRouting()" id="llm-save-btn" style="border-color:var(--accent);color:var(--accent);font-weight:600;">Save Routing</button>
        </div>
      </div>
    </div>
    <div class="card">
      <div class="panel-hdr">
        <h2>Custom Import (Full Topic / Contact / Folder / Sender)</h2>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <select id="custom-src" onchange="updateCustomPlaceholder()" style="background:#0d1117;color:var(--text);border:1px solid var(--border);border-radius:7px;padding:7px 10px;font-size:.82rem;">
          <option value="whatsapp">💬 WhatsApp (full chat by name)</option>
          <option value="telegram">✈️ Telegram DM (full chat by name / @user)</option>
          <option value="drive">📁 Google Drive (full folder by name)</option>
          <option value="gmail">📧 Gmail (all emails by sender)</option>
        </select>
        <input id="custom-query" type="text" placeholder="Contact or group name (e.g. Mario, Family)..." style="flex:1;min-width:220px;background:#0d1117;color:var(--text);border:1px solid var(--border);border-radius:7px;padding:7px 10px;font-size:.82rem;" onkeydown="if(event.key==='Enter')triggerCustomImport()" />
        <button onclick="triggerCustomImport()" id="custom-btn">Run Custom Import</button>
        <button onclick="triggerCustomWeave()" id="custom-weave-btn" title="Re-weave all wiki notes for this contact/topic and link them in the graph">🕸️ Custom Weave</button>
      </div>
    </div>
    <div class="card">
      <div class="panel-hdr">
        <h2 id="batch-title">Next Batch Preflight &amp; Runner (0 tokens preview)</h2>
        <div class="actions" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
          <label for="batch-max" style="font-size:.76rem;color:var(--muted);">Max batches:</label>
          <select id="batch-max" style="background:#0d1117;color:var(--text);border:1px solid var(--border);border-radius:7px;padding:6px 8px;font-size:.8rem;">
            <option value="1">1</option>
            <option value="2" selected>2</option>
            <option value="3">3</option>
            <option value="5">5</option>
            <option value="8">8 (cloud 50% cap)</option>
            <option value="20">20 (local GPU)</option>
            <option value="50">50 (local GPU)</option>
            <option value="100">100 (local GPU)</option>
          </select>
          <button onclick="loadPreflight(false)">Refresh Preflight</button>
          <button onclick="triggerWeaveGraph()" id="weave-btn">🕸️ Weave Graph</button>
          <button onclick="triggerBatch()" id="batch-btn-inner">Run Batch Import</button>
        </div>
      </div>
      <div id="preflight-view" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:10px;margin-bottom:12px;">
        <div style="color:var(--muted);font-size:.82rem;">Loading preflight preview...</div>
      </div>
      <details style="margin-bottom:10px;">
        <summary style="cursor:pointer;font-size:.75rem;color:var(--muted);">Raw Preflight JSON</summary>
        <pre id="preflight-pre" style="max-height:260px;margin-top:6px;">(not loaded)</pre>
      </details>
      <div style="font-size:.75rem;color:var(--muted);margin-bottom:4px;font-weight:600;text-transform:uppercase;letter-spacing:.04em;">Live Import Output</div>
      <pre id="batch-pre" style="max-height:340px;">No manual batch triggered in this session yet.</pre>
    </div>
  </section>

  <!-- TAB 6: AUTHENTICATION & SERVICE HEALTH -->
  <section id="pane-auth" class="tab-pane">
    <div class="card">
      <div class="panel-hdr">
        <div>
          <h2>🔐 Authentication &amp; Service Health</h2>
          <div id="auth-overall-sub" style="font-size:.78rem;color:var(--muted);margin-top:2px;">Live token &amp; credential checks (no secrets are ever displayed).</div>
        </div>
        <div class="actions" style="display:flex;gap:8px;align-items:center;">
          <span id="auth-overall-badge" class="badge"><span class="dot off"></span>Checking…</span>
          <button onclick="loadAuthHealth(true)" id="auth-refresh-btn">🔄 Re-check Now</button>
        </div>
      </div>
      <div id="auth-cards" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(270px,1fr));gap:10px;margin-top:8px;">
        <div style="color:var(--muted);font-size:.82rem;">Running live authentication checks…</div>
      </div>
    </div>
  </section>
</div>

<script>
function badge(label, state, logSvc) {
  const cls = state === true ? 'ok' : (state === false ? 'miss' : 'off');
  if (logSvc) {
    const active = window._ledLogSvc === logSvc ? ' open' : '';
    return `<span class="badge clickable${active}" title="Click to view ${label} logs" onclick="toggleLedLog('${logSvc}', '${label}')"><span class="dot ${cls}"></span>${label}</span>`;
  }
  return `<span class="badge"><span class="dot ${cls}"></span>${label}</span>`;
}

function switchTab(name) {
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  document.querySelectorAll('.tab-pane').forEach(p => p.classList.toggle('active', p.id === `pane-${name}`));
  localStorage.setItem('paperstreet_active_tab', name);
  if (name === 'browser') {
    const iframe = document.getElementById('brave-iframe');
    if ((!iframe.src || iframe.src === 'about:blank') && window._braveHttpUrl) {
      iframe.src = window._braveHttpUrl;
    }
    refreshBraveState();
  }
  if (name === 'batch') {
    loadPreflight(false);
    loadLLMRouting();
  }
  if (name === 'kb') {
    loadKB(false);
  }
  if (name === 'auth') {
    loadAuthHealth(false);
  }
}

async function loadLLMRouting() {
  try {
    const r = await fetch('/api/llm-routing');
    const d = await r.json();
    const cfg = d.config || {};
    window._llmRoutingCfg = cfg;
    const st = d.local_llm || {};
    const am = document.getElementById('llm-agents-mode');
    const bm = document.getElementById('llm-backfill-mode');
    const lm = document.getElementById('llm-local-model');
    const sm = document.getElementById('llm-suspend-min');
    const wol = document.getElementById('llm-wol-enabled');
    const macEl = document.getElementById('llm-wol-mac');
    if (am) am.value = cfg.agents_mode || 'cloud';
    if (bm) bm.value = cfg.backfill_mode || 'auto';
    if (lm) lm.value = cfg.local_model || 'inkling-2-mini-gsq-rco-iq3_s';
    if (sm) sm.value = String(cfg.auto_suspend_minutes ?? 25);
    if (wol) wol.checked = cfg.wol_enabled !== false;
    if (macEl) macEl.textContent = cfg.llm_server_mac || 'not configured';
    const badge = document.getElementById('local-llm-status-badge');
    if (badge) {
      if (st.online) {
        const m = (st.models || [])[0] || 'ready';
        badge.innerHTML = `<span class="dot ok"></span>ONLINE · ${m}`;
      } else {
        badge.innerHTML = `<span class="dot off"></span>SLEEP / OFFLINE`;
      }
    }
  } catch (e) {}
}

async function saveLLMRouting() {
  const msg = document.getElementById('llm-save-msg');
  const btn = document.getElementById('llm-save-btn');
  if (btn) btn.disabled = true;
  if (msg) msg.textContent = 'Saving…';
  try {
    const payload = {
      agents_mode: document.getElementById('llm-agents-mode')?.value || 'cloud',
      backfill_mode: document.getElementById('llm-backfill-mode')?.value || 'auto',
      local_model: document.getElementById('llm-local-model')?.value || 'inkling-2-mini-gsq-rco-iq3_s',
      auto_suspend_minutes: parseInt(document.getElementById('llm-suspend-min')?.value || '25', 10),
      wol_enabled: !!document.getElementById('llm-wol-enabled')?.checked,
    };
    const r = await fetch('/api/llm-routing', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (d.ok) {
      if (msg) msg.textContent = 'Saved ✓';
      setTimeout(() => { if (msg) msg.textContent = ''; }, 2500);
      loadLLMRouting();
    } else if (msg) {
      msg.textContent = 'Error: ' + (d.error || 'save failed');
    }
  } catch (e) {
    if (msg) msg.textContent = 'Network error';
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function wakeLocalLlmNow() {
  const btn = document.getElementById('local-llm-wake-btn');
  const badge = document.getElementById('local-llm-status-badge');
  if (btn) { btn.disabled = true; btn.textContent = 'Sending WoL…'; }
  if (badge) badge.innerHTML = `<span class="dot warn"></span>Waking…`;
  try {
    await fetch('/api/local-llm-wake', { method: 'POST' });
    setTimeout(() => { loadLLMRouting(); }, 5000);
  } catch (e) {}
  finally {
    if (btn) { btn.disabled = false; btn.textContent = '⚡ Wake GPU (WoL)'; }
  }
}

async function loadAuthHealth(force = false) {
  const btn = document.getElementById('auth-refresh-btn');
  if (btn && force) { btn.disabled = true; btn.textContent = 'Checking…'; }
  try {
    const r = await fetch(force ? '/api/auth-health?refresh=1' : '/api/auth-health');
    const d = await r.json();
    const overall = d.overall || 'off';
    const dotCol = overall === 'ok' ? '#22c55e' : (overall === 'warn' ? '#f59e0b' : '#ef4444');
    const tabDot = document.getElementById('tab-auth-dot');
    if (tabDot) tabDot.style.background = dotCol;
    const ob = document.getElementById('auth-overall-badge');
    if (ob) {
      const c = d.counts || {};
      const cls = overall === 'ok' ? 'ok' : (overall === 'warn' ? 'warn' : 'miss');
      ob.innerHTML = `<span class="dot ${cls}"></span>${c.ok || 0} OK · ${c.warn || 0} Warn · ${c.error || 0} Error`;
    }
    const sub = document.getElementById('auth-overall-sub');
    if (sub) sub.textContent = `Last checked: ${d.checked_at || '-'} · Live token & credential probes (secrets are never displayed).`;
    const box = document.getElementById('auth-cards');
    if (box) {
      box.innerHTML = (d.items || []).map(it => {
        const s = it.status || 'off';
        const border = s === 'ok' ? '#14532d' : (s === 'warn' ? '#78350f' : (s === 'error' ? '#7f1d1d' : 'var(--border)'));
        const badgeCls = s === 'ok' ? 'ok' : (s === 'warn' ? 'warn' : (s === 'error' ? 'miss' : 'off'));
        const label = s.toUpperCase();
        const fixHtml = it.fix ? `<div style="margin-top:6px;font-size:.73rem;color:#fcd34d;">💡 ${escHtml(it.fix)}</div>` : '';
        return `<div style="background:#0f172a;border:1px solid ${border};border-radius:10px;padding:12px;">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:4px;">
            <b style="font-size:.88rem;">${escHtml(it.name)}</b>
            <span class="badge" style="font-size:.68rem;padding:2px 7px;"><span class="dot ${badgeCls}"></span>${label}</span>
          </div>
          <div style="font-size:.72rem;color:var(--muted);margin-bottom:6px;">${escHtml(it.scope || '')}</div>
          <div style="font-size:.8rem;color:var(--text);">${escHtml(it.summary || '')}</div>
          <div style="font-size:.72rem;color:var(--muted);margin-top:3px;">${escHtml(it.detail || '')}</div>
          ${fixHtml}
        </div>`;
      }).join('');
    }
  } catch (e) {
    const box = document.getElementById('auth-cards');
    if (box) box.innerHTML = `<div style="color:#f87171;font-size:.82rem;">Failed to load auth health: ${escHtml(e.message)}</div>`;
  } finally {
    if (btn && force) { btn.disabled = false; btn.textContent = '🔄 Re-check Now'; }
  }
}

async function loadStatus() {
  const r = await fetch('/api/status');
  const d = await r.json();
  document.getElementById('ts').textContent = `Updated: ${d.timestamp} (${d.timezone})`;

  const a = d.auth;
  document.getElementById('service-badges').innerHTML =
    '<span class="group-label">Services</span>' + [
      badge('Antigravity CLI', a.antigravity_cli, 'agy-cli'),
      badge('Telegram Bridge', a.telegram_bridge, 'telegram-bridge'),
      badge('Telegram User', a.telegram_user, 'telegram-user-bridge'),
      badge('WhatsApp Bridge', a.whatsapp_ro, 'whatsapp-bridge'),
      badge('Cron', true, 'cron'),
      badge(`Watcher (24h: ${d.watcher.triggers_24h})`, d.watcher.alive ? true : 'off', 'event-watcher'),
      badge('SIP Voice', a.sip_voice),
      badge('Local GPU LLM', a.local_llm),
      badge('CUPS Printer', a.cups_printer),
    ].join('');
  document.getElementById('mcp-badges').innerHTML =
    '<span class="group-label">MCPs</span>' + [
      badge('Google Workspace', a.google_workspace),
      badge('WhatsApp R/O', a.whatsapp_ro),
      badge('Telegram User R/O', a.telegram_user),
      badge('Brave DevTools', a.brave_mcp ? true : 'off'),
      badge('Home Assistant', a.home_assistant),
      badge('Web Search (SearXNG)', a.searxng),
      badge('IBKR MCP', a.ibkr_mcp),
    ].join('');
  if (window._ledLogSvc) refreshLedLog();

  if (a.brave_mcp) {
    if (window.location.protocol === 'https:' && window.location.hostname.startsWith('dash.')) {
      window._braveHttpUrl = `https://brave.${window.location.hostname.slice(5)}/`;
    } else {
      window._braveHttpUrl = `http://${window.location.hostname}:${d.brave_http_port}/`;
    }
    document.getElementById('brave-link').href = window._braveHttpUrl;
    document.getElementById('tab-browser-btn').style.display = 'inline-block';
    refreshBraveState();
    if (localStorage.getItem('paperstreet_active_tab') === 'browser') {
      const iframe = document.getElementById('brave-iframe');
      if (!iframe.src || iframe.src === 'about:blank') iframe.src = window._braveHttpUrl;
    }
  }

  // Real 5-Hour & Weekly Token Quota (agy usage)
  const tk = d.tokens || {};
  const fam = tk[tk.active_family || 'gemini'] || {};
  const fhUsed = fam.five_hour_used ?? 0;
  const fhRem = fam.five_hour_remaining ?? 0;
  const wkUsed = fam.weekly_used ?? 0;
  const wkRem = fam.weekly_remaining ?? 0;
  const fmtReset = (iso) => {
    if (!iso || iso.startsWith('1970')) return '';
    try { return ' • resets ' + new Date(iso).toLocaleString([], {month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit'}); }
    catch { return ''; }
  };
  const quotaColor = (rem, warnAt, critAt) => rem <= critAt ? '#ef4444' : (rem <= warnAt ? '#f59e0b' : '#22c55e');
  const tkPctEl = document.getElementById('tk-pct');
  tkPctEl.textContent = tk.ok ? `${fhRem}% remaining (5h)` : 'Unavailable';
  tkPctEl.style.color = tk.ok ? quotaColor(fhRem, 50, 20) : 'var(--muted)';
  document.getElementById('tk-sub').textContent = `5h remaining: ${fhRem}% (${fhUsed}% used)${fmtReset(fam.five_hour_reset)}`;
  const bar5 = document.getElementById('tk-bar-5h');
  bar5.style.width = `${fhRem}%`;
  bar5.style.background = quotaColor(fhRem, 50, 20);

  document.getElementById('tk-wk-sub').textContent = `Weekly remaining: ${wkRem}% (${wkUsed}% used)${fmtReset(fam.weekly_reset)}`;
  const barW = document.getElementById('tk-bar-wk');
  barW.style.width = `${wkRem}%`;
  barW.style.background = quotaColor(wkRem, 40, 15);

  const cl = tk.claude_gpt || {};
  const clNote = (cl.weekly_remaining !== null && cl.weekly_remaining !== undefined)
    ? ` | Claude/GPT: 5h ${cl.five_hour_remaining}% rem / wk ${cl.weekly_remaining}% rem` : '';
  const bfMode = (window._llmRoutingCfg || {}).backfill_mode || 'cloud';
  const localNote = bfMode === 'local'
    ? '🟢 Local (GPU · no cloud quota) | '
    : (bfMode === 'auto' ? '🔄 Auto (Local → Cloud) | ' : '');
  document.getElementById('tk-meta').textContent = `${localNote}${bfMode === 'local' ? '☁️ Cloud' : (tk.can_run_backfill ? '🟢 Backfill ON' : '⏸️ Backfill PAUSED')}: ${tk.reason || ''}${clNote}`;

  // Gmail (realistic timeline progress: current slice -> 2015-01)
  const gmPct = d.gmail.backfill_pct ?? 0;
  document.getElementById('gm-compiled').textContent = `${d.gmail.compiled} compiled (${gmPct}%)`;
  document.getElementById('gm-sub').textContent = `Slice: ${d.gmail.backfill_slice} → ${d.gmail.backfill_target || '2015-01'} (${d.gmail.months_done || 0}/${d.gmail.months_total || 0} mo)`;
  document.getElementById('gm-bar').style.width = `${gmPct}%`;
  document.getElementById('gm-meta').textContent = `Remaining: ${d.gmail.months_left ?? '?'} months • Noise: ${d.gmail.ignored} • Sync: ${d.gmail.incremental_after}`;

  // Drive
  const drPct = d.drive.total ? Math.round((d.drive.compiled / d.drive.total) * 100) : 0;
  document.getElementById('dr-compiled').textContent = `${d.drive.compiled} / ${d.drive.total}`;
  document.getElementById('dr-sub').textContent = `${drPct}% distilled`;
  document.getElementById('dr-bar').style.width = `${drPct}%`;
  document.getElementById('dr-meta').textContent = `Pending files: ${d.drive.pending}`;

  // WhatsApp
  const waTot = d.whatsapp.compiled + d.whatsapp.pending;
  const waPct = waTot ? Math.round((d.whatsapp.compiled / waTot) * 100) : 0;
  document.getElementById('wa-compiled').textContent = `${d.whatsapp.compiled} / ${waTot} chats`;
  document.getElementById('wa-sub').textContent = `SQLite R/O: ${d.whatsapp.db_chats} chats • ${d.whatsapp.db_messages} msgs`;
  document.getElementById('wa-bar').style.width = `${waPct}%`;
  document.getElementById('wa-meta').textContent = `Pending: ${d.whatsapp.pending} • Ignored: ${d.whatsapp.ignored}`;

  // Telegram DMs
  const tg = d.telegram || {};
  const tgCompiled = tg.compiled || 0;
  const tgPending = tg.pending || 0;
  const tgTot = tgCompiled + tgPending;
  const tgPct = tgTot ? Math.round((tgCompiled / tgTot) * 100) : 0;
  const tgCompEl = document.getElementById('tg-compiled');
  if (tgCompEl) {
    tgCompEl.textContent = `${tgCompiled} / ${tgTot} DMs`;
    document.getElementById('tg-sub').textContent = `SQLite R/O: ${tg.db_chats || 0} DMs • ${tg.db_messages || 0} msgs`;
    document.getElementById('tg-bar').style.width = `${tgPct}%`;
    document.getElementById('tg-meta').textContent = `Pending: ${tgPending} • Ignored: ${tg.ignored || 0}`;
  }

  // Knowledge Graph card
  const gr = d.graph || {};
  const grTot = gr.total_sources || 0;
  const grWov = gr.consolidated_sources || 0;
  const grPct = grTot ? Math.round((grWov / grTot) * 100) : 0;
  document.getElementById('gr-woven').textContent = `${grWov} / ${grTot} woven`;
  document.getElementById('gr-sub').textContent = `Entities: ${gr.entities || 0} • Concepts: ${gr.concepts || 0} • Syntheses: ${gr.syntheses || 0}`;
  document.getElementById('gr-bar').style.width = `${grPct}%`;
  document.getElementById('gr-meta').textContent = `Pending: ${gr.pending_sources || 0} • Orphans: ${gr.orphan_sources || 0} • Links: ${gr.total_links || 0} • RAG: ${gr.rag_ready ? 'ready' : 'pending'}`;

  // Batch Job Status
  const bj = d.batch_job || {};
  const bBtn = document.getElementById('batch-btn-inner');
  const cBtn = document.getElementById('custom-btn');
  const wBtn = document.getElementById('weave-btn');
  const bPre = document.getElementById('batch-pre');
  const batchMarkerCount = ((bj.output || '').match(/━━━ (?:Batch|Graph Weave) #/g) || []).length;
  if (bj.running) {
    bBtn.disabled = true;
    bBtn.textContent = 'Batch Running...';
    if (cBtn) { cBtn.disabled = true; cBtn.textContent = 'Running...'; }
    if (wBtn) { wBtn.disabled = true; wBtn.textContent = 'Weaving...'; }
    document.getElementById('batch-title').textContent = `Import Job Running (started ${bj.started_at})`;
    bPre.textContent = bj.output || 'Running...';
    bPre.scrollTop = bPre.scrollHeight;
    if (window._lastBatchMarkerCount !== batchMarkerCount) {
      window._lastBatchMarkerCount = batchMarkerCount;
      loadPreflight(false);
    }
    window._wasBatchRunning = true;
    if (!window._batchFastPoll) {
      window._batchFastPoll = setInterval(loadStatus, 3000);
    }
  } else {
    if (window._batchFastPoll) {
      clearInterval(window._batchFastPoll);
      window._batchFastPoll = null;
    }
    bBtn.disabled = false;
    bBtn.textContent = 'Run Batch Import';
    if (cBtn) { cBtn.disabled = false; cBtn.textContent = 'Run Custom Import'; }
    const cwBtn = document.getElementById('custom-weave-btn');
    if (cwBtn) { cwBtn.disabled = false; cwBtn.textContent = '🕸️ Custom Weave'; }
    if (wBtn) { wBtn.disabled = false; wBtn.textContent = '🕸️ Weave Graph'; }
    if (bj.finished_at) {
      document.getElementById('batch-title').textContent = `Next Batch Preflight & Runner — Last exit ${bj.exit_code} (${bj.finished_at})`;
      bPre.textContent = bj.output || '';
    }
    if (window._wasBatchRunning) {
      window._wasBatchRunning = false;
      loadPreflight(false);
    }
  }

  window._lastUrgentMd = d.urgent_md || '';
  renderUrgentCard();
  if (window._activeLog) {
    loadServiceLog(window._activeLog);
  } else {
    document.getElementById('log-pre').textContent = d.recent_log || 'No log entries yet.';
  }
}

async function toggleLedLog(svc, label) {
  const pop = document.getElementById('led-log-popup');
  if (window._ledLogSvc === svc && pop.classList.contains('open')) {
    closeLedLog();
    return;
  }
  window._ledLogSvc = svc;
  document.getElementById('led-log-title').textContent = `Logs — ${label} (${svc})`;
  pop.classList.add('open');
  document.getElementById('led-log-pre').textContent = 'Loading...';
  await refreshLedLog();
}

async function refreshLedLog() {
  if (!window._ledLogSvc) return;
  const r = await fetch(`/api/logs?service=${encodeURIComponent(window._ledLogSvc)}`);
  const d = await r.json();
  document.getElementById('led-log-pre').textContent = d.content || '(no logs yet)';
}

function closeLedLog() {
  window._ledLogSvc = null;
  document.getElementById('led-log-popup').classList.remove('open');
  document.querySelectorAll('.badge.clickable.open').forEach(b => b.classList.remove('open'));
}

async function selectLog(svc) {
  window._activeLog = svc;
  localStorage.setItem('paperstreet_active_log', svc);
  document.getElementById('log-title').textContent = `Logs: ${svc}`;
  await loadServiceLog(svc);
}

async function loadServiceLog(svc) {
  const r = await fetch(`/api/logs?service=${encodeURIComponent(svc)}`);
  const d = await r.json();
  document.getElementById('log-pre').textContent = d.content || '(empty)';
}

function escHtml(s) {
  return String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function renderPreflightCards(d) {
  const box = document.getElementById('preflight-view');
  if (!box) return;
  const gm = d.gmail || {};
  const gmBatch = (gm.next_batch || []);
  const dr = d.drive || {};
  const drFiles = (dr.next_batch || []);
  const wa = d.whatsapp || {};
  const waChats = (wa.next_backfill_chats || []);
  const waRequeued = (wa.requeued_expanded_chats || []);
  const tg = d.telegram || {};
  const tgChats = (tg.next_backfill_chats || []);
  const tgRequeued = (tg.requeued_expanded_chats || []);

  const cardStyle = 'background:#0d1117;border:1px solid var(--border);border-radius:8px;padding:10px 12px;font-size:.8rem;';
  const hdrStyle = 'font-weight:700;margin-bottom:6px;display:flex;justify-content:space-between;align-items:center;';
  const muted = 'color:var(--muted);font-size:.75rem;';
  const ulStyle = 'margin:6px 0 0 16px;padding:0;line-height:1.45;';

  const gmList = gmBatch.length
    ? `<ul style="${ulStyle}">${gmBatch.map(t => {
        const sender = (t.from || '').split('<')[0].trim().replace(/"/g, '') || t.from || '';
        return `<li><b>${escHtml(t.subject || t.thread_id)}</b> <span style="${muted}">— ${escHtml(sender)} (${escHtml(t.date || '')})</span></li>`;
      }).join('')}</ul>`
    : `<div style="${muted};margin-top:6px;">${gm.error ? `Error: ${escHtml(gm.error)}` : 'No unclassified emails in current slice.'}</div>`;

  const drList = drFiles.length
    ? `<ul style="${ulStyle}">${drFiles.slice(0, 8).map(f => `<li>${escHtml(f.name || f.id)}</li>`).join('')}${drFiles.length > 8 ? `<li style="${muted}">+${drFiles.length - 8} more in folder</li>` : ''}</ul>`
    : `<div style="${muted};margin-top:6px;">No pending Drive folders.</div>`;

  const waList = waChats.length
    ? `<ul style="${ulStyle}">${waChats.map(c => `<li><b>${escHtml(c.name || c.jid)}</b> <span style="${muted}">(${c.msg_count || 0} msgs, win ${c.window_limit || 400})</span></li>`).join('')}</ul>`
    : `<div style="${muted};margin-top:6px;">No pending WhatsApp chats.</div>`;

  const tgList = tgChats.length
    ? `<ul style="${ulStyle}">${tgChats.map(c => `<li><b>${escHtml(c.name || c.chat_id)}</b>${c.username ? ` <span style="${muted}">@${escHtml(c.username)}</span>` : ''} <span style="${muted}">(${c.msg_count || 0} msgs, win ${c.window_limit || 400})</span></li>`).join('')}</ul>`
    : `<div style="${muted};margin-top:6px;">No pending Telegram DMs.</div>`;

  box.innerHTML = `
    <div style="${cardStyle}">
      <div style="${hdrStyle}"><span>📧 Gmail (${gmBatch.length} next)</span><span style="${muted}">slice ${escHtml(gm.current_slice || '-')} → ${escHtml(gm.next_slice_when_done || '-')}</span></div>
      <div style="${muted}">Known in manifest: ${gm.total_known_threads || 0} • Zero duplicates</div>
      ${gmList}
    </div>
    <div style="${cardStyle}">
      <div style="${hdrStyle}"><span>📁 Drive Folder</span><span style="${muted}">${dr.pending_folders_count || 0} folders left</span></div>
      <div style="${muted}"><b>${escHtml(dr.next_folder || '(none)')}</b> (${drFiles.length}/${dr.folder_total_pending || 0} files)</div>
      ${drList}
    </div>
    <div style="${cardStyle}">
      <div style="${hdrStyle}"><span>💬 WhatsApp</span><span style="${muted}">${wa.total_pending_chats || 0} chats left</span></div>
      <div style="${muted}">New msgs: ${wa.new_messages_count || 0}${waRequeued.length ? ` • Re-queued: ${waRequeued.length}` : ''}</div>
      ${waList}
    </div>
    <div style="${cardStyle}">
      <div style="${hdrStyle}"><span>✈️ Telegram DMs</span><span style="${muted}">${tg.total_pending_chats || 0} DMs left</span></div>
      <div style="${muted}">New msgs: ${tg.new_messages_count || 0}${tgRequeued.length ? ` • Re-queued: ${tgRequeued.length}` : ''}</div>
      ${tgList}
    </div>`;
}

async function loadPreflight(openTab = true) {
  if (openTab) switchTab('batch');
  const pre = document.getElementById('preflight-pre');
  const view = document.getElementById('preflight-view');
  if (view && !view.dataset.loaded) {
    view.innerHTML = '<div style="color:var(--muted);font-size:.82rem;">Running zero-token preflight...</div>';
  }
  const r = await fetch('/api/preflight');
  const d = await r.json();
  if (view) view.dataset.loaded = '1';
  renderPreflightCards(d);
  if (pre) pre.textContent = JSON.stringify(d, null, 2);
}

function updateCustomPlaceholder() {
  const src = document.getElementById('custom-src').value;
  const inp = document.getElementById('custom-query');
  if (src === 'whatsapp') inp.placeholder = 'Contact or group name (e.g. Mario, Family)...';
  else if (src === 'telegram') inp.placeholder = 'Telegram contact name, @username or phone...';
  else if (src === 'drive') inp.placeholder = 'Drive folder name or path (e.g. Taxes, House)...';
  else inp.placeholder = 'Gmail sender name, email or domain (e.g. bank.com)...';
}

async function triggerCustomImport() {
  const src = document.getElementById('custom-src').value;
  const query = document.getElementById('custom-query').value.trim();
  if (!query) {
    document.getElementById('custom-query').focus();
    return;
  }
  switchTab('batch');
  const cBtn = document.getElementById('custom-btn');
  const bBtn = document.getElementById('batch-btn-inner');
  cBtn.disabled = true;
  bBtn.disabled = true;
  cBtn.textContent = 'Starting...';
  document.getElementById('batch-pre').textContent = `Starting custom import (${src}: ${query})...`;
  try {
    const r = await fetch('/api/custom-import', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source: src, query }),
    });
    const d = await r.json();
    document.getElementById('batch-pre').textContent = d.message || JSON.stringify(d);
    setTimeout(loadStatus, 1000);
  } catch (e) {
    document.getElementById('batch-pre').textContent = 'Error: ' + e;
    cBtn.disabled = false;
    bBtn.disabled = false;
    cBtn.textContent = 'Run Custom Import';
  }
}

async function triggerCustomWeave() {
  const query = document.getElementById('custom-query').value.trim();
  if (!query) {
    document.getElementById('custom-query').focus();
    return;
  }
  switchTab('batch');
  const cwBtn = document.getElementById('custom-weave-btn');
  const cBtn = document.getElementById('custom-btn');
  const bBtn = document.getElementById('batch-btn-inner');
  if (cwBtn) { cwBtn.disabled = true; cwBtn.textContent = 'Weaving...'; }
  if (cBtn) cBtn.disabled = true;
  if (bBtn) bBtn.disabled = true;
  document.getElementById('batch-pre').textContent = `Starting Custom Weave for "${query}"...`;
  try {
    const r = await fetch('/api/custom-weave', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ query }),
    });
    const d = await r.json();
    document.getElementById('batch-pre').textContent = d.message || JSON.stringify(d);
    setTimeout(loadStatus, 1000);
  } catch (e) {
    document.getElementById('batch-pre').textContent = 'Error: ' + e;
    if (cwBtn) { cwBtn.disabled = false; cwBtn.textContent = '🕸️ Custom Weave'; }
    if (cBtn) cBtn.disabled = false;
    if (bBtn) bBtn.disabled = false;
  }
}

async function triggerWeaveGraph() {
  switchTab('batch');
  const wBtn = document.getElementById('weave-btn');
  const maxB = parseInt(document.getElementById('batch-max')?.value || '3', 10);
  if (wBtn) { wBtn.disabled = true; wBtn.textContent = 'Weaving...'; }
  document.getElementById('batch-pre').textContent = `Starting Knowledge Graph Weaver (max ${maxB} batches)...`;
  try {
    const r = await fetch('/api/weave-graph', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ max_batches: maxB, skip_quota: false }),
    });
    const d = await r.json();
    document.getElementById('batch-pre').textContent = d.message || JSON.stringify(d);
    setTimeout(loadStatus, 1000);
  } catch (e) {
    document.getElementById('batch-pre').textContent = 'Error: ' + e;
    if (wBtn) { wBtn.disabled = false; wBtn.textContent = '🕸️ Weave Graph'; }
  }
}

async function triggerBatch() {
  switchTab('batch');
  const bBtn = document.getElementById('batch-btn-inner');
  const maxB = parseInt(document.getElementById('batch-max')?.value || '2', 10);
  bBtn.disabled = true;
  bBtn.textContent = 'Starting...';
  document.getElementById('batch-pre').textContent = `Triggering batch import (max ${maxB} batch)...`;
  try {
    const r = await fetch('/api/trigger-batch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ max_batches: maxB }),
    });
    const d = await r.json();
    document.getElementById('batch-pre').textContent = d.message || JSON.stringify(d);
    setTimeout(loadStatus, 1000);
  } catch (e) {
    document.getElementById('batch-pre').textContent = 'Error: ' + e;
    bBtn.disabled = false;
    bBtn.textContent = 'Run Batch Import';
  }
}

function toggleBraveSize() {
  const wrap = document.getElementById('brave-frame-wrap');
  const btn = document.getElementById('brave-size-btn');
  const isTall = wrap.classList.toggle('tall');
  btn.textContent = isTall ? 'Normal Height' : 'Expand Tall';
}

window._braveRunning = false;
async function refreshBraveState() {
  const pill = document.getElementById('brave-state-pill');
  const btn = document.getElementById('brave-power-btn');
  if (!pill || !btn) return;
  try {
    const r = await fetch('/api/brave/status', { cache: 'no-store' });
    const d = await r.json();
    if (!d.ok) {
      pill.innerHTML = '<span class="dot off"></span>Offline';
      btn.textContent = 'Start Brave';
      window._braveRunning = false;
      return;
    }
    window._braveRunning = !!d.running;
    if (d.running) {
      const idleMin = Math.floor((d.idle_seconds || 0) / 60);
      const label = d.ready
        ? `Running (${d.active_clients || 0} client • idle ${idleMin}/${d.auto_stop_minutes}m)`
        : 'Starting…';
      pill.innerHTML = `<span class="dot ${d.ready ? 'ok' : 'wait'}"></span>${label}`;
      btn.textContent = 'Stop Brave';
    } else {
      pill.innerHTML = '<span class="dot off"></span>Stopped (0% CPU)';
      btn.textContent = 'Start Brave';
    }
  } catch (e) {}
}

async function toggleBravePower() {
  const btn = document.getElementById('brave-power-btn');
  const iframe = document.getElementById('brave-iframe');
  btn.disabled = true;
  try {
    if (window._braveRunning) {
      btn.textContent = 'Stopping…';
      if (iframe) iframe.src = 'about:blank';
      await fetch('/api/brave/stop', { method: 'POST' });
    } else {
      btn.textContent = 'Starting…';
      await fetch('/api/brave/start', { method: 'POST' });
      if (iframe && window._braveHttpUrl) iframe.src = window._braveHttpUrl;
    }
    await refreshBraveState();
  } finally {
    btn.disabled = false;
  }
}

/* ===== OBSIDIAN-STYLE KNOWLEDGE BASE + RAG SEARCH + GRAPH VIEW ===== */
const KB = {
  loaded: false,
  scope: 'core',
  totalNotes: 0,
  notes: [],
  edges: [],
  slugMap: {},
  cat: 'all',
  mode: 'note',
  currentPath: null,
  history: [],
  ragResults: null,
  ragMode: '',
  graph: null,
};

const KB_CAT_COLORS = {
  entities: '#a78bfa',
  concepts: '#38bdf8',
  syntheses: '#f59e0b',
  sources: '#64748b',
  root: '#22c55e',
};

async function loadKB(force = false, scope = null) {
  const targetScope = scope || KB.scope || 'core';
  if (KB.loaded && !force && targetScope === KB.scope) {
    if (KB.mode === 'graph') initKBGraph();
    return;
  }
  const qs = `scope=${encodeURIComponent(targetScope)}${force ? '&force=1' : ''}`;
  const r = await fetch(`/api/kb/index?${qs}`);
  const d = await r.json();
  KB.scope = d.scope || targetScope;
  KB.totalNotes = d.total_notes || (d.stats && d.stats.total_notes) || (d.notes || []).length;
  KB.notes = d.notes || [];
  KB.edges = d.edges || [];
  KB.slugMap = d.slug_map || {};
  KB.loaded = true;
  renderKBList();
  if (!KB.currentPath && KB.notes.length) {
    const pref = KB.notes.find(n => n.path === 'index.md') || KB.notes.find(n => n.category === 'syntheses') || KB.notes[0];
    if (pref) openKBNote(pref.path, false, false);
  }
  if (KB.mode === 'graph') initKBGraph();
  renderUrgentCard();
}

function setKBCategory(cat) {
  KB.cat = cat;
  document.querySelectorAll('#kb-filters .kb-pill').forEach(p => {
    p.classList.toggle('active', p.dataset.cat === cat);
  });
  if (KB.ragResults !== null) {
    runKBRagSearch();
  } else {
    renderKBList();
  }
  if (KB.mode === 'graph') initKBGraph();
}

function onKBFilterInput() {
  const q = (document.getElementById('kb-search')?.value || '').trim();
  if (KB.ragResults !== null) {
    KB.ragResults = null;
    KB.ragMode = '';
    const ban = document.getElementById('kb-search-banner');
    if (ban) ban.style.display = 'none';
  }
  renderKBList();
}

function clearKBRagSearch() {
  KB.ragResults = null;
  KB.ragMode = '';
  KB.searchHits = new Set();
  const inp = document.getElementById('kb-search');
  if (inp) inp.value = '';
  const ban = document.getElementById('kb-search-banner');
  if (ban) ban.style.display = 'none';
  renderKBList();
}

function syncKBGraphHighlights(hitPaths) {
  KB.searchHits = new Set(hitPaths || []);
  if (KB.mode !== 'graph') return;
  if (!KB.graph) { initKBGraph(); return; }
  // Rebuild graph if any search hit is missing from the current node subset (e.g. sources or >240 cap)
  const existingIds = new Set(KB.graph.nodes.map(n => n.id));
  let missing = false;
  for (const p of KB.searchHits) {
    if (!existingIds.has(p)) { missing = true; break; }
  }
  if (missing || (KB.searchHits.size === 0 && KB.graph.hasForcedHits)) {
    initKBGraph();
    return;
  }
  // Gently center view on highlighted nodes
  if (KB.searchHits.size > 0) {
    const matched = KB.graph.nodes.filter(n => KB.searchHits.has(n.id));
    if (matched.length > 0 && matched.length <= 40) {
      const mx = matched.reduce((s, n) => s + n.x, 0) / matched.length;
      const my = matched.reduce((s, n) => s + n.y, 0) / matched.length;
      KB.graph.tx = (KB.graph.W / 2 - mx) * KB.graph.scale;
      KB.graph.ty = (KB.graph.H / 2 - my) * KB.graph.scale;
    }
  }
}

async function runKBRagSearch() {
  const q = (document.getElementById('kb-search')?.value || '').trim();
  if (!q) { clearKBRagSearch(); return; }
  const list = document.getElementById('kb-list');
  list.innerHTML = '<div style="color:var(--muted);font-size:.8rem;padding:8px;">Searching RAG index...</div>';
  const catParam = KB.cat !== 'all' ? `&category=${encodeURIComponent(KB.cat)}` : '';
  const r = await fetch(`/api/kb/search?q=${encodeURIComponent(q)}${catParam}`);
  const d = await r.json();
  KB.ragResults = d.results || [];
  KB.ragMode = d.mode || 'rag';
  const ban = document.getElementById('kb-search-banner');
  const info = document.getElementById('kb-search-info');
  if (ban && info) {
    ban.style.display = 'flex';
    info.textContent = `${KB.ragMode === 'rag' ? 'RAG Hybrid' : 'Full-text'}: ${KB.ragResults.length} hits`;
  }
  renderKBList();
}

function renderKBList() {
  const list = document.getElementById('kb-list');
  if (!list) return;
  if (KB.ragResults !== null) {
    syncKBGraphHighlights(KB.ragResults.map(h => h.path));
    if (!KB.ragResults.length) {
      list.innerHTML = '<div style="color:var(--muted);font-size:.8rem;padding:8px;">No RAG matches found.</div>';
      return;
    }
    list.innerHTML = KB.ragResults.map(h => {
      const act = h.path === KB.currentPath ? ' active' : '';
      const head = h.heading && h.heading !== h.title ? ` › ${escHtml(h.heading)}` : '';
      return `<div class="kb-item${act}" style="flex-direction:column;align-items:stretch;" onclick="openKBNote(${JSON.stringify(h.path).replace(/"/g, '&quot;')})">
        <div style="display:flex;align-items:center;gap:6px;">
          <span class="kb-dot ${escHtml(h.category)}"></span>
          <span class="kb-item-title"><b>${escHtml(h.title)}</b>${head}</span>
          <span class="kb-cnt">${Number(h.score || 0).toFixed(1)}</span>
        </div>
        ${h.snippet ? `<div class="kb-snippet">${escHtml(h.snippet)}</div>` : ''}
      </div>`;
    }).join('');
    return;
  }

  const q = (document.getElementById('kb-search')?.value || '').trim().toLowerCase();
  const filtered = KB.notes.filter(n => {
    if (KB.cat !== 'all' && n.category !== KB.cat) return false;
    if (q && !n.title.toLowerCase().includes(q) && !n.slug.toLowerCase().includes(q)) return false;
    return true;
  });

  syncKBGraphHighlights(q ? filtered.map(n => n.path) : []);

  if (!filtered.length) {
    list.innerHTML = '<div style="color:var(--muted);font-size:.8rem;padding:8px;">No notes match filter. Press Enter for RAG search.</div>';
    return;
  }

  const order = { syntheses: 0, entities: 1, concepts: 2, root: 3, sources: 4 };
  filtered.sort((a, b) => (order[a.category] ?? 9) - (order[b.category] ?? 9) || a.title.localeCompare(b.title));

  list.innerHTML = filtered.slice(0, 250).map(n => {
    const act = n.path === KB.currentPath ? ' active' : '';
    const deg = (n.link_count || 0) + (n.backlink_count || 0);
    return `<div class="kb-item${act}" title="${escHtml(n.path)}" onclick="openKBNote(${JSON.stringify(n.path).replace(/"/g, '&quot;')})">
      <span class="kb-dot ${escHtml(n.category)}"></span>
      <span class="kb-item-title">${escHtml(n.title)}</span>
      <span class="kb-cnt">${deg ? deg + '↗' : ''}</span>
    </div>`;
  }).join('') + (
    KB.scope === 'core' && KB.totalNotes > KB.notes.length
      ? `<div style="padding:8px;margin-top:6px;border-top:1px solid var(--border);font-size:.72rem;color:var(--muted);text-align:center;">
          Showing core + top 250 sources (${KB.notes.length} / ${KB.totalNotes}) · Enter for full RAG
          <div style="margin-top:5px;"><button onclick="loadKB(false,'full')" style="padding:3px 9px;font-size:.72rem;">Load all ${KB.totalNotes}</button></div>
        </div>`
      : ''
  );
}

function renderUrgentCard() {
  const el = document.getElementById('urgent-md');
  if (!el) return;
  let md = String(window._lastUrgentMd || '').trim();
  // Strip YAML frontmatter and redundant top H1
  md = md.replace(/^---[\\s\\S]*?---\\s*/, '').replace(/^#\\s+Urgent Action Items\\s*\\n*/i, '').trim();
  if (!md) {
    el.innerHTML = '<div style="color:var(--muted);font-size:.85rem;">No urgent items recorded.</div>';
    return;
  }
  // Format task checkboxes nicely before markdown rendering
  md = md.replace(/^(\\s*[-*+]\\s+)\\[ \\]\\s+/gm, '$1⬜ ').replace(/^(\\s*[-*+]\\s+)\\[x\\]\\s+/gim, '$1✅ ');
  el.innerHTML = renderMarkdown(md);
}

function resolveWikilink(rawTarget) {
  const clean = rawTarget.split('|')[0].split('#')[0].trim().replace(/\\.md$/i, '');
  const slug = clean.split('/').pop().trim().toLowerCase();
  return KB.slugMap[slug] || null;
}

function formatInlineMd(s) {
  let out = escHtml(s);
  out = out.replace(/\\[\\[([^\\[\\]]+)\\]\\]/g, (_, inner) => {
    const parts = inner.split('|');
    const label = (parts[1] || parts[0]).trim();
    const targetPath = resolveWikilink(parts[0]);
    if (targetPath) {
      return `<a class="wikilink" href="#" onclick="openKBNote(${JSON.stringify(targetPath).replace(/"/g, '&quot;')});return false;">${label}</a>`;
    }
    if (KB.scope === 'core') {
      const slug = parts[0].split('|')[0].split('#')[0].trim().replace(/\\.md$/i, '').split('/').pop().trim().toLowerCase();
      return `<a class="wikilink" href="#" onclick="openKBSlug(${JSON.stringify(slug).replace(/"/g, '&quot;')});return false;">${label}</a>`;
    }
    return `<span class="wikilink missing" title="Note not yet created">${label}</span>`;
  });
  out = out.replace(/`([^`]+)`/g, '<code>$1</code>');
  out = out.replace(/\\*\\*([^*]+)\\*\\*/g, '<b>$1</b>');
  out = out.replace(/\\*([^*]+)\\*/g, '<i>$1</i>');
  out = out.replace(/\\[([^\\]]+)\\]\\((https?:\\/\\/[^)]+)\\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
  return out;
}

function renderMarkdown(md) {
  const lines = String(md || '').replace(/\\r\\n/g, '\\n').split('\\n');
  let html = '';
  let inCode = false, codeBuf = [];
  let inList = false, listTag = 'ul';
  let inTable = false, tableRows = [];

  const flushList = () => { if (inList) { html += `</${listTag}>`; inList = false; } };
  const flushTable = () => {
    if (!inTable) return;
    if (tableRows.length) {
      html += '<table><thead><tr>' + tableRows[0].map(c => `<th>${formatInlineMd(c)}</th>`).join('') + '</tr></thead><tbody>';
      for (let i = 1; i < tableRows.length; i++) {
        html += '<tr>' + tableRows[i].map(c => `<td>${formatInlineMd(c)}</td>`).join('') + '</tr>';
      }
      html += '</tbody></table>';
    }
    inTable = false; tableRows = [];
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (line.trim().startsWith('```')) {
      flushList(); flushTable();
      if (!inCode) { inCode = true; codeBuf = []; }
      else { html += `<pre>${escHtml(codeBuf.join('\\n'))}</pre>`; inCode = false; }
      continue;
    }
    if (inCode) { codeBuf.push(line); continue; }

    if (/^\\|.*\\|$/.test(line.trim())) {
      flushList();
      // Split table cells on '|' ONLY outside [[wikilinks]] and handle escaped \|
      const rawRow = line.trim().slice(1, -1).replace(/\\[\\[([^\\[\\]]+)\\]\\]/g, m => m.replace(/\\|/g, '\\x00'));
      const cells = rawRow.split(/(?<!\\\\)\\|/).map(c => c.replace(/\\x00/g, '|').replace(/\\\\\\|/g, '|').trim());
      if (cells.every(c => /^:?-{2,}:?$/.test(c))) continue;
      inTable = true;
      tableRows.push(cells);
      continue;
    } else {
      flushTable();
    }

    const hMatch = line.match(/^(#{1,3})\\s+(.*)$/);
    if (hMatch) {
      flushList();
      const lvl = hMatch[1].length;
      html += `<h${lvl}>${formatInlineMd(hMatch[2])}</h${lvl}>`;
      continue;
    }
    if (/^\\s*[-*+]\\s+/.test(line)) {
      if (!inList || listTag !== 'ul') { flushList(); html += '<ul>'; inList = true; listTag = 'ul'; }
      html += `<li>${formatInlineMd(line.replace(/^\\s*[-*+]\\s+/, ''))}</li>`;
      continue;
    }
    if (/^\\s*\\d+\\.\\s+/.test(line)) {
      if (!inList || listTag !== 'ol') { flushList(); html += '<ol>'; inList = true; listTag = 'ol'; }
      html += `<li>${formatInlineMd(line.replace(/^\\s*\\d+\\.\\s+/, ''))}</li>`;
      continue;
    }
    flushList();
    if (line.trim().startsWith('>')) {
      html += `<blockquote>${formatInlineMd(line.replace(/^\\s*>\\s?/, ''))}</blockquote>`;
    } else if (/^---+$/.test(line.trim())) {
      html += '<hr style="border:0;border-top:1px solid var(--border);margin:12px 0;">';
    } else if (line.trim() === '') {
      html += '<div style="height:6px;"></div>';
    } else {
      html += `<p style="margin:4px 0;">${formatInlineMd(line)}</p>`;
    }
  }
  flushList(); flushTable();
  if (inCode) html += `<pre>${escHtml(codeBuf.join('\\n'))}</pre>`;
  return html;
}

async function openKBSlug(slug) {
  const r = await fetch(`/api/kb/note?slug=${encodeURIComponent(slug)}`);
  if (r.ok) {
    const d = await r.json();
    if (d && d.path) { openKBNote(d.path); return; }
  }
  const mdBox = document.getElementById('kb-md');
  if (mdBox) mdBox.innerHTML = `<div style="color:var(--err);padding:12px;">Note not found: ${escHtml(slug)}</div>`;
}

async function openKBNote(relPath, pushHistory = true, openTab = true) {
  if (openTab && !document.getElementById('pane-kb')?.classList.contains('active')) {
    switchTab('kb');
  }
  if (!KB.loaded) {
    await loadKB(false);
  }
  if (pushHistory && KB.currentPath && KB.currentPath !== relPath) {
    KB.history.push(KB.currentPath);
    if (KB.history.length > 40) KB.history.shift();
  }
  KB.currentPath = relPath;
  const backBtn = document.getElementById('kb-back-btn');
  if (backBtn) backBtn.disabled = KB.history.length === 0;
  setKBMode('note');
  renderKBList();

  const mdBox = document.getElementById('kb-md');
  mdBox.innerHTML = '<div style="color:var(--muted);padding:12px;">Loading note...</div>';
  const r = await fetch(`/api/kb/note?path=${encodeURIComponent(relPath)}`);
  if (!r.ok) {
    mdBox.innerHTML = '<div style="color:var(--err);padding:12px;">Note not found.</div>';
    return;
  }
  const n = await r.json();
  document.getElementById('kb-crumb').innerHTML = `<span class="kb-dot ${escHtml(n.category)}" style="display:inline-block;margin-right:6px;"></span><b>${escHtml(n.title)}</b> <span style="margin-left:8px;">${escHtml(n.path)} • ${escHtml(n.mtime)}</span>`;
  const origBar = document.getElementById('kb-orig-bar');
  const origs = n.orig_sources || [];
  if (origBar) {
    if (origs.length) {
      origBar.style.display = 'flex';
      origBar.innerHTML = origs.map(s => {
        if (s.type === 'whatsapp') {
          return `<button class="kb-orig-btn wa" onclick="openWaThread(${JSON.stringify(s.jid).replace(/"/g, '&quot;')}, true)">${escHtml(s.label)}</button>`;
        }
        if (s.type === 'ocr') {
          return `<button class="kb-orig-btn" style="border-color:rgba(245,158,11,0.55);background:rgba(245,158,11,0.14);color:#fde68a;" onclick="runNoteOcr(${JSON.stringify(s.path).replace(/"/g, '&quot;')}, this)">${escHtml(s.label)}</button>`;
        }
        const cls = s.type === 'drive' ? 'drive' : (s.type === 'gmail' ? 'gmail' : 'ha');
        return `<a class="kb-orig-btn ${cls}" href="${escHtml(s.url)}" target="_blank" rel="noopener noreferrer">${escHtml(s.label)}</a>`;
      }).join('');
    } else {
      origBar.style.display = 'none';
      origBar.innerHTML = '';
    }
  }
  mdBox.innerHTML = renderMarkdown(n.content);
  mdBox.scrollTop = 0;

  const blBox = document.getElementById('kb-backlinks');
  const blWrap = document.getElementById('kb-bl-wrap');
  const bl = n.backlinks || [];
  if (bl.length) {
    blBox.style.display = 'block';
    document.getElementById('kb-bl-title').textContent = `Linked Mentions (${bl.length} backlinks)`;
    blWrap.innerHTML = bl.map(b =>
      `<a class="wikilink" href="#" onclick="openKBNote(${JSON.stringify(b.path).replace(/"/g, '&quot;')});return false;">${escHtml(b.title)}</a>`
    ).join('');
  } else {
    blBox.style.display = 'none';
  }
}

function kbGoBack() {
  if (!KB.history.length) return;
  const prev = KB.history.pop();
  openKBNote(prev, false);
}

async function runNoteOcr(relPath, btn) {
  if (!relPath) return;
  if (btn) { btn.disabled = true; btn.textContent = '⏳ Running OCR…'; }
  try {
    const r = await fetch('/api/kb/ocr', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: relPath }),
    });
    const d = await r.json();
    if (d.ok) {
      await openKBNote(relPath, false, false);
    } else {
      if (btn) { btn.disabled = false; btn.textContent = '⚠️ OCR failed: ' + (d.error || 'error'); }
    }
  } catch (e) {
    if (btn) { btn.disabled = false; btn.textContent = '⚠️ OCR network error'; }
  }
}

const WA_VIEW = { jid: '', offset: 0, total: 0, msgs: [] };

function closeWaModal() {
  const bg = document.getElementById('wa-modal-bg');
  if (bg) bg.style.display = 'none';
}

async function openWaThread(jid, reset = true) {
  if (!jid) return;
  const bg = document.getElementById('wa-modal-bg');
  const body = document.getElementById('wa-modal-body');
  const moreBtn = document.getElementById('wa-more-btn');
  if (bg) bg.style.display = 'flex';
  if (reset) {
    WA_VIEW.jid = jid;
    WA_VIEW.offset = 0;
    WA_VIEW.msgs = [];
    body.innerHTML = '<div style="color:var(--muted);padding:16px;">Loading WhatsApp conversation…</div>';
  }
  const q = (document.getElementById('wa-modal-q')?.value || '').trim();
  const url = `/api/kb/wa-thread?jid=${encodeURIComponent(jid)}&limit=80&offset=${WA_VIEW.offset}` + (q ? `&q=${encodeURIComponent(q)}` : '');
  const r = await fetch(url);
  const d = await r.json();
  if (!d.ok) {
    body.innerHTML = `<div style="color:var(--err);padding:16px;">Error: ${escHtml(d.error || 'Failed to read chat')}</div>`;
    if (moreBtn) moreBtn.style.display = 'none';
    return;
  }
  WA_VIEW.total = d.total || 0;
  WA_VIEW.offset += (d.messages || []).length;
  WA_VIEW.msgs = WA_VIEW.msgs.concat(d.messages || []);
  document.getElementById('wa-modal-title').textContent = `💬 ${d.chat_name}`;
  document.getElementById('wa-modal-sub').textContent = `${WA_VIEW.msgs.length} / ${WA_VIEW.total} messages (${d.jid})`;

  // Render chronological (oldest at top, newest at bottom)
  const ordered = [...WA_VIEW.msgs].reverse();
  if (!ordered.length) {
    body.innerHTML = '<div style="color:var(--muted);padding:16px;">No messages found.</div>';
  } else {
    body.innerHTML = ordered.map(m => {
      const cls = m.is_from_me ? 'me' : 'them';
      const mediaBadge = m.media_type ? `<div style="font-size:.72rem;color:#7dd3fc;margin-bottom:3px;">📎 ${escHtml(m.media_type)}${m.filename ? ': ' + escHtml(m.filename) : ''}</div>` : '';
      return `<div class="wa-msg ${cls}">
        <div class="wa-msg-meta"><b>${escHtml(m.sender)}</b><span>${escHtml(m.ts)}</span></div>
        ${mediaBadge}
        <div style="white-space:pre-wrap;">${escHtml(m.content || '')}</div>
      </div>`;
    }).join('');
    if (reset) body.scrollTop = body.scrollHeight;
  }
  if (moreBtn) {
    moreBtn.style.display = WA_VIEW.offset < WA_VIEW.total ? 'inline-block' : 'none';
  }
}

function setKBMode(mode) {
  KB.mode = mode;
  document.getElementById('kb-note-view').style.display = mode === 'note' ? 'block' : 'none';
  document.getElementById('kb-graph-view').style.display = mode === 'graph' ? 'flex' : 'none';
  const bn = document.getElementById('kb-mode-note');
  const bg = document.getElementById('kb-mode-graph');
  bn.style.borderColor = mode === 'note' ? 'var(--accent)' : 'var(--border)';
  bn.style.color = mode === 'note' ? 'var(--accent)' : 'var(--text)';
  bg.style.borderColor = mode === 'graph' ? 'var(--accent)' : 'var(--border)';
  bg.style.color = mode === 'graph' ? 'var(--accent)' : 'var(--text)';
  if (mode === 'graph') {
    document.getElementById('kb-crumb').innerHTML = `<b>Knowledge Graph View</b> (${KB.notes.length} notes, ${KB.edges.length} links)`;
    initKBGraph();
  }
}

function resetKBGraphView() {
  if (!KB.graph) return;
  KB.graph.tx = 0; KB.graph.ty = 0; KB.graph.scale = 1;
}

function initKBGraph() {
  const canvas = document.getElementById('kb-canvas');
  if (!canvas || !KB.loaded) return;
  const rect = canvas.parentElement.getBoundingClientRect();
  const W = Math.max(360, Math.floor(rect.width || 700));
  const H = Math.max(420, Math.floor(rect.height || 520));
  canvas.width = W;
  canvas.height = H;

  const activeCat = KB.cat || 'all';
  const showIsolated = document.getElementById('kb-g-isolated')?.checked ?? false;

  const degMap = {};
  KB.edges.forEach(e => {
    degMap[e.source] = (degMap[e.source] || 0) + 1;
    degMap[e.target] = (degMap[e.target] || 0) + 1;
  });

  const hitSet = KB.searchHits || new Set();
  const hitNeighbors = new Set();
  if (hitSet.size > 0) {
    KB.edges.forEach(e => {
      if (hitSet.has(e.source)) hitNeighbors.add(e.target);
      if (hitSet.has(e.target)) hitNeighbors.add(e.source);
    });
  }

  const candidates = KB.notes.filter(n => {
    if (n.category === 'root') return false;
    if (hitSet.has(n.path)) return true;
    if (activeCat !== 'all' && n.category !== activeCat) return false;
    if (hitSet.size > 0 && hitNeighbors.has(n.path)) return true;
    const deg = degMap[n.path] || 0;
    if (!showIsolated && deg === 0) return false;
    return true;
  });
  // Keep graph snappy: prioritize search hits + their neighbors, then core nodes + highest-degree sources up to 240
  candidates.sort((a, b) => {
    const ha = hitSet.has(a.path) ? 0 : (hitNeighbors.has(a.path) ? 1 : 2);
    const hb = hitSet.has(b.path) ? 0 : (hitNeighbors.has(b.path) ? 1 : 2);
    if (ha !== hb) return ha - hb;
    const ca = a.category === 'sources' ? 1 : 0;
    const cb = b.category === 'sources' ? 1 : 0;
    if (ca !== cb) return ca - cb;
    return (degMap[b.path] || 0) - (degMap[a.path] || 0);
  });
  const picked = candidates.slice(0, 200);

  const nodes = [];
  const nodeById = {};
  picked.forEach((n, i) => {
    const deg = degMap[n.path] || 0;
    const angle = (i * 2.39996);
    const radius = 35 + Math.sqrt(i + 1) * 18;
    const node = {
      id: n.path,
      title: n.title,
      cat: n.category,
      deg,
      r: Math.min(13, 4.5 + Math.sqrt(deg) * 1.8),
      x: W / 2 + Math.cos(angle) * radius,
      y: H / 2 + Math.sin(angle) * radius,
      vx: 0,
      vy: 0,
    };
    nodeById[n.path] = node;
    nodes.push(node);
  });

  const links = [];
  const adj = {};
  KB.edges.forEach(e => {
    const s = nodeById[e.source], t = nodeById[e.target];
    if (s && t) {
      links.push({ s, t });
      (adj[s.id] = adj[s.id] || new Set()).add(t.id);
      (adj[t.id] = adj[t.id] || new Set()).add(s.id);
    }
  });

  if (KB.graph && KB.graph.raf) cancelAnimationFrame(KB.graph.raf);
  const st = {
    canvas, ctx: canvas.getContext('2d'), W, H, nodes, links, adj,
    tx: 0, ty: 0, scale: 1, hasForcedHits: hitSet.size > 0,
    hover: null, drag: null, panning: false, moved: false,
    px: 0, py: 0, alpha: 1.0, raf: null,
  };
  KB.graph = st;

  const toWorld = (cx, cy) => ({
    x: (cx - st.W / 2 - st.tx) / st.scale + st.W / 2,
    y: (cy - st.H / 2 - st.ty) / st.scale + st.H / 2,
  });
  const hitNode = (wx, wy) => {
    for (let i = st.nodes.length - 1; i >= 0; i--) {
      const n = st.nodes[i];
      const dx = wx - n.x, dy = wy - n.y;
      if (dx * dx + dy * dy <= (n.r + 5) * (n.r + 5)) return n;
    }
    return null;
  };

  const kick = () => {
    if (!st.raf && KB.mode === 'graph' && KB.graph === st) {
      st.raf = requestAnimationFrame(step);
    }
  };
  st.kick = kick;

  canvas.onmousedown = e => {
    const r = canvas.getBoundingClientRect();
    const cx = e.clientX - r.left, cy = e.clientY - r.top;
    const w = toWorld(cx, cy);
    st.moved = false; st.px = cx; st.py = cy;
    const hit = hitNode(w.x, w.y);
    if (hit) { st.drag = hit; st.alpha = Math.max(st.alpha, 0.35); }
    else { st.panning = true; }
    kick();
  };
  canvas.onmousemove = e => {
    const r = canvas.getBoundingClientRect();
    const cx = e.clientX - r.left, cy = e.clientY - r.top;
    if (Math.abs(cx - st.px) > 3 || Math.abs(cy - st.py) > 3) st.moved = true;
    const w = toWorld(cx, cy);
    if (st.drag) {
      st.drag.x = w.x; st.drag.y = w.y; st.drag.vx = 0; st.drag.vy = 0;
      kick();
    } else if (st.panning) {
      st.tx += cx - st.px; st.ty += cy - st.py;
      st.px = cx; st.py = cy;
      kick();
    } else {
      const prev = st.hover;
      st.hover = hitNode(w.x, w.y);
      canvas.style.cursor = st.hover ? 'pointer' : 'grab';
      if (st.hover !== prev) kick();
    }
  };
  window.onmouseup = () => {
    if (st.drag && !st.moved) openKBNote(st.drag.id);
    st.drag = null; st.panning = false;
  };
  canvas.onwheel = e => {
    e.preventDefault();
    const f = e.deltaY < 0 ? 1.12 : 0.89;
    st.scale = Math.max(0.25, Math.min(4.0, st.scale * f));
    kick();
  };

  const step = () => {
    if (KB.mode !== 'graph' || KB.graph !== st) return;
    if (st.alpha > 0.015) {
      const N = st.nodes.length;
      const rep = N > 120 ? 650 : 1200;
      for (let i = 0; i < N; i++) {
        const a = st.nodes[i];
        a.vx += (st.W / 2 - a.x) * 0.004 * st.alpha;
        a.vy += (st.H / 2 - a.y) * 0.004 * st.alpha;
        for (let j = i + 1; j < N; j++) {
          const b = st.nodes[j];
          let dx = a.x - b.x, dy = a.y - b.y;
          let d2 = dx * dx + dy * dy + 1;
          if (d2 > 55000) continue;
          const f = (rep / d2) * st.alpha;
          const d = Math.sqrt(d2);
          const fx = (dx / d) * f, fy = (dy / d) * f;
          a.vx += fx; a.vy += fy;
          b.vx -= fx; b.vy -= fy;
        }
      }
      for (const l of st.links) {
        const dx = l.t.x - l.s.x, dy = l.t.y - l.s.y;
        const d = Math.sqrt(dx * dx + dy * dy) + 0.1;
        const f = (d - 68) * 0.025 * st.alpha;
        const fx = (dx / d) * f, fy = (dy / d) * f;
        l.s.vx += fx; l.s.vy += fy;
        l.t.vx -= fx; l.t.vy -= fy;
      }
      for (const n of st.nodes) {
        if (n === st.drag) continue;
        n.vx *= 0.82; n.vy *= 0.82;
        n.x += Math.max(-18, Math.min(18, n.vx));
        n.y += Math.max(-18, Math.min(18, n.vy));
      }
      st.alpha *= 0.985;
    }

    const ctx = st.ctx;
    ctx.clearRect(0, 0, st.W, st.H);
    ctx.save();
    ctx.translate(st.W / 2 + st.tx, st.H / 2 + st.ty);
    ctx.scale(st.scale, st.scale);
    ctx.translate(-st.W / 2, -st.H / 2);

    const hov = st.hover;
    const hovAdj = hov ? (st.adj[hov.id] || new Set()) : null;
    const hits = KB.searchHits || new Set();
    const hasSearch = hits.size > 0;
    const searchAdj = new Set();
    if (hasSearch) {
      for (const hid of hits) {
        const s = st.adj[hid];
        if (s) s.forEach(nb => searchAdj.add(nb));
      }
    }

    for (const l of st.links) {
      const hiHov = hov && (l.s.id === hov.id || l.t.id === hov.id);
      const hiSearch = hasSearch && (hits.has(l.s.id) || hits.has(l.t.id));
      if (hiHov) {
        ctx.strokeStyle = 'rgba(56,189,248,0.88)';
        ctx.lineWidth = 1.8 / st.scale;
      } else if (hiSearch) {
        ctx.strokeStyle = 'rgba(250,204,21,0.72)';
        ctx.lineWidth = 1.5 / st.scale;
      } else if (hov || hasSearch) {
        ctx.strokeStyle = 'rgba(100,116,139,0.08)';
        ctx.lineWidth = 0.7 / st.scale;
      } else {
        ctx.strokeStyle = 'rgba(100,116,139,0.28)';
        ctx.lineWidth = 0.9 / st.scale;
      }
      ctx.beginPath();
      ctx.moveTo(l.s.x, l.s.y);
      ctx.lineTo(l.t.x, l.t.y);
      ctx.stroke();
    }

    for (const n of st.nodes) {
      const isHit = hasSearch && hits.has(n.id);
      const isSearchNb = hasSearch && !isHit && searchAdj.has(n.id);
      const dimHov = hov && n.id !== hov.id && !hovAdj.has(n.id);
      const dimSearch = hasSearch && !isHit && !isSearchNb;
      const dim = hov ? dimHov : dimSearch;
      ctx.globalAlpha = dim ? 0.14 : (isSearchNb && !hov ? 0.68 : 1.0);

      if (isHit) {
        // Golden search glow halo
        ctx.fillStyle = 'rgba(250,204,21,0.28)';
        ctx.beginPath();
        ctx.arc(n.x, n.y, n.r + 6 / Math.sqrt(st.scale), 0, Math.PI * 2);
        ctx.fill();
      }

      const drawR = isHit ? n.r + 2 : n.r;
      ctx.fillStyle = KB_CAT_COLORS[n.cat] || '#94a3b8';
      ctx.beginPath();
      ctx.arc(n.x, n.y, drawR, 0, Math.PI * 2);
      ctx.fill();

      if (isHit) {
        ctx.strokeStyle = '#facc15';
        ctx.lineWidth = 2.4 / st.scale;
        ctx.stroke();
      } else if (n.id === KB.currentPath || (hov && n.id === hov.id)) {
        ctx.strokeStyle = '#ffffff';
        ctx.lineWidth = 2 / st.scale;
        ctx.stroke();
      }

      const showLabel = isHit || (!dim && (n.deg >= 3 || isSearchNb || (hov && (n.id === hov.id || hovAdj.has(n.id))) || st.scale > 1.45));
      if (showLabel) {
        ctx.fillStyle = isHit ? '#fef08a' : '#e2e8f0';
        const fsize = Math.max(9, (isHit ? 12 : 11) / Math.sqrt(st.scale));
        ctx.font = `${isHit ? '700 ' : ''}${fsize}px -apple-system, sans-serif`;
        ctx.fillText(n.title.slice(0, 34), n.x + drawR + 5, n.y + 3.5);
      }
    }
    ctx.restore();
    if (st.alpha > 0.015 || st.drag || st.panning) {
      st.raf = requestAnimationFrame(step);
    } else {
      st.raf = null;
    }
  };
  st.raf = requestAnimationFrame(step);
}

const qsParams = new URLSearchParams(window.location.search);
const qsTab = qsParams.get('tab');
const qsNote = qsParams.get('note');
const hashTab = (window.location.hash || '').replace(/^#/, '');
const savedTab = (qsTab && document.getElementById(`pane-${qsTab}`))
  ? qsTab
  : ((hashTab && document.getElementById(`pane-${hashTab}`)) ? hashTab : localStorage.getItem('paperstreet_active_tab'));
if (savedTab && document.getElementById(`pane-${savedTab}`)) {
  switchTab(savedTab);
}
window.addEventListener('hashchange', () => {
  const h = (window.location.hash || '').replace(/^#/, '');
  if (h && document.getElementById(`pane-${h}`)) switchTab(h);
});
// --- PaperStreetAI Web Chat (Replica of Android App, synced via /api/web/*) ---
const PS_CHAT = { msgs: [], busy: false, rec: null, chunks: [], audioEl: null };

if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('/sw.js').catch(() => {});
}

loadLLMRouting();
loadStatus();
loadPsChatHistory();
loadAuthHealth(false);
const qsMode = qsParams.get('mode');
if (qsMode === 'graph') {
  loadKB(false).then(() => setTimeout(() => setKBMode('graph'), 350)).catch(() => {});
} else if (qsNote) {
  loadKB(false).then(() => openKBNote(qsNote, false, false)).catch(() => {});
}
setInterval(loadStatus, 30000);
setInterval(() => loadAuthHealth(false), 60000);
setInterval(() => { if (!PS_CHAT.busy && !PS_CHAT.rec) loadPsChatHistory(true); }, 10000);

function setPsChatStatus(txt) {
  const el = document.getElementById('ps-chat-status');
  if (!el) return;
  if (txt) { el.textContent = txt; el.style.display = 'block'; }
  else { el.style.display = 'none'; }
}

function updatePsActionBtn() {
  const btn = document.getElementById('ps-chat-action');
  const inp = document.getElementById('ps-chat-in');
  if (!btn || !inp) return;
  if (PS_CHAT.rec) {
    btn.className = 'ps-circle-btn rec';
    btn.textContent = '⏹';
  } else if (inp.value.trim()) {
    btn.className = 'ps-circle-btn send';
    btn.textContent = '➤';
  } else {
    btn.className = 'ps-circle-btn mic';
    btn.textContent = '🎤';
  }
}

function renderPsChat() {
  const box = document.getElementById('ps-chat-msgs');
  if (!box) return;
  if (!PS_CHAT.msgs.length) {
    box.innerHTML = '<div style="color:var(--muted);font-size:.82rem;text-align:center;padding:24px 0;">Type a message or tap the microphone to chat with PaperStreetAI.</div>';
    return;
  }
  box.innerHTML = PS_CHAT.msgs.map(m => {
    const cls = m.role === 'user' ? 'user' : 'assistant';
    const aid = m.audio_id && m.audio_id !== 'null' ? m.audio_id : null;
    const srcBadge = m.source === 'telegram' ? '<div style="font-size:.66rem;opacity:.7;margin-bottom:2px;">✈️ Telegram</div>' : '';
    const playBtn = aid
      ? `<div style="margin-top:6px;"><button onclick="playPsWebAudio(${JSON.stringify(aid).replace(/"/g, '&quot;')})" style="padding:3px 9px;font-size:.72rem;background:#0f172a;border-color:#38bdf8;color:#38bdf8;">▶ Play audio</button></div>`
      : '';
    return `<div class="ps-bubble ${cls}">${srcBadge}${escHtml(m.text || '')}${playBtn}</div>`;
  }).join('');
  box.scrollTop = box.scrollHeight;
}

async function loadPsChatHistory(silent = false) {
  try {
    const r = await fetch('/api/web/history?limit=60');
    if (!r.ok) {
      if (!silent) { setPsChatStatus('Could not load chat history (HTTP ' + r.status + ')'); renderPsChat(); }
      return;
    }
    const d = await r.json();
    const incoming = d.messages || [];
    const lastOld = PS_CHAT.msgs.length ? PS_CHAT.msgs[PS_CHAT.msgs.length - 1].id : -1;
    const lastNew = incoming.length ? incoming[incoming.length - 1].id : -1;
    if (silent && incoming.length === PS_CHAT.msgs.length && lastOld === lastNew) return;
    PS_CHAT.msgs = incoming;
    renderPsChat();
  } catch (e) {
    if (!silent) { setPsChatStatus('Failed to load chat history'); renderPsChat(); }
  }
}

function playPsWebAudio(audioId) {
  if (PS_CHAT.audioEl) { try { PS_CHAT.audioEl.pause(); } catch (_) {} }
  const a = new Audio(`/api/web/audio/${encodeURIComponent(audioId)}`);
  PS_CHAT.audioEl = a;
  a.play().catch(() => {});
}

function onPsActionClick() {
  const inp = document.getElementById('ps-chat-in');
  if (PS_CHAT.rec) { togglePsWebVoice(); return; }
  if (inp && inp.value.trim()) sendPsWebChat();
  else togglePsWebVoice();
}

async function sendPsWebChat() {
  const inp = document.getElementById('ps-chat-in');
  if (!inp || PS_CHAT.busy) return;
  const text = inp.value.trim();
  if (!text) return;
  inp.value = '';
  updatePsActionBtn();
  PS_CHAT.busy = true;
  const wantTts = Boolean(document.getElementById('ps-chat-tts')?.checked);
  PS_CHAT.msgs.push({ id: Date.now(), role: 'user', text });
  renderPsChat();
  setPsChatStatus('PaperStreetAI is thinking…');
  try {
    const r = await fetch('/api/web/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, want_tts: wantTts }),
    });
    const d = await r.json();
    if (d.ok) {
      setPsChatStatus('');
      await loadPsChatHistory();
      if (wantTts && d.audio_id) playPsWebAudio(d.audio_id);
    } else {
      setPsChatStatus('Error: ' + (d.error || 'send failed'));
    }
  } catch (e) {
    setPsChatStatus('Network error: ' + e.message);
  } finally {
    PS_CHAT.busy = false;
  }
}

async function resetPsWebChat() {
  if (PS_CHAT.busy) return;
  setPsChatStatus('Starting new session…');
  try {
    await fetch('/api/web/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: '', reset: true }),
    });
    setPsChatStatus('New session started');
    setTimeout(() => setPsChatStatus(''), 2500);
  } catch (_) {
    setPsChatStatus('');
  }
}

async function togglePsWebVoice() {
  if (PS_CHAT.busy) return;
  if (!PS_CHAT.rec) {
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const mime = MediaRecorder.isTypeSupported('audio/webm') ? 'audio/webm' : '';
      const mr = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream);
      PS_CHAT.chunks = [];
      mr.ondataavailable = e => { if (e.data && e.data.size) PS_CHAT.chunks.push(e.data); };
      mr.onstop = async () => {
        stream.getTracks().forEach(t => t.stop());
        const blob = new Blob(PS_CHAT.chunks, { type: mr.mimeType || 'audio/webm' });
        PS_CHAT.rec = null;
        updatePsActionBtn();
        if (blob.size < 512) { setPsChatStatus('Recording too short'); return; }
        PS_CHAT.busy = true;
        setPsChatStatus('Sending voice note to PaperStreetAI…');
        const wantTts = Boolean(document.getElementById('ps-chat-tts')?.checked);
        const ext = (mr.mimeType || '').includes('mp4') ? 'm4a' : ((mr.mimeType || '').includes('ogg') ? 'ogg' : 'webm');
        try {
          const r = await fetch(`/api/web/voice?want_tts=${wantTts ? '1' : '0'}`, {
            method: 'POST',
            headers: { 'X-Audio-Ext': ext, 'Content-Type': blob.type || 'audio/webm' },
            body: blob,
          });
          const d = await r.json();
          if (d.ok) {
            setPsChatStatus('');
            await loadPsChatHistory();
            if (wantTts && d.audio_id) playPsWebAudio(d.audio_id);
          } else {
            setPsChatStatus('Voice error: ' + (d.error || 'failed'));
          }
        } catch (e) {
          setPsChatStatus('Voice network error: ' + e.message);
        } finally {
          PS_CHAT.busy = false;
        }
      };
      mr.start();
      PS_CHAT.rec = mr;
      updatePsActionBtn();
      setPsChatStatus('Recording voice note… tap ⏹ to send');
    } catch (e) {
      setPsChatStatus('Microphone permission denied or unavailable');
    }
  } else {
    try { PS_CHAT.rec.stop(); } catch (_) {}
  }
}

// --- AGY Voce Live (Private WebSocket behind Caddy + Authelia 2FA) ---
let _vWs = null, _vInCtx = null, _vOutCtx = null, _vStream = null, _vProc = null;
let _vNextPlay = 0, _vSources = [], _vMuted = false;

function _vLog(msg) {
  const el = document.getElementById('voice-log');
  if (!el) return;
  const line = document.createElement('div');
  line.textContent = `[${new Date().toLocaleTimeString()}] ${msg}`;
  el.appendChild(line);
  el.scrollTop = el.scrollHeight;
}
function _vSetStatus(text, color) {
  const st = document.getElementById('voice-status');
  const dot = document.getElementById('voice-dot');
  if (st) st.textContent = text;
  if (dot) dot.style.background = color;
}
function _vClearPlayback() {
  for (const s of _vSources) { try { s.stop(); } catch (_) {} }
  _vSources = [];
  if (_vOutCtx) _vNextPlay = _vOutCtx.currentTime;
}
function _vDownsampleTo16k(float32, inRate) {
  const ratio = inRate / 16000;
  const outLen = Math.floor(float32.length / ratio);
  const pcm = new Int16Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const idx = Math.floor(i * ratio);
    const s = Math.max(-1, Math.min(1, float32[idx]));
    pcm[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
  }
  return pcm.buffer;
}
async function toggleVoiceCall() {
  if (_vWs) { stopVoiceCall(); return; }
  const bar = document.getElementById('voice-call-bar');
  const btn = document.getElementById('voice-call-toggle-btn');
  const muteBtn = document.getElementById('voice-mute-btn');
  bar.style.display = 'block';
  document.getElementById('voice-log').innerHTML = '';
  _vSetStatus('Requesting microphone...', '#f59e0b');
  try {
    _vStream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    _vWs = new WebSocket(`${proto}//${location.host}/web/voice`);
    _vWs.binaryType = 'arraybuffer';
    _vSetStatus('Connecting to Gemini Live...', '#f59e0b');

    _vOutCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 24000 });
    _vNextPlay = _vOutCtx.currentTime;

    _vWs.onopen = () => {
      _vInCtx = new (window.AudioContext || window.webkitAudioContext)();
      const src = _vInCtx.createMediaStreamSource(_vStream);
      _vProc = _vInCtx.createScriptProcessor(4096, 1, 1);
      _vProc.onaudioprocess = (ev) => {
        if (!_vWs || _vWs.readyState !== 1 || _vMuted) return;
        const buf = _vDownsampleTo16k(ev.inputBuffer.getChannelData(0), _vInCtx.sampleRate);
        _vWs.send(buf);
      };
      src.connect(_vProc);
      _vProc.connect(_vInCtx.destination);
      btn.textContent = '🔴 In Call';
      muteBtn.style.display = 'inline-block';
    };

    _vWs.onmessage = (ev) => {
      if (typeof ev.data === 'string') {
        const msg = JSON.parse(ev.data);
        if (msg.type === 'ready') { _vSetStatus('Connected — speak now!', '#10b981'); _vLog('Gemini Live session active (Wiki R/W + HA + Telegram)'); }
        else if (msg.type === 'interrupted') { _vClearPlayback(); }
        else if (msg.type === 'tool') { _vLog(`Tool: ${msg.name}(${JSON.stringify(msg.args || {})})`); }
        else if (msg.type === 'hangup') {
          _vLog('Marla closed the call (' + (msg.reason || 'done') + ')');
          const waitMs = _vOutCtx ? Math.max(0, (_vNextPlay - _vOutCtx.currentTime) * 1000) + 300 : 300;
          setTimeout(() => stopVoiceCall(), Math.min(waitMs, 5000));
        }
        else if (msg.type === 'error') { _vSetStatus('Error: ' + msg.message, '#ef4444'); _vLog('ERROR: ' + msg.message); }
      } else if (ev.data instanceof ArrayBuffer && _vOutCtx) {
        const i16 = new Int16Array(ev.data);
        const f32 = new Float32Array(i16.length);
        for (let i = 0; i < i16.length; i++) f32[i] = i16[i] / 32768;
        const ab = _vOutCtx.createBuffer(1, f32.length, 24000);
        ab.getChannelData(0).set(f32);
        const src = _vOutCtx.createBufferSource();
        src.buffer = ab;
        src.connect(_vOutCtx.destination);
        const startAt = Math.max(_vOutCtx.currentTime, _vNextPlay);
        src.start(startAt);
        _vNextPlay = startAt + ab.duration;
        _vSources.push(src);
        src.onended = () => { _vSources = _vSources.filter(x => x !== src); };
      }
    };

    _vWs.onclose = () => { stopVoiceCall(); };
    _vWs.onerror = () => { _vSetStatus('WebSocket error', '#ef4444'); };
  } catch (err) {
    _vSetStatus('Microphone unavailable: ' + err.message, '#ef4444');
    stopVoiceCall(true);
  }
}
function toggleVoiceMute() {
  _vMuted = !_vMuted;
  const b = document.getElementById('voice-mute-btn');
  if (b) b.textContent = _vMuted ? '🔇 Unmute' : '🎙️ Mute';
}
function stopVoiceCall(keepBar) {
  _vClearPlayback();
  if (_vProc) { try { _vProc.disconnect(); } catch (_) {} _vProc = null; }
  if (_vInCtx) { try { _vInCtx.close(); } catch (_) {} _vInCtx = null; }
  if (_vOutCtx) { try { _vOutCtx.close(); } catch (_) {} _vOutCtx = null; }
  if (_vStream) { _vStream.getTracks().forEach(t => t.stop()); _vStream = null; }
  if (_vWs) { const w = _vWs; _vWs = null; try { w.close(); } catch (_) {} }
  _vMuted = false;
  const btn = document.getElementById('voice-call-toggle-btn');
  const muteBtn = document.getElementById('voice-mute-btn');
  if (btn) btn.textContent = '📞 Talk to Marla';
  if (muteBtn) { muteBtn.style.display = 'none'; muteBtn.textContent = '🎙️ Mute'; }
  _vSetStatus('Call ended', '#64748b');
  if (!keepBar) { const bar = document.getElementById('voice-call-bar'); if (bar) bar.style.display = 'none'; }
}
</script>
</body>
</html>
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # keep container logs clean

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            return

    def _send(self, code, content_type, body_bytes):
        try:
            use_gzip = (
                len(body_bytes) > 1024
                and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
                and content_type.startswith(("text/", "application/json", "application/javascript", "image/svg"))
            )
            payload = gzip.compress(body_bytes, compresslevel=5) if use_gzip else body_bytes
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_GET(self):
        parsed_path = urllib.parse.urlparse(self.path).path
        if parsed_path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8", HTML_PAGE.encode("utf-8"))
        elif self.path.startswith("/api/status"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            force = qs.get("force", ["0"])[0] in ("1", "true", "yes")
            body = json.dumps(get_cached_status(force=force), ensure_ascii=False).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
        elif self.path == "/api/brave/status":
            body = json.dumps(_brave_ctl_req("/status"), ensure_ascii=False).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
        elif self.path == "/api/preflight":
            body = json.dumps(run_preflight(), ensure_ascii=False).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
        elif self.path.startswith("/api/logs"):
            svc = "wiki"
            if "service=" in self.path:
                svc = self.path.split("service=", 1)[1].split("&", 1)[0]
            body = json.dumps({"service": svc, "content": get_service_log(svc)}, ensure_ascii=False).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
        elif self.path.startswith("/api/kb/index"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            force = qs.get("force", ["0"])[0] == "1"
            scope = qs.get("scope", ["core"])[0].lower()
            idx = get_kb_index(force=force)
            if scope == "full":
                kept_notes = idx["notes"]
                kept_edges = idx["edges"]
                kept_slug_map = idx["slug_map"]
                out_scope = "full"
            else:
                core = [n for n in idx["notes"] if n["category"] != "sources"]
                srcs = [n for n in idx["notes"] if n["category"] == "sources"]
                srcs.sort(key=lambda n: (n["link_count"] + n["backlink_count"], n["mtime"]), reverse=True)
                kept_notes = core + srcs[:250]
                kept_paths = {n["path"] for n in kept_notes}
                kept_edges = [e for e in idx["edges"] if e["source"] in kept_paths and e["target"] in kept_paths]
                kept_slug_map = {k: v for k, v in idx["slug_map"].items() if v in kept_paths}
                out_scope = "core"
            payload = {
                "scope": out_scope,
                "total_notes": len(idx["notes"]),
                "shown_notes": len(kept_notes),
                "stats": idx["stats"],
                "notes": kept_notes,
                "edges": kept_edges,
                "slug_map": kept_slug_map,
            }
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
        elif self.path.startswith("/api/kb/note"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            rel_path = qs.get("path", [""])[0]
            if not rel_path:
                slug = qs.get("slug", [""])[0].strip().lower()
                if slug:
                    rel_path = get_kb_index()["slug_map"].get(slug, "")
            note = get_kb_note(rel_path) if rel_path else None
            if note is None:
                self._send(404, "application/json; charset=utf-8", b'{"error":"Note not found"}')
            else:
                body = json.dumps(note, ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
        elif self.path.startswith("/api/kb/search"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            q = qs.get("q", [""])[0]
            cat = qs.get("category", [""])[0] or None
            res = search_kb_notes(q, category=cat)
            body = json.dumps({"query": q, "mode": res["mode"], "results": res["results"]}, ensure_ascii=False).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
        elif self.path.startswith("/api/kb/wa-thread"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            jid = qs.get("jid", [""])[0].strip()
            q = qs.get("q", [""])[0].strip()
            try:
                limit = int(qs.get("limit", ["100"])[0])
                offset = int(qs.get("offset", ["0"])[0])
            except ValueError:
                limit, offset = 100, 0
            res = get_wa_thread(jid, limit=limit, offset=offset, q=q)
            self._send(200 if res.get("ok") else 400, "application/json; charset=utf-8", json.dumps(res, ensure_ascii=False).encode("utf-8"))
        elif self.path == "/agy.apk":
            if not os.path.isfile(MOBILE_APK_PATH):
                self._send(404, "text/plain", b"APK not built yet")
                return
            with open(MOBILE_APK_PATH, "rb") as f:
                apk_bytes = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.android.package-archive")
            self.send_header("Content-Disposition", 'attachment; filename="paperstreet-android.apk"')
            self.send_header("Content-Length", str(len(apk_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(apk_bytes)
        elif self.path == "/api/mobile/health":
            if not _check_mobile_auth(self.headers):
                self._send(401, "application/json; charset=utf-8", b'{"ok":false,"error":"Unauthorized"}')
                return
            body = json.dumps({"ok": True, "voice_live": True, "tts_enabled": bool(GEMINI_API_KEY)}).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
        elif self.path == "/api/mobile/app-update":
            if not _check_mobile_auth(self.headers):
                self._send(401, "application/json; charset=utf-8", b'{"ok":false,"error":"Unauthorized"}')
                return
            meta = {"versionCode": 0, "versionName": "", "changelog": ""}
            if os.path.isfile(MOBILE_APK_META_PATH):
                try:
                    with open(MOBILE_APK_META_PATH, "r", encoding="utf-8") as f:
                        meta.update(json.load(f))
                except Exception:
                    pass
            apk_ok = os.path.isfile(MOBILE_APK_PATH)
            meta["ok"] = True
            meta["apk_available"] = apk_ok
            meta["apk_size"] = os.path.getsize(MOBILE_APK_PATH) if apk_ok else 0
            self._send(200, "application/json; charset=utf-8", json.dumps(meta, ensure_ascii=False).encode("utf-8"))
        elif self.path == "/api/mobile/app-apk":
            if not _check_mobile_auth(self.headers):
                self._send(401, "application/json; charset=utf-8", b'{"ok":false,"error":"Unauthorized"}')
                return
            if not os.path.isfile(MOBILE_APK_PATH):
                self._send(404, "application/json; charset=utf-8", b'{"ok":false,"error":"APK not available"}')
                return
            with open(MOBILE_APK_PATH, "rb") as f:
                apk_bytes = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.android.package-archive")
            self.send_header("Content-Disposition", 'attachment; filename="paperstreet-android.apk"')
            self.send_header("Content-Length", str(len(apk_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(apk_bytes)
        elif self.path.startswith("/api/mobile/history") or self.path.startswith("/api/web/history"):
            if self.path.startswith("/api/mobile/") and not _check_mobile_auth(self.headers):
                self._send(401, "application/json; charset=utf-8", b'{"ok":false,"error":"Unauthorized"}')
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                limit = max(1, min(200, int(qs.get("limit", ["50"])[0])))
            except ValueError:
                limit = 50
            with _MOBILE_CHAT_LOCK:
                msgs = _load_mobile_chat().get("messages", [])[-limit:]
            body = json.dumps({"ok": True, "messages": msgs}, ensure_ascii=False).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
        elif self.path.startswith("/api/auth-health"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            force = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
            body = json.dumps(collect_auth_health(force=force), ensure_ascii=False).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
        elif self.path.startswith("/api/llm-routing"):
            if DEMO_MODE:
                body = json.dumps({
                    "ok": True,
                    "config": {
                        "agents_mode": "auto",
                        "backfill_mode": "local",
                        "local_model": "inkling-2-mini-gsq-rco-iq3_s",
                        "wol_enabled": True,
                        "auto_suspend_minutes": 25,
                        "llm_server_address": "10.0.0.42",
                        "llm_server_port": 8080,
                        "llm_server_mac": "aa:bb:cc:dd:ee:ff",
                    },
                    "local_llm": {"online": True, "models": ["inkling-2-mini-128k"]},
                }, ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
                return
            try:
                local_llm_ctl = _import_local_llm_ctl()
                cfg = local_llm_ctl.load_routing()
                now_v = time.time()
                if _LOCAL_LLM_STATUS_CACHE["data"] is not None and (now_v - _LOCAL_LLM_STATUS_CACHE["ts"] < 10):
                    st = _LOCAL_LLM_STATUS_CACHE["data"]
                else:
                    st = local_llm_ctl.check_online(
                        str(cfg.get("llm_server_address") or ""),
                        int(cfg.get("llm_server_port") or 8080),
                        timeout=1.2,
                    )
                    _LOCAL_LLM_STATUS_CACHE["data"] = st
                    _LOCAL_LLM_STATUS_CACHE["ts"] = now_v
                body = json.dumps({"ok": True, "config": cfg, "local_llm": st}, ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            except Exception as exc:
                self._send(200, "application/json; charset=utf-8", json.dumps({"ok": False, "config": {}, "local_llm": {"online": False}, "error": str(exc)}).encode("utf-8"))
        elif self.path.startswith("/api/mobile/events"):
            if not _check_mobile_auth(self.headers):
                self._send(401, "application/json; charset=utf-8", b'{"ok":false,"error":"Unauthorized"}')
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                since = int(qs.get("since", ["0"])[0])
            except ValueError:
                since = 0
            with _MOBILE_CHAT_LOCK:
                msgs = [
                    m for m in _load_mobile_chat().get("messages", [])
                    if int(m.get("id", 0)) > since and m.get("role") == "assistant"
                ]
            body = json.dumps({"ok": True, "messages": msgs}, ensure_ascii=False).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
        elif self.path.startswith("/api/mobile/audio/") or self.path.startswith("/api/web/audio/"):
            if self.path.startswith("/api/mobile/") and not _check_mobile_auth(self.headers):
                self._send(401, "application/json; charset=utf-8", b'{"ok":false,"error":"Unauthorized"}')
                return
            audio_id = self.path.split("/audio/", 1)[1].split("?", 1)[0]
            if not _MOBILE_AUDIO_ID_RE.fullmatch(audio_id):
                self._send(400, "application/json; charset=utf-8", b'{"ok":false,"error":"Invalid audio id"}')
                return
            audio_path = os.path.join(MOBILE_AUDIO_DIR, f"{audio_id}.ogg")
            if not os.path.isfile(audio_path):
                self._send(404, "application/json; charset=utf-8", b'{"ok":false,"error":"Audio not found"}')
                return
            with open(audio_path, "rb") as f:
                self._send(200, "audio/ogg", f.read())
        elif self.path == "/site.webmanifest":
            manifest = {
                "name": "PaperStreetAI — Dashboard",
                "short_name": "PaperStreetAI",
                "start_url": "/",
                "scope": "/",
                "display": "standalone",
                "background_color": "#0b0f17",
                "theme_color": "#0b0f17",
                "icons": [
                    {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
                    {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
                    {"src": "/favicon.svg", "sizes": "any", "type": "image/svg+xml"},
                ],
            }
            self._send(200, "application/manifest+json", json.dumps(manifest).encode("utf-8"))
        elif self.path in ("/sw.js", "/favicon.svg", "/icon-192.png", "/icon-512.png"):
            portal_assets = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "caddy", "portal")
            fname = self.path.lstrip("/")
            fpath = os.path.join(portal_assets, fname)
            if not os.path.isfile(fpath):
                self._send(404, "text/plain", b"Not Found")
                return
            ctype = {
                "sw.js": "application/javascript; charset=utf-8",
                "favicon.svg": "image/svg+xml",
                "icon-192.png": "image/png",
                "icon-512.png": "image/png",
            }[fname]
            with open(fpath, "rb") as f:
                self._send(200, ctype, f.read())
        elif self.path == "/healthz":
            self._send(200, "text/plain", b"ok")
        else:
            self._send(404, "text/plain", b"Not Found")

    def do_POST(self):
        if self.path == "/api/brave/start":
            res = _brave_ctl_req("/start", "POST")
            self._send(200 if res.get("ok") else 500, "application/json; charset=utf-8", json.dumps(res).encode("utf-8"))
            return
        if self.path == "/api/brave/stop":
            res = _brave_ctl_req("/stop", "POST")
            self._send(200 if res.get("ok") else 500, "application/json; charset=utf-8", json.dumps(res).encode("utf-8"))
            return
        if self.path == "/api/kb/ocr":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(length, 4096)).decode("utf-8") if length > 0 else "{}"
                data = json.loads(raw) if raw.strip() else {}
            except Exception:
                data = {}
            rel_path = str(data.get("path") or "").strip()
            ocr_script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "ocr_note.py")
            if not rel_path or not os.path.isfile(ocr_script):
                self._send(400, "application/json; charset=utf-8", b'{"ok":false,"error":"Invalid path or ocr_note.py missing"}')
                return
            try:
                proc = subprocess.run(
                    ["python3", ocr_script, rel_path],
                    capture_output=True, text=True, timeout=180,
                )
                out = (proc.stdout or "").strip()
                res = json.loads(out.splitlines()[-1]) if out else {"ok": False, "error": proc.stderr[:200]}
                if res.get("ok"):
                    _KB_CACHE["ts"] = 0.0
                self._send(200 if res.get("ok") else 400, "application/json; charset=utf-8", json.dumps(res, ensure_ascii=False).encode("utf-8"))
            except Exception as exc:
                self._send(500, "application/json; charset=utf-8", json.dumps({"ok": False, "error": str(exc)}).encode("utf-8"))
            return
        if self.path == "/api/trigger-batch":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(length, 1024)).decode("utf-8") if length > 0 else "{}"
                data = json.loads(raw) if raw.strip() else {}
            except Exception:
                data = {}
            ok, msg = start_batch_import(max_batches=data.get("max_batches"))
            code = 202 if ok else 409
            body = json.dumps({"ok": ok, "message": msg}).encode("utf-8")
            self._send(code, "application/json; charset=utf-8", body)
        elif self.path == "/api/custom-import":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(length, 4096)).decode("utf-8") if length > 0 else "{}"
                data = json.loads(raw)
            except Exception:
                data = {}
            ok, msg = start_custom_import(data.get("source", ""), data.get("query", ""))
            code = 202 if ok else 400
            body = json.dumps({"ok": ok, "message": msg}).encode("utf-8")
            self._send(code, "application/json; charset=utf-8", body)
        elif self.path == "/api/custom-weave":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(length, 4096)).decode("utf-8") if length > 0 else "{}"
                data = json.loads(raw)
            except Exception:
                data = {}
            ok, msg = start_custom_weave(data.get("query", ""))
            code = 202 if ok else 400
            body = json.dumps({"ok": ok, "message": msg}).encode("utf-8")
            self._send(code, "application/json; charset=utf-8", body)
        elif self.path == "/api/weave-graph":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(length, 1024)).decode("utf-8") if length > 0 else "{}"
                data = json.loads(raw) if raw.strip() else {}
            except Exception:
                data = {}
            ok, msg = start_graph_weave(
                max_batches=data.get("max_batches", 4),
                skip_quota=bool(data.get("skip_quota", False)),
            )
            code = 202 if ok else 409
            body = json.dumps({"ok": ok, "message": msg}).encode("utf-8")
            self._send(code, "application/json; charset=utf-8", body)
        elif self.path == "/api/internal/wa-ai":
            if not _check_mobile_auth(self.headers):
                self._send(401, "application/json; charset=utf-8", b'{"ok":false,"error":"Unauthorized"}')
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(length, 262144)).decode("utf-8") if length > 0 else "{}"
                data = json.loads(raw) if raw.strip() else {}
            except Exception:
                self._send(400, "application/json; charset=utf-8", b'{"ok":false,"error":"Invalid JSON"}')
                return
            prompt = str(data.get("prompt") or "").strip()
            label = str(data.get("label") or "WA:/ai").strip()
            if not prompt:
                self._send(400, "application/json; charset=utf-8", b'{"ok":false,"error":"Empty prompt"}')
                return
            try:
                watcher_dir = os.path.join(HOMELAB_DIR, "event-watcher")
                if watcher_dir not in sys.path:
                    sys.path.insert(0, watcher_dir)
                from config import load_config as _watcher_load_config
                from triggers import trigger_agy as _watcher_trigger_agy
                cfg = _watcher_load_config()
                rc, out, err = _watcher_trigger_agy(cfg, prompt)
                payload = {
                    "ok": rc == 0,
                    "rc": rc,
                    "label": label,
                    "stdout": out[-2000:],
                    "stderr": err[-1000:],
                }
                self._send(200 if rc == 0 else 500, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            except Exception as exc:
                self._send(500, "application/json; charset=utf-8", json.dumps({"ok": False, "rc": 1, "error": str(exc)}).encode("utf-8"))
        elif self.path in ("/api/mobile/chat", "/api/web/chat"):
            if self.path.startswith("/api/mobile/") and not _check_mobile_auth(self.headers):
                self._send(401, "application/json; charset=utf-8", b'{"ok":false,"error":"Unauthorized"}')
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(length, 65536)).decode("utf-8") if length > 0 else "{}"
                data = json.loads(raw) if raw.strip() else {}
            except Exception:
                self._send(400, "application/json; charset=utf-8", b'{"ok":false,"error":"Invalid JSON"}')
                return
            text = str(data.get("text") or "").strip()
            want_tts = bool(data.get("want_tts", False))
            reset = bool(data.get("reset", False))
            if not text and not reset:
                self._send(400, "application/json; charset=utf-8", b'{"ok":false,"error":"Empty text"}')
                return
            try:
                src_tag = "web" if self.path.startswith("/api/web/") else "mobile"
                res = _run_mobile_turn(user_text=text, want_tts=want_tts, reset=reset, source=src_tag)
                self._send(200, "application/json; charset=utf-8", json.dumps(res, ensure_ascii=False).encode("utf-8"))
            except Exception as exc:
                self._send(500, "application/json; charset=utf-8", json.dumps({"ok": False, "error": str(exc)}).encode("utf-8"))
        elif self.path.startswith("/api/llm-routing"):
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(length, 16384)).decode("utf-8") if length > 0 else "{}"
                data = json.loads(raw) if raw.strip() else {}
            except Exception:
                self._send(400, "application/json; charset=utf-8", b'{"ok":false,"error":"Invalid JSON"}')
                return
            if DEMO_MODE:
                self._send(200, "application/json; charset=utf-8", json.dumps({"ok": True, "config": data}).encode("utf-8"))
                return
            try:
                local_llm_ctl = _import_local_llm_ctl()
                cfg = local_llm_ctl.save_routing(data)
                self._send(200, "application/json; charset=utf-8", json.dumps({"ok": True, "config": cfg}).encode("utf-8"))
            except Exception as exc:
                self._send(503, "application/json; charset=utf-8", json.dumps({"ok": False, "error": str(exc)}).encode("utf-8"))
        elif self.path.startswith("/api/local-llm-wake"):
            if DEMO_MODE:
                self._send(200, "application/json; charset=utf-8", json.dumps({"ok": True, "mac": "aa:bb:cc:dd:ee:ff"}).encode("utf-8"))
                return
            try:
                local_llm_ctl = _import_local_llm_ctl()
                cfg = local_llm_ctl.load_routing()
                mac = str(cfg.get("llm_server_mac") or local_llm_ctl.DEFAULT_MAC)
                sent = local_llm_ctl.send_wol(mac)
                self._send(200, "application/json; charset=utf-8", json.dumps({"ok": sent, "mac": mac}).encode("utf-8"))
            except Exception as exc:
                self._send(503, "application/json; charset=utf-8", json.dumps({"ok": False, "error": str(exc)}).encode("utf-8"))
        elif self.path.startswith("/api/mobile/voice") or self.path.startswith("/api/web/voice"):
            if self.path.startswith("/api/mobile/") and not _check_mobile_auth(self.headers):
                self._send(401, "application/json; charset=utf-8", b'{"ok":false,"error":"Unauthorized"}')
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length <= 0 or length > 15 * 1024 * 1024:
                self._send(400, "application/json; charset=utf-8", b'{"ok":false,"error":"Invalid audio size"}')
                return
            audio_bytes = self.rfile.read(length)
            raw_ext = (self.headers.get("X-Audio-Ext", "m4a") or "m4a").strip().lower().lstrip(".")
            ext = raw_ext if raw_ext in _MOBILE_ALLOWED_EXTS else "m4a"
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            want_tts = qs.get("want_tts", ["1"])[0] not in ("0", "false", "no")
            os.makedirs(MOBILE_INBOX_DIR, exist_ok=True)
            ts_name = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            saved_path = os.path.join(MOBILE_INBOX_DIR, f"{ts_name}_mobile_{secrets.token_hex(4)}.{ext}")
            with open(saved_path, "wb") as f:
                f.write(audio_bytes)
            os.chmod(saved_path, 0o600)
            try:
                src_tag = "web" if self.path.startswith("/api/web/") else "mobile"
                res = _run_mobile_turn(audio_path=saved_path, want_tts=want_tts, source=src_tag)
                self._send(200, "application/json; charset=utf-8", json.dumps(res, ensure_ascii=False).encode("utf-8"))
            except Exception as exc:
                self._send(500, "application/json; charset=utf-8", json.dumps({"ok": False, "error": str(exc)}).encode("utf-8"))
        else:
            self._send(404, "text/plain", b"Not Found")


class ReusableTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True


def _mqtt_encode_len(n):
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        if n > 0:
            b |= 0x80
        out.append(b)
        if n == 0:
            break
    return bytes(out)


def _mqtt_publish_batch(host, port, messages):
    """Minimal zero-dependency MQTT 3.1.1 QoS-0 publisher (supports retain)."""
    with socket.create_connection((host, port), timeout=3) as sock:
        cid = b"paperstreet-dashboard-pub"
        var_hdr = b"\x00\x04MQTT\x04\x02\x00\x1e"
        payload = struct.pack("!H", len(cid)) + cid
        sock.sendall(b"\x10" + _mqtt_encode_len(len(var_hdr) + len(payload)) + var_hdr + payload)
        ack = sock.recv(4)
        if len(ack) < 4 or ack[0] != 0x20 or ack[3] != 0:
            return False
        for topic, body, retain in messages:
            tb = topic.encode("utf-8")
            pb = body.encode("utf-8") if isinstance(body, str) else body
            pkt_body = struct.pack("!H", len(tb)) + tb + pb
            hdr = 0x31 if retain else 0x30
            sock.sendall(bytes([hdr]) + _mqtt_encode_len(len(pkt_body)) + pkt_body)
        sock.sendall(b"\xe0\x00")  # DISCONNECT
    return True


def _mqtt_telemetry_loop():
    """Periodically publish paperstreet-ai telemetry to Home Assistant via MQTT Discovery."""
    host = os.environ.get("MQTT_HOST", "mosquitto").strip()
    port = int(os.environ.get("MQTT_PORT", "1883"))
    if not host:
        return
    device = {
        "identifiers": ["paperstreet_ai"],
        "name": "paperstreet-ai",
        "manufacturer": "paperstreet-ai",
        "model": "Self-Hosted AI Assistant",
    }
    state_topic = "paperstreet_ai/telemetry"
    discovery_defs = [
        ("sensor", "token_quota_5h", "Token Quota 5h Remaining", "{{ value_json.token_5h_rem }}", "%", "mdi:gauge"),
        ("sensor", "token_quota_weekly", "Token Quota Weekly Remaining", "{{ value_json.token_wk_rem }}", "%", "mdi:calendar-week"),
        ("sensor", "kb_notes", "KB Notes", "{{ value_json.kb_notes }}", "notes", "mdi:brain"),
        ("sensor", "graph_woven", "Graph Woven", "{{ value_json.graph_woven_pct }}", "%", "mdi:graph-outline"),
        ("binary_sensor", "whatsapp_bridge", "WhatsApp Bridge", "{{ value_json.whatsapp }}", None, "mdi:whatsapp"),
        ("binary_sensor", "event_watcher", "Event Watcher", "{{ value_json.watcher }}", None, "mdi:eye-check"),
    ]
    announced = False
    while True:
        try:
            st = collect_status()
            tk = st.get("tokens") or {}
            fam = tk.get(tk.get("active_family") or "gemini") or {}
            gr = st.get("graph") or {}
            gr_tot = gr.get("total_sources") or 0
            gr_pct = round((gr.get("consolidated_sources", 0) / gr_tot) * 100, 1) if gr_tot else 0.0
            payload = {
                "token_5h_rem": fam.get("five_hour_remaining", 0),
                "token_wk_rem": fam.get("weekly_remaining", 0),
                "kb_notes": gr.get("total_notes", 0),
                "graph_woven_pct": gr_pct,
                "whatsapp": "ON" if (st.get("auth") or {}).get("whatsapp_ro") else "OFF",
                "watcher": "ON" if (st.get("watcher") or {}).get("alive") else "OFF",
            }
            msgs = []
            if not announced:
                for comp, uid, name, tpl, unit, icon in discovery_defs:
                    cfg = {
                        "name": name,
                        "unique_id": f"paperstreet_ai_{uid}",
                        "state_topic": state_topic,
                        "value_template": tpl,
                        "icon": icon,
                        "device": device,
                    }
                    if unit:
                        cfg["unit_of_measurement"] = unit
                    msgs.append((f"homeassistant/{comp}/paperstreet_ai/{uid}/config", json.dumps(cfg), True))
            msgs.append((state_topic, json.dumps(payload), True))
            if _mqtt_publish_batch(host, port, msgs):
                announced = True
        except Exception:
            announced = False
        time.sleep(60)


def main():
    threading.Thread(target=_refresh_status_bg, daemon=True).start()
    threading.Thread(target=_mqtt_telemetry_loop, daemon=True).start()
    print(f"[dashboard] Listening on http://0.0.0.0:{PORT} (read-only)", flush=True)
    with ReusableTCPServer(("0.0.0.0", PORT), Handler) as httpd:
        httpd.serve_forever()


if __name__ == "__main__":
    main()
