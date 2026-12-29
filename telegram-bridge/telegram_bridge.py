#!/usr/bin/env python3
"""Bidirectional Telegram <-> Antigravity CLI (agy) local bridge for paperstreet-ai.

Features:
- Strict whitelist on `allowed_chat_id` in config.json (auto-rendered from .env).
- Outbound Telegram long-polling (no inbound ports).
- Continuous `typing...` chat action while Antigravity is thinking (refreshed every 4s).
- Incoming attachments (photos, documents/PDFs, voice, audio, video) downloaded to
  inbox/ (chmod 600) and passed to Antigravity.
- Outgoing attachments: any line `[[SEND_FILE:/abs/path/to/file]]` in Antigravity's
  reply is automatically uploaded to Telegram (sendPhoto / sendDocument).
- Proactive cron context handoff via state.json (`pending_context`).
"""
import datetime
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

from tg_tts import send_telegram_voice, synthesize_gemini_tts_ogg, transcribe_audio_gemini

CONFIG_DIR = os.environ.get("TELEGRAM_CONFIG_DIR", os.path.expanduser("~/.config/paperstreet-telegram"))
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
STATE_PATH = os.path.join(CONFIG_DIR, "state.json")
PENDING_CTX_PATH = os.path.join(CONFIG_DIR, "pending_context.json")
INBOX_DIR = os.path.join(CONFIG_DIR, "inbox")
AGY_BIN = os.environ.get("AGY_BIN", os.path.expanduser("~/.local/bin/agy"))
WORKSPACE_DIR = os.path.expanduser("~")
MAX_TG_LEN = 4000
PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
SEND_FILE_RE = re.compile(r"\[\[SEND_FILE:([^\]]+)\]\]")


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


def tg_call(token, method, payload=None, timeout=35):
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def tg_upload_file(token, chat_id, file_path, caption=None, timeout=60):
    file_path = os.path.expanduser(file_path.strip())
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


def download_tg_attachment(token, msg):
    """Download incoming photo/document/voice/audio/video to INBOX_DIR. Returns local path or None."""
    os.makedirs(INBOX_DIR, exist_ok=True)
    os.chmod(INBOX_DIR, 0o700)

    file_id = None
    orig_name = None

    if msg.get("document"):
        doc = msg["document"]
        file_id = doc.get("file_id")
        orig_name = doc.get("file_name") or "document.bin"
    elif msg.get("photo"):
        # Highest resolution photo is last
        photo = msg["photo"][-1]
        file_id = photo.get("file_id")
        orig_name = "photo.jpg"
    elif msg.get("voice"):
        voice = msg["voice"]
        file_id = voice.get("file_id")
        orig_name = "voice.ogg"
    elif msg.get("audio"):
        audio = msg["audio"]
        file_id = audio.get("file_id")
        orig_name = audio.get("file_name") or "audio.mp3"
    elif msg.get("video"):
        video = msg["video"]
        file_id = video.get("file_id")
        orig_name = video.get("file_name") or "video.mp4"

    if not file_id:
        return None

    info = tg_call(token, "getFile", {"file_id": file_id}, timeout=20)
    remote_path = (info.get("result") or {}).get("file_path")
    if not remote_path:
        return None

    # Preserve extension from Telegram remote_path if orig_name lacks one
    if "." not in orig_name and "." in remote_path:
        orig_name += "." + remote_path.rsplit(".", 1)[-1]

    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(orig_name))
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    local_path = os.path.join(INBOX_DIR, f"{ts}_{safe_name}")

    download_url = f"https://api.telegram.org/file/bot{token}/{remote_path}"
    with urllib.request.urlopen(download_url, timeout=60) as resp:
        data = resp.read()
    with open(local_path, "wb") as f:
        f.write(data)
    os.chmod(local_path, 0o600)
    return local_path


sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tg_format import send_formatted_message


def send_message(token, chat_id, text):
    send_formatted_message(tg_call, token, chat_id, text, timeout=15)


def start_typing_loop(token, chat_id):
    """Continuously sends Telegram 'typing' action every 4s until stop_event is set."""
    stop_event = threading.Event()

    def _loop():
        while not stop_event.is_set():
            try:
                tg_call(token, "sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=10)
            except Exception:
                pass
            stop_event.wait(4.0)

    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    return stop_event


def select_realtime_model(default_model):
    """Use quota_check.py to auto-failover to AGY_FALLBACK_MODEL when primary family is at 0%."""
    scripts_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        from quota_check import pick_realtime_model
        chosen, why = pick_realtime_model(primary=default_model)
        if chosen != default_model:
            print(f"[telegram_bridge] Model failover: {default_model} -> {chosen} ({why})", flush=True)
        return chosen
    except Exception:
        return default_model


def run_agy(prompt, conversation_id=None, model=None, _retried_fallback=False):
    active_runner = os.environ.get("LLM_RUNNER", "agy").strip().lower()
    if active_runner and active_runner != "agy":
        scripts_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import llm_runner
        res = llm_runner.run_llm(
            prompt,
            runner=active_runner,
            model=model or os.environ.get("LLM_MODEL") or None,
            timeout=330,
            conversation_id=conversation_id,
            cwd=WORKSPACE_DIR,
        )
        if res.get("ok"):
            return res.get("text") or "(empty response)", res.get("conversation_id") or conversation_id
        return f"⚠️ Errore {res.get('runner', active_runner)}: {res.get('error') or 'unknown error'}", conversation_id

    active_model = model if _retried_fallback else select_realtime_model(model)
    cmd = [
        AGY_BIN,
        "--mode", "auto",
        "--dangerously-skip-permissions",
        "--settings", json.dumps({"permissions": {"allow": ["mcp(*)"]}}),
        "--output-format", "json",
        "--print-timeout", "300s",
    ]
    if conversation_id:
        cmd.extend(["--conversation", conversation_id])
    if active_model:
        cmd.extend(["--model", active_model])
    cmd.extend(["--print", prompt])

    env = os.environ.copy()
    env["PATH"] = f"{os.path.expanduser('~/.local/bin')}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:{env.get('PATH', '')}"

    proc = subprocess.run(
        cmd,
        cwd=WORKSPACE_DIR,
        capture_output=True,
        text=True,
        timeout=330,
        env=env,
    )
    raw = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()

    new_conv_id = conversation_id
    reply_text = raw

    if raw:
        for candidate in (raw, raw.splitlines()[-1]):
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    err_msg = str(parsed.get("error") or "")
                    # Auto-recover if a saved conversation_id no longer exists (e.g. after migration/cleanup)
                    if (
                        conversation_id
                        and parsed.get("status") == "ERROR"
                        and "not found" in err_msg.lower()
                        and "conversation" in err_msg.lower()
                    ):
                        print(f"[telegram_bridge] Stale conversation_id {conversation_id} not found; starting fresh.", flush=True)
                        return run_agy(prompt, conversation_id=None, model=model)
                    new_conv_id = (
                        parsed.get("conversation_id")
                        or parsed.get("conversationId")
                        or parsed.get("session_id")
                        or new_conv_id
                    )
                    denied = parsed.get("denied_actions") or []
                    reply_text = (
                        parsed.get("result")
                        or parsed.get("response")
                        or parsed.get("text")
                        or parsed.get("content")
                        or (f"⚠️ Azione negata: {', '.join(str(d.get('display_name') or d.get('action')) for d in denied)}" if denied else "")
                        or (f"⚠️ {err_msg}" if err_msg else "(nessuna risposta testuale)")
                    )
                    break
            except json.JSONDecodeError:
                continue

    if proc.returncode != 0 and not reply_text:
        reply_text = f"⚠️ Errore agy (exit {proc.returncode}):\n{err[:1500]}"
    elif not reply_text and err:
        reply_text = f"⚠️ Output vuoto. Stderr:\n{err[:1500]}"

    return reply_text, new_conv_id


def _handle_send_confirm_callback(token, allowed_chat_id, cb, confirm_secret):
    cb_id = cb.get("id")
    cb_from = (cb.get("from") or {}).get("id")
    cb_msg = cb.get("message") or {}
    cb_chat_id = (cb_msg.get("chat") or {}).get("id")
    cb_msg_id = cb_msg.get("message_id")
    cb_data = (cb.get("data") or "").strip()

    def _answer(txt):
        try:
            tg_call(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": txt[:190]}, timeout=10)
        except Exception:
            pass

    def _edit(txt):
        if cb_chat_id and cb_msg_id:
            try:
                tg_call(
                    token,
                    "editMessageText",
                    {"chat_id": cb_chat_id, "message_id": cb_msg_id, "text": txt[:3900], "reply_markup": {"inline_keyboard": []}},
                    timeout=10,
                )
            except Exception:
                pass

    if cb_chat_id != allowed_chat_id or cb_from != allowed_chat_id:
        _answer("Non autorizzato")
        return

    scripts_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import send_confirm

    if cb_data.startswith("cancel_send:"):
        req_id = cb_data.split(":", 1)[1].strip()
        send_confirm.consume_pending_send(req_id)
        _answer("Invio annullato")
        _edit("❌ Invio annullato.")
        return

    if not cb_data.startswith("confirm_send:"):
        _answer("Azione non riconosciuta")
        return

    req_id = cb_data.split(":", 1)[1].strip()
    pending, status = send_confirm.consume_pending_send(req_id)
    if status == "expired":
        _answer("Richiesta scaduta")
        _edit("⌛ Richiesta scaduta. Chiedi di nuovo se vuoi inviare.")
        return
    if status != "ok" or not pending:
        _answer("Richiesta già usata o non trovata")
        _edit("⚠️ Richiesta già gestita o non trovata.")
        return

    if not confirm_secret:
        _answer("Errore configurazione")
        _edit("⚠️ SEND_CONFIRM_SECRET non configurato su telegram-bridge.")
        return

    channel = pending.get("channel")
    recipient = str(pending.get("recipient") or "")
    label = str(pending.get("recipient_label") or "")
    message = str(pending.get("message") or "")
    reply_to = pending.get("reply_to")
    display = f"{label} ({recipient})" if label and label != recipient else recipient
    chan_label = "Telegram DM" if channel == "telegram" else "WhatsApp"

    try:
        tok = send_confirm.make_confirm_token(confirm_secret, channel, recipient, message)
        if channel == "telegram":
            base_url = os.environ.get("TG_USER_BRIDGE_URL", "http://telegram-user-bridge:8085").rstrip("/")
            url = f"{base_url}/api/send"
            payload = {"recipient": recipient, "message": message, "confirm_token": tok}
            if reply_to:
                payload["reply_to"] = int(reply_to)
        elif channel == "whatsapp":
            wa_base = os.environ.get("WA_API_URL", "http://whatsapp-bridge:8080/api").rstrip("/")
            url = f"{wa_base}/send"
            payload = {"recipient": recipient, "message": message, "confirm_token": tok}
        else:
            raise ValueError(f"Unsupported channel: {channel}")

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        ok = bool(res.get("ok") or res.get("success"))
        if ok:
            preview = message if len(message) <= 600 else message[:600] + "…"
            _answer("✅ Inviato!")
            _edit(f"✅ Inviato su {chan_label} a {display}:\n{preview}")
        else:
            err = res.get("error") or res.get("message") or str(res)
            _answer("⚠️ Errore invio")
            _edit(f"⚠️ Errore invio su {chan_label} a {display}: {err}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore")[:300]
        _answer(f"Errore HTTP {exc.code}")
        _edit(f"⚠️ Errore invio su {chan_label} a {display}: HTTP {exc.code} {body}")
    except Exception as exc:
        _answer("⚠️ Errore invio")
        _edit(f"⚠️ Errore invio su {chan_label} a {display}: {exc}")


def main():
    # Pop HMAC signing secret immediately so NO LLM/agy subprocess can ever read it via os.environ
    confirm_secret = os.environ.pop("SEND_CONFIRM_SECRET", "").strip()
    cfg = load_json(CONFIG_PATH, {})
    token = cfg.get("bot_token")
    allowed_chat_id = cfg.get("allowed_chat_id")
    model = cfg.get("model")

    if not token or not allowed_chat_id:
        print("ERROR: bot_token and allowed_chat_id must be set in config.json", file=sys.stderr)
        sys.exit(1)

    state = load_json(STATE_PATH, {"offset": 0, "conversation_id": None})
    print(f"[telegram_bridge] Listening (allowed_chat_id={allowed_chat_id}, confirm_1tap={bool(confirm_secret)})...", flush=True)
    try:
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        send_message(
            token,
            allowed_chat_id,
            f"🟢 Antigravity Telegram Bridge started ({ts})\nAttachments + typing enabled.",
        )
    except Exception as e:
        print(f"[telegram_bridge] Startup notify failed: {e}", file=sys.stderr, flush=True)

    while True:
        try:
            res = tg_call(
                token,
                "getUpdates",
                {"offset": state.get("offset", 0), "timeout": 25, "allowed_updates": ["message", "callback_query"]},
                timeout=35,
            )
            for update in res.get("result", []):
                state["offset"] = update["update_id"] + 1
                save_json(STATE_PATH, state)

                cb = update.get("callback_query")
                if cb:
                    _handle_send_confirm_callback(token, allowed_chat_id, cb, confirm_secret)
                    continue

                msg = update.get("message") or {}
                chat = msg.get("chat") or {}
                chat_id = chat.get("id")
                text = (msg.get("text") or msg.get("caption") or "").strip()

                if chat_id != allowed_chat_id:
                    print(f"[telegram_bridge] Ignored unauthorized chat_id={chat_id}", flush=True)
                    continue

                if text.lower() in ("/start", "/help"):
                    send_message(
                        token,
                        chat_id,
                        "👋 Hi! Send messages or photos/PDFs/voice notes to Antigravity.\n"
                        "Commands:\n"
                        "• /new — start a fresh conversation\n"
                        "• /status — bridge & active conversation status\n"
                        "• /voice [auto|on|off] — Gemini TTS voice replies (auto = reply with voice when you send a voice note)",
                    )
                    continue

                if text.lower() == "/new":
                    state["conversation_id"] = None
                    save_json(STATE_PATH, state)
                    try:
                        from shared_chat import reset_shared_conversation
                        reset_shared_conversation()
                    except Exception:
                        pass
                    send_message(token, chat_id, "🆕 Conversation reset (synced across Telegram, Web & Android). Your next message will start a new chat.")
                    continue

                if text.lower().startswith("/voice"):
                    parts_cmd = text.lower().split()
                    cur_mode = state.get("voice_mode", "auto")
                    if len(parts_cmd) == 1:
                        send_message(
                            token,
                            chat_id,
                            f"🎙️ Voice reply mode: **{cur_mode}**\n"
                            "Use `/voice auto` (voice in → voice out), `/voice on` (always voice), or `/voice off` (text only).",
                        )
                    elif parts_cmd[1] in ("auto", "on", "off"):
                        state["voice_mode"] = parts_cmd[1]
                        save_json(STATE_PATH, state)
                        send_message(token, chat_id, f"🎙️ Voice reply mode set to: **{parts_cmd[1]}**")
                    else:
                        send_message(token, chat_id, "Usage: `/voice auto` | `/voice on` | `/voice off`")
                    continue

                if text.lower() == "/status":
                    cid = state.get("conversation_id") or "(none active)"
                    vmode = state.get("voice_mode", "auto")
                    tts_ok = "enabled" if os.environ.get("GEMINI_API_KEY") else "missing GEMINI_API_KEY"
                    send_message(
                        token,
                        chat_id,
                        f"✅ Bridge active (attachments + typing + Gemini TTS {tts_ok})\n"
                        f"Voice mode: {vmode}\n"
                        f"Workspace: {WORKSPACE_DIR}\nConversation: {cid}",
                    )
                    continue

                # Download incoming attachment if present
                attachment_path = None
                is_voice_in = bool(msg.get("voice") or msg.get("audio"))
                has_media = any(msg.get(k) for k in ("document", "photo", "voice", "audio", "video"))
                if has_media:
                    try:
                        attachment_path = download_tg_attachment(token, msg)
                    except Exception as e:
                        send_message(token, chat_id, f"⚠️ Impossibile scaricare l'allegato: {e}")
                        continue

                if not text and not attachment_path:
                    send_message(token, chat_id, "Tipo di messaggio non supportato.")
                    continue

                # Build prompt with proactive context (dedicated file, zero race with state.json)
                pending_ctx = load_json(PENDING_CTX_PATH, [])
                if not isinstance(pending_ctx, list):
                    pending_ctx = []
                consumed_ctx_ids = {item.get("id") for item in pending_ctx if isinstance(item, dict) and item.get("id")}
                vpn_ui_url = os.environ.get("VPN_PUBLIC_URL", "http://localhost:8088").rstrip("/")
                parts = [
                    "[Canale: Telegram. "
                    "1) Per cercare nella knowledge-wiki usa prima il RAG locale: `python3 /home/paperstreet/app/scripts/wiki_rag.py --search \"<query>\" --top 6`. "
                    "2) Se l'utente chiede di ricevere un file/foto/PDF su Telegram, includi una riga `[[SEND_FILE:/percorso/assoluto/del/file]]`. "
                    "3) Per leggere visivamente immagini/PDF scansionati e ascoltare vocali: WhatsApp MCP `download_media` + `read_file`; "
                    "Drive `python3 /home/paperstreet/app/scripts/fetch_media.py drive <file_id>` + `read_file`; "
                    "Gmail `python3 /home/paperstreet/app/scripts/fetch_media.py gmail <message_id>` + `read_file`. "
                    "Per gli AUDIO/VOCALI (WhatsApp o Telegram), ascolta direttamente il file con `read_file` e includi sempre oltre al contenuto anche una breve **sentiment & context analysis vocale** (tono/emozione/prosodia, stanchezza/ironia/calore, ambiente/rumore di fondo). "
                    "4) Google Calendar: quando emerge un appuntamento/impegno confermato con data/ora, controlla con `get_events` e aggiungilo con `manage_event` senza duplicati. "
                    f"5) Browser Brave (login/2FA/CAPTCHA): se una sessione browser richiede login manuale, 2FA o CAPTCHA, FERMATI e invia all'utente il link diretto via VPN alla UI del browser: {vpn_ui_url}/#browser. "
                    "6) Torrent / Download (su richiesta dell'utente): usa `python3 /home/paperstreet/app/scripts/torrent_ctl.py add \"<magnet_o_url>\"` (oppure `list`, `pause <id>`, `resume <id>`, `remove <id>`). "
                    "7) Telefonate in uscita (anche verso terzi es. ristoranti/prenotazioni, su richiesta esplicita dell'utente): usa `python3 /home/paperstreet/app/scripts/voice_call.py --to \"+<E164>\" --purpose \"<obiettivo_chiaro>\"`. "
                    "8) Libreria Multimediale `*arr` (Radarr/Sonarr/Lidarr/Prowlarr — MAI usare localhost:7878 o hostname esterni): usa `python3 /home/paperstreet/app/scripts/media_ctl.py` (`status`, `queue`, `search-movie \"<q>\"`, `add-movie <tmdb_id> --search`, `search-series \"<q>\"`, `add-series <tvdb_id> --search`, `search-music \"<q>\"`, `add-artist <foreign_id> --root /data/music --search`). "
                    "9) Libreria Frigate volti/targhe/animali: usa `python3 /home/paperstreet/app/scripts/vision_library.py` (`list`, `sync-frigate-faces`, `add-face`, `add-plate`, `add-pet`).]"
                ]
                if pending_ctx:
                    ctx_lines = "\n".join(
                        f"- [{item.get('sent_at', '')}] {item.get('text', '')}"
                        for item in pending_ctx
                    )
                    parts.append(
                        f"[Contesto ultimi avvisi proattivi inviati su Telegram (l'utente potrebbe rispondere direttamente a uno di questi):\n{ctx_lines}\n]"
                    )

                voice_transcript = ""
                if is_voice_in and attachment_path:
                    voice_transcript = transcribe_audio_gemini(attachment_path)
                    if voice_transcript:
                        print(f"[telegram_bridge] Voice STT ok ({len(voice_transcript)}c)", flush=True)

                if attachment_path:
                    parts.append(f"[Allegato inviato dall'utente su Telegram, salvato in: {attachment_path}]")

                if voice_transcript:
                    parts.append(f"[Trascrizione automatica del messaggio vocale Telegram]:\n{voice_transcript}")

                if text:
                    parts.append(f"Messaggio dell'utente:\n{text}")
                elif voice_transcript:
                    parts.append("Rispondi al messaggio vocale trascritto sopra.")
                else:
                    parts.append("Analizza l'allegato inviato e dimmi come posso aiutarti.")

                prompt_to_send = "\n\n".join(parts)

                print(f"[telegram_bridge] Incoming msg (text={len(text)}c, file={bool(attachment_path)}, ctx={len(pending_ctx)})...", flush=True)
                stop_typing = start_typing_loop(token, chat_id)
                try:
                    shared_cid = None
                    try:
                        from shared_chat import get_shared_conversation_id, append_shared_turn
                        shared_cid = get_shared_conversation_id()
                    except Exception:
                        append_shared_turn = None
                    active_cid = shared_cid or state.get("conversation_id")
                    reply, new_cid = run_agy(prompt_to_send, active_cid, model=model)
                    if new_cid:
                        state["conversation_id"] = new_cid
                        save_json(STATE_PATH, state)
                    if append_shared_turn is not None:
                        try:
                            disp_u = text or (
                                f"🎤 {voice_transcript}"
                                if voice_transcript
                                else ("[Voice message]" if is_voice_in else "[Attachment]")
                            )
                            clean_for_hist = SEND_FILE_RE.sub("", reply).strip()
                            append_shared_turn(disp_u, clean_for_hist, new_cid, source="telegram")
                        except Exception as se:
                            print(f"[telegram_bridge] shared_chat sync warn: {se}", file=sys.stderr, flush=True)
                    if pending_ctx:
                        # Remove only consumed items so any new alert arriving during run_agy is preserved
                        remaining = load_json(PENDING_CTX_PATH, [])
                        if isinstance(remaining, list):
                            remaining = [
                                item for item in remaining
                                if isinstance(item, dict) and item.get("id") and item.get("id") not in consumed_ctx_ids
                            ]
                            save_json(PENDING_CTX_PATH, remaining)

                    # Extract any [[SEND_FILE:...]] directives and send them as Telegram attachments
                    files_to_send = SEND_FILE_RE.findall(reply)
                    clean_reply = SEND_FILE_RE.sub("", reply).strip()

                    if clean_reply:
                        voice_mode = state.get("voice_mode", "auto")
                        gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
                        should_voice = bool(gemini_key) and (
                            voice_mode == "on" or (voice_mode == "auto" and is_voice_in)
                        )
                        if should_voice:
                            ogg_path = None
                            try:
                                tg_call(token, "sendChatAction", {"chat_id": chat_id, "action": "record_voice"}, timeout=5)
                                ogg_path = synthesize_gemini_tts_ogg(clean_reply, gemini_key)
                                send_telegram_voice(token, chat_id, ogg_path)
                            except Exception as ve:
                                print(f"[telegram_bridge] Gemini TTS voice reply failed: {ve}", file=sys.stderr, flush=True)
                            finally:
                                if ogg_path and os.path.exists(ogg_path):
                                    try:
                                        os.remove(ogg_path)
                                    except OSError:
                                        pass
                        send_message(token, chat_id, clean_reply)

                    for fpath in files_to_send:
                        try:
                            tg_upload_file(token, chat_id, fpath)
                        except Exception as fe:
                            send_message(token, chat_id, f"⚠️ Impossibile inviare il file {fpath}: {fe}")
                    if not clean_reply and not files_to_send:
                        send_message(token, chat_id, "(nessuna risposta)")
                except subprocess.TimeoutExpired:
                    send_message(token, chat_id, "⏱️ Timeout (5 min): la richiesta sta impiegando troppo tempo.")
                except Exception as e:
                    send_message(token, chat_id, f"⚠️ Errore interno bridge: {e}")
                finally:
                    stop_typing.set()

        except (urllib.error.URLError, TimeoutError) as e:
            print(f"[telegram_bridge] Network error: {e}; retrying in 5s...", file=sys.stderr, flush=True)
            time.sleep(5)
        except KeyboardInterrupt:
            print("[telegram_bridge] Stopped.", flush=True)
            break
        except Exception as e:
            print(f"[telegram_bridge] Unexpected error: {e}; retrying in 5s...", file=sys.stderr, flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
