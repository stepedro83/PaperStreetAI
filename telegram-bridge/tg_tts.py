"""Gemini TTS -> OGG/Opus voice message generator & sender for Telegram Bridge (stdlib + ffmpeg)."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.request
import uuid

GEMINI_TTS_MODEL = os.environ.get("GEMINI_TTS_MODEL", "gemini-3.8-flash-lite-tts").strip()
GEMINI_VOICE_NAME = os.environ.get("GEMINI_VOICE_NAME", "Aoede").strip()
MAX_TTS_CHARS = int(os.environ.get("TELEGRAM_TTS_MAX_CHARS", "1500"))


def strip_markdown_for_tts(text: str) -> str:
    """Clean Markdown / URLs / code blocks into natural spoken Italian text."""
    # Drop fenced code blocks
    s = re.sub(r"```[\s\S]*?```", " (codice omesso) ", text)
    # Replace markdown links [label](url) -> label
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    # Remove bare URLs
    s = re.sub(r"https?://\S+", "", s)
    # Remove file:// paths
    s = re.sub(r"file://\S+", "", s)
    # Remove markdown formatting chars
    s = re.sub(r"[*_`#>~|]", "", s)
    # Collapse bullets / newlines into natural pauses
    s = re.sub(r"^\s*[-•]\s+", "", s, flags=re.M)
    s = re.sub(r"\n{2,}", ". ", s)
    s = re.sub(r"\n", ", ", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    if len(s) > MAX_TTS_CHARS:
        cut = s[:MAX_TTS_CHARS].rsplit(".", 1)[0]
        s = (cut if len(cut) > 200 else s[:MAX_TTS_CHARS]).strip() + "."
    return s


def synthesize_gemini_tts_ogg(text: str, api_key: str) -> str:
    """Synthesize speech via Gemini TTS REST API and transcode PCM16 24kHz -> OGG/Opus temp file.

    Returns the path to the generated .ogg file (caller must delete it).
    """
    spoken = strip_markdown_for_tts(text)
    if not spoken:
        raise ValueError("Empty text after markdown cleanup")

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_TTS_MODEL}:generateContent?key={api_key}"
    )
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": spoken}
                ]
            }
        ],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {"voiceName": GEMINI_VOICE_NAME}
                }
            },
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    pcm_b64 = None
    mime_type = "audio/L16;codec=pcm;rate=24000"
    for cand in data.get("candidates", []):
        for part in (cand.get("content") or {}).get("parts", []):
            inline = part.get("inlineData") or {}
            if inline.get("data"):
                pcm_b64 = inline["data"]
                mime_type = inline.get("mimeType") or mime_type
                break
        if pcm_b64:
            break

    if not pcm_b64:
        raise RuntimeError(f"No audio returned by Gemini TTS: {str(data)[:300]}")

    rate_match = re.search(r"rate=(\d+)", mime_type)
    sample_rate = rate_match.group(1) if rate_match else "24000"
    pcm_bytes = base64.b64decode(pcm_b64)

    fd, ogg_path = tempfile.mkstemp(prefix="paperstreet-tts-", suffix=".ogg")
    os.close(fd)

    proc = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            sample_rate,
            "-ac",
            "1",
            "-i",
            "pipe:0",
            "-c:a",
            "libopus",
            "-b:a",
            "32k",
            "-vbr",
            "on",
            ogg_path,
        ],
        input=pcm_bytes,
        capture_output=True,
        timeout=30,
    )
    if proc.returncode != 0:
        try:
            os.remove(ogg_path)
        except OSError:
            pass
        raise RuntimeError(f"ffmpeg opus transcode failed: {proc.stderr.decode('utf-8', 'ignore')[:200]}")

    return ogg_path


def send_telegram_voice(token: str, chat_id: int, ogg_path: str) -> dict:
    """Upload an OGG/Opus file to Telegram via sendVoice (multipart/form-data)."""
    boundary = f"----PaperStreetVoice{uuid.uuid4().hex}"
    body = bytearray()

    def add_field(name: str, value: str) -> None:
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        body.extend(f"{value}\r\n".encode())

    add_field("chat_id", str(chat_id))
    with open(ogg_path, "rb") as fh:
        file_bytes = fh.read()
    body.extend(f"--{boundary}\r\n".encode())
    body.extend(b'Content-Disposition: form-data; name="voice"; filename="reply.ogg"\r\n')
    body.extend(b"Content-Type: audio/ogg\r\n\r\n")
    body.extend(file_bytes)
    body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode())

    url = f"https://api.telegram.org/bot{token}/sendVoice"
    req = urllib.request.Request(
        url,
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def transcribe_audio_gemini(audio_path: str, api_key: str | None = None) -> str:
    """Transcribe a voice note using Gemini REST API (returns '' on failure)."""
    key = (api_key if api_key is not None else os.environ.get("GEMINI_API_KEY", "")).strip()
    if not key or not audio_path or not os.path.isfile(audio_path):
        return ""
    ext = os.path.splitext(audio_path)[1].lower().lstrip(".")
    mime_map = {
        "wav": "audio/wav",
        "m4a": "audio/mp4",
        "ogg": "audio/ogg",
        "oga": "audio/ogg",
        "mp3": "audio/mpeg",
        "webm": "audio/webm",
    }
    mime = mime_map.get(ext, "audio/ogg")
    primary = os.environ.get("GEMINI_STT_MODEL", "gemini-3.5-transcribe").strip() or "gemini-3.5-transcribe"
    candidates = [primary, "gemini-3.5-flash-lite"]
    seen = set()
    models_to_try = []
    for m in candidates:
        mp = m if m.startswith("models/") else f"models/{m}"
        if mp not in seen:
            seen.add(mp)
            models_to_try.append(mp)
    try:
        with open(audio_path, "rb") as f:
            raw_bytes = f.read()
        if len(raw_bytes) < 256:
            return ""
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        payload = json.dumps({
            "contents": [{
                "parts": [
                    {
                        "text": (
                            "Transcribe this voice message verbatim in its original language. "
                            "Return ONLY the transcript text, nothing else."
                        )
                    },
                    {"inline_data": {"mime_type": mime, "data": b64}},
                ]
            }]
        }).encode("utf-8")
        for model_path in models_to_try:
            url = f"https://generativelanguage.googleapis.com/v1beta/{model_path}:generateContent?key={key}"
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                cands = data.get("candidates") or []
                if not cands:
                    return ""
                parts = ((cands[0].get("content") or {}).get("parts")) or []
                return " ".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
            except Exception as exc:
                print(f"[tg_tts] voice STT error ({model_path}): {type(exc).__name__}", flush=True)
                continue
        return ""
    except Exception as exc:
        print(f"[tg_tts] voice STT read error: {type(exc).__name__}", flush=True)
        return ""
