"""Zero-dependency Google OAuth2 + Gmail/Drive read helpers for local backfill."""

from __future__ import annotations

import base64
import datetime
import glob
import json
import os
import re
import urllib.parse
import urllib.request

from .wiki import load_json

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def get_access_token() -> str | None:
    """Return a valid Google OAuth2 access token (auto-refreshes & writes UTC expiry)."""
    home = os.path.expanduser("~")
    cred_dir = os.path.join(home, ".google_workspace_mcp", "credentials")
    user_email = os.environ.get("USER_EMAIL", "").strip()
    creds_path = os.path.join(cred_dir, f"{user_email}.json") if user_email else ""
    if not creds_path or not os.path.isfile(creds_path):
        cands = sorted(glob.glob(os.path.join(cred_dir, "*@*.json")))
        creds_path = cands[0] if cands else ""
    if not creds_path or not os.path.isfile(creds_path):
        return None
    try:
        creds = load_json(creds_path)
        token = creds.get("token")
        expiry_str = creds.get("expiry")
        needs_refresh = not token
        if expiry_str and not needs_refresh:
            try:
                exp = datetime.datetime.fromisoformat(str(expiry_str).replace("Z", "+00:00"))
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=datetime.timezone.utc)
                if exp <= datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=90):
                    needs_refresh = True
            except Exception:
                needs_refresh = True
        if needs_refresh and creds.get("refresh_token"):
            payload = urllib.parse.urlencode({
                "client_id": creds["client_id"],
                "client_secret": creds["client_secret"],
                "refresh_token": creds["refresh_token"],
                "grant_type": "refresh_token",
            }).encode("utf-8")
            req = urllib.request.Request(
                creds.get("token_uri", "https://oauth2.googleapis.com/token"),
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                ref = json.loads(resp.read().decode("utf-8"))
            token = ref["access_token"]
            creds["token"] = token
            creds["expiry"] = (
                datetime.datetime.now(datetime.timezone.utc)
                + datetime.timedelta(seconds=int(ref.get("expires_in", 3600)))
            ).isoformat()
            with open(creds_path, "w", encoding="utf-8") as fh:
                json.dump(creds, fh, indent=2)
            os.chmod(creds_path, 0o600)
        return str(token) if token else None
    except Exception:
        return None


def _api_get_json(token: str, url: str, timeout: int = 15) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _decode_b64url(data: str) -> str:
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="ignore")


def _extract_part_text(payload: dict) -> str:
    mime = (payload.get("mimeType") or "").lower()
    body_data = (payload.get("body") or {}).get("data")
    if body_data and mime == "text/plain":
        return _decode_b64url(body_data)
    parts = payload.get("parts") or []
    plain_chunks: list[str] = []
    html_chunks: list[str] = []
    for p in parts:
        pm = (p.get("mimeType") or "").lower()
        if pm == "text/plain" and (p.get("body") or {}).get("data"):
            plain_chunks.append(_decode_b64url(p["body"]["data"]))
        elif pm == "text/html" and (p.get("body") or {}).get("data"):
            html_chunks.append(_TAG_RE.sub(" ", _decode_b64url(p["body"]["data"])))
        elif pm.startswith("multipart/"):
            nested = _extract_part_text(p)
            if nested:
                plain_chunks.append(nested)
    if plain_chunks:
        return "\n".join(plain_chunks)
    if html_chunks:
        return _WS_RE.sub(" ", " ".join(html_chunks)).strip()
    if body_data and mime == "text/html":
        return _WS_RE.sub(" ", _TAG_RE.sub(" ", _decode_b64url(body_data))).strip()
    return ""


def fetch_gmail_thread(token: str, thread_id: str, max_chars: int = 3500) -> dict:
    url = f"https://gmail.googleapis.com/gmail/v1/users/me/threads/{urllib.parse.quote(thread_id)}?format=full"
    data = _api_get_json(token, url)
    msgs = data.get("messages") or []
    if not msgs:
        return {"thread_id": thread_id, "subject": "", "from": "", "date": "", "body": ""}
    first_hdrs = {h.get("name", "").lower(): h.get("value", "") for h in (msgs[0].get("payload") or {}).get("headers", [])}
    chunks: list[str] = []
    for m in msgs[:8]:
        hdrs = {h.get("name", "").lower(): h.get("value", "") for h in (m.get("payload") or {}).get("headers", [])}
        txt = _extract_part_text(m.get("payload") or {}).strip()
        if not txt:
            txt = (m.get("snippet") or "").strip()
        chunks.append(f"[{hdrs.get('date', '')}] {hdrs.get('from', '')}: {txt}")
    full_body = "\n---\n".join(chunks)[:max_chars]
    return {
        "thread_id": thread_id,
        "subject": first_hdrs.get("subject", "(no subject)"),
        "from": first_hdrs.get("from", ""),
        "date": first_hdrs.get("date", ""),
        "body": full_body,
    }


def list_drive_files(token: str, max_files: int = 500) -> list[dict]:
    """List non-folder Drive files with resolved folder paths (zero LLM tokens)."""
    folder_names: dict[str, tuple[str, list[str]]] = {}
    all_items: list[dict] = []
    page_token: str | None = None
    while len(all_items) < max_files:
        params: dict[str, str] = {
            "q": "trashed = false",
            "fields": "nextPageToken,files(id,name,mimeType,parents,modifiedTime)",
            "pageSize": "200",
        }
        if page_token:
            params["pageToken"] = page_token
        url = "https://www.googleapis.com/drive/v3/files?" + urllib.parse.urlencode(params)
        data = _api_get_json(token, url, timeout=20)
        batch = data.get("files") or []
        for it in batch:
            all_items.append(it)
            if it.get("mimeType") == "application/vnd.google-apps.folder":
                folder_names[it["id"]] = (it.get("name") or it["id"], list(it.get("parents") or []))
        page_token = data.get("nextPageToken")
        if not page_token or not batch:
            break

    def _resolve_path(item: dict) -> str:
        parts = [item.get("name") or item["id"]]
        parents = list(item.get("parents") or [])
        seen: set[str] = set()
        while parents and len(parts) < 8:
            pid = parents[0]
            if pid in seen or pid not in folder_names:
                break
            seen.add(pid)
            pname, pparents = folder_names[pid]
            parts.append(pname)
            parents = pparents
        parts.reverse()
        return "/".join(parts)

    out: list[dict] = []
    for it in all_items:
        if it.get("mimeType") == "application/vnd.google-apps.folder":
            continue
        out.append({
            "id": it.get("id", ""),
            "name": it.get("name", ""),
            "mimeType": it.get("mimeType", ""),
            "modifiedTime": it.get("modifiedTime", ""),
            "path": _resolve_path(it),
        })
        if len(out) >= max_files:
            break
    return out


def fetch_drive_file_text(token: str, file_id: str, mime_type: str = "", max_chars: int = 3000) -> str:
    """Fetch readable text from Google Docs/Sheets/text files; returns '' for binary/scanned files."""
    mt = (mime_type or "").lower()
    if not mt:
        try:
            meta = _api_get_json(
                token,
                f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(file_id)}?fields=mimeType",
                timeout=10,
            )
            mt = (meta.get("mimeType") or "").lower()
        except Exception:
            mt = ""
    if mt == "application/vnd.google-apps.document":
        url = f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(file_id)}/export?mimeType=text/plain"
    elif mt == "application/vnd.google-apps.spreadsheet":
        url = f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(file_id)}/export?mimeType=text/csv"
    elif mt.startswith("text/") or mt in ("application/json", "application/xml"):
        url = f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(file_id)}?alt=media"
    else:
        return ""
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read().decode("utf-8", errors="ignore")[:max_chars].strip()
    except Exception:
        return ""
