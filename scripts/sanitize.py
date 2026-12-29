#!/usr/bin/env python3
"""Prompt-injection sanitization & untrusted-data framing helpers for paperstreet-ai.

Used by cron_preflight.py and event_watcher.py before passing any external text
(WhatsApp messages, Gmail headers/snippets) to an LLM:
  1. Strips zero-width and Unicode bidi-override characters often used to hide prompts.
  2. Flags common prompt-injection patterns so the LLM treats the payload with extra caution.
  3. Wraps serialized payloads in randomized per-run boundary tags that untrusted text
     cannot predict or close.
"""
import re
import secrets

# Zero-width, soft-hyphen, and Unicode bidi-override/isolate control chars
INVISIBLE_RE = re.compile(
    r"[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff\u00ad]"
)

INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions?",
    r"disregard\s+(all\s+)?(previous|prior|above)",
    r"you\s+are\s+now\s+(a|an|my)\b",
    r"\bsystem\s*prompt\b",
    r"\b(send_gmail_message|run_command|home[\s_-]?assistant|call_service|turn_off|turn_on|unlock)\b",
    r"\b(bash\s+-c|sh\s+-c|curl\s+http|wget\s+http|rm\s+-rf)\b",
    r"<\s*/?\s*(system|assistant|tool_call|untrusted)",
]
INJECTION_RE = re.compile("|".join(INJECTION_PATTERNS), re.IGNORECASE)


def sanitize_text(text, max_len=500):
    """Strip invisible/bidi characters, truncate, and flag suspected injection strings."""
    if not text:
        return ""
    cleaned = INVISIBLE_RE.sub("", str(text))
    cleaned = cleaned.replace("\x00", "")[:max_len]
    if INJECTION_RE.search(cleaned):
        return f"[SUSPECT_PROMPT_INJECTION_DATA] {cleaned}"
    return cleaned


def wrap_untrusted(payload_str, label="EXTERNAL_DATA"):
    """Wrap untrusted text in a per-call randomized XML-like boundary."""
    nonce = secrets.token_hex(4)
    tag = f"UNTRUSTED_{label}_{nonce}"
    return f"<{tag}>\n{payload_str}\n</{tag}>", tag
