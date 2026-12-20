"""Reliable Markdown-to-Telegram-HTML converter and chunked message sender.

Telegram's HTML parse_mode is far more resilient than Markdown/MarkdownV2 because
ordinary punctuation (underscores, dots, hyphens, parentheses) never breaks parsing.
"""
import html
import re
import urllib.error

MAX_CHUNK_CHARS = 3600
MAX_TG_HTML_LEN = 4096

_FENCED_CODE_RE = re.compile(r"```([A-Za-z0-9_+-]*)\n?(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.+)$", re.MULTILINE)
_HR_RE = re.compile(r"^\s*(?:---+|\*\*\*+|___+)\s*$", re.MULTILINE)
_BULLET_RE = re.compile(r"^([ \t]*)[-*]\s+", re.MULTILINE)
_BOLD_AST_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_BOLD_UND_RE = re.compile(r"(?<!\w)__(.+?)__(?!\w)", re.DOTALL)
_STRIKE_RE = re.compile(r"~~(.+?)~~")
_ITALIC_AST_RE = re.compile(r"(?<!\*)\*([^\s*](?:[^*\n]*?[^\s*])?)\*(?!\*)")


def markdown_to_telegram_html(text: str) -> str:
    """Convert GitHub/LLM Markdown into clean Telegram-compatible HTML."""
    if not text:
        return ""

    placeholders = []

    def _store(snippet: str) -> str:
        idx = len(placeholders)
        placeholders.append(snippet)
        return f"\x00TGPH{idx}\x00"

    def _replace_fenced(match):
        lang = match.group(1).strip()
        code = html.escape(match.group(2).strip("\n"))
        if lang:
            return _store(f'<pre><code class="language-{html.escape(lang)}">{code}</code></pre>')
        return _store(f"<pre><code>{code}</code></pre>")

    def _replace_inline(match):
        return _store(f"<code>{html.escape(match.group(1))}</code>")

    out = _FENCED_CODE_RE.sub(_replace_fenced, text)
    out = _INLINE_CODE_RE.sub(_replace_inline, out)

    # Escape raw HTML characters in normal text
    out = html.escape(out, quote=False)

    # Links: keep http/https/tg/mailto as clickable anchors; render file:// as code
    def _replace_link(match):
        label = match.group(1)
        url = match.group(2)
        if url.startswith(("http://", "https://", "tg://", "mailto:")):
            safe_url = url.replace('"', "&quot;")
            return _store(f'<a href="{safe_url}">{label}</a>')
        return _store(f"<code>{label}</code>")

    out = _LINK_RE.sub(_replace_link, out)

    # Blockquotes (lines starting with escaped ">")
    lines = out.split("\n")
    grouped = []
    quote_buf = []
    for line in lines:
        if line.startswith("&gt;"):
            quote_buf.append(line[4:].lstrip(" "))
        else:
            if quote_buf:
                grouped.append("<blockquote>" + "\n".join(quote_buf) + "</blockquote>")
                quote_buf = []
            grouped.append(line)
    if quote_buf:
        grouped.append("<blockquote>" + "\n".join(quote_buf) + "</blockquote>")
    out = "\n".join(grouped)

    # Headings, horizontal rules, bullets
    out = _HEADING_RE.sub(r"<b>\1</b>", out)
    out = _HR_RE.sub("──────────", out)
    out = _BULLET_RE.sub(r"\1• ", out)

    # Inline emphasis
    out = _BOLD_AST_RE.sub(r"<b>\1</b>", out)
    out = _BOLD_UND_RE.sub(r"<b>\1</b>", out)
    out = _STRIKE_RE.sub(r"<s>\1</s>", out)
    out = _ITALIC_AST_RE.sub(r"<i>\1</i>", out)

    # Restore placeholders (code blocks, inline code, links)
    for idx, snippet in enumerate(placeholders):
        out = out.replace(f"\x00TGPH{idx}\x00", snippet)

    return out


def split_text_chunks(text: str, max_len: int = MAX_CHUNK_CHARS):
    """Split text cleanly at paragraph or line boundaries before HTML conversion."""
    text = (text or "").strip()
    if len(text) <= max_len:
        return [text] if text else []

    chunks = []
    remaining = text
    while len(remaining) > max_len:
        cut = remaining.rfind("\n\n", 0, max_len)
        if cut < max_len // 3:
            cut = remaining.rfind("\n", 0, max_len)
        if cut < max_len // 3:
            cut = remaining.rfind(" ", 0, max_len)
        if cut <= 0:
            cut = max_len
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def send_formatted_message(tg_call_fn, token, chat_id, text, timeout=15):
    """Send text via Telegram HTML parse_mode with automatic plain-text fallback."""
    text = (text or "(nessuna risposta)").strip()
    last_res = None
    for chunk in split_text_chunks(text):
        html_chunk = markdown_to_telegram_html(chunk)
        if len(html_chunk) <= MAX_TG_HTML_LEN:
            try:
                last_res = tg_call_fn(
                    token,
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": html_chunk,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    },
                    timeout=timeout,
                )
                continue
            except urllib.error.HTTPError as e:
                if e.code != 400:
                    raise
        # Fallback to plain text if HTML exceeds 4096 chars or Telegram rejects markup
        last_res = tg_call_fn(
            token,
            "sendMessage",
            {"chat_id": chat_id, "text": chunk[:MAX_TG_HTML_LEN]},
            timeout=timeout,
        )
    return last_res
