#!/usr/bin/env python3
"""Download visual/scanned media (images, scanned PDFs, attachments) from Google Drive
or Gmail to /tmp/paperstreet-media/ so Antigravity CLI (`read_file`) can inspect them visually.

Zero external pip dependencies (stdlib only + optional `pdftoppm` from poppler-utils).

Usage:
  fetch_media.py drive <file_id> [--max-pages 6]
  fetch_media.py gmail <message_id> [--max-pages 6]
"""
import argparse
import base64
import datetime
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~")
MEDIA_DIR = "/tmp/paperstreet-media"
MAX_BYTES = 25 * 1024 * 1024  # 25 MB safety limit
GOOGLE_EXPORT_MIME = {
    "application/vnd.google-apps.document": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.presentation": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.spreadsheet": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.drawing": ("image/png", ".png"),
}


def find_creds_path():
    user_email = os.environ.get("USER_EMAIL", "").strip()
    base = os.path.join(HOME, ".google_workspace_mcp", "credentials")
    if user_email:
        p = os.path.join(base, f"{user_email}.json")
        if os.path.isfile(p):
            return p
    matches = sorted(glob.glob(os.path.join(base, "*.json")))
    return matches[0] if matches else None


def get_access_token():
    creds_path = find_creds_path()
    if not creds_path:
        raise RuntimeError("No Google OAuth credentials found in ~/.google_workspace_mcp/credentials/")
    with open(creds_path, "r", encoding="utf-8") as f:
        creds = json.load(f)

    token = creds.get("token")
    expiry_str = creds.get("expiry")
    needs_refresh = not token
    if expiry_str and not needs_refresh:
        try:
            exp = datetime.datetime.fromisoformat(expiry_str.replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=datetime.timezone.utc)
            if exp <= datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=90):
                needs_refresh = True
        except ValueError:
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
        with urllib.request.urlopen(req, timeout=20) as resp:
            refreshed = json.loads(resp.read().decode("utf-8"))
        token = refreshed["access_token"]
        expires_in = int(refreshed.get("expires_in", 3600))
        creds["token"] = token
        creds["expiry"] = (
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=expires_in)
        ).isoformat()
        with open(creds_path, "w", encoding="utf-8") as f:
            json.dump(creds, f, indent=2)
        os.chmod(creds_path, 0o600)
    return token


def api_get_bytes(token, url, timeout=45):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise RuntimeError(f"File exceeds {MAX_BYTES // (1024 * 1024)} MB limit")
        return data


def safe_filename(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(name or "file"))[:100]


def render_pdf_pages(pdf_path, prefix, max_pages=6):
    if not shutil.which("pdftoppm"):
        return []
    out_prefix = os.path.join(MEDIA_DIR, f"{prefix}_page")
    # Clean any stale renders for this prefix
    for old in glob.glob(f"{out_prefix}-*.png"):
        try:
            os.remove(old)
        except OSError:
            pass
    try:
        subprocess.run(
            ["pdftoppm", "-png", "-r", "150", "-f", "1", "-l", str(max_pages), pdf_path, out_prefix],
            check=True,
            capture_output=True,
            timeout=60,
        )
    except Exception:
        return []
    pages = sorted(glob.glob(f"{out_prefix}-*.png"))
    for p in pages:
        os.chmod(p, 0o600)
    return pages


def fetch_drive(file_id, max_pages=6):
    os.makedirs(MEDIA_DIR, exist_ok=True)
    os.chmod(MEDIA_DIR, 0o700)
    token = get_access_token()

    meta_url = f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(file_id)}?fields=id,name,mimeType,size"
    meta = json.loads(api_get_bytes(token, meta_url, timeout=20).decode("utf-8"))
    mime = meta.get("mimeType", "")
    name = meta.get("name", file_id)

    if mime in GOOGLE_EXPORT_MIME:
        exp_mime, ext = GOOGLE_EXPORT_MIME[mime]
        dl_url = f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(file_id)}/export?mimeType={urllib.parse.quote(exp_mime)}"
        data = api_get_bytes(token, dl_url)
        fname = safe_filename(name)
        if not fname.lower().endswith(ext):
            fname += ext
        mime = exp_mime
    else:
        dl_url = f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(file_id)}?alt=media"
        data = api_get_bytes(token, dl_url)
        fname = safe_filename(name)

    out_path = os.path.join(MEDIA_DIR, f"drive_{file_id[:16]}_{fname}")
    with open(out_path, "wb") as f:
        f.write(data)
    os.chmod(out_path, 0o600)

    pages = []
    if mime == "application/pdf" or out_path.lower().endswith(".pdf"):
        pages = render_pdf_pages(out_path, f"drive_{file_id[:16]}", max_pages=max_pages)

    return {
        "source": "drive",
        "file_id": file_id,
        "name": name,
        "mime": mime,
        "bytes": len(data),
        "file": out_path,
        "pages": pages,
    }


def _walk_parts(payload):
    parts = []
    stack = [payload]
    while stack:
        part = stack.pop()
        if not isinstance(part, dict):
            continue
        if part.get("filename") or (part.get("body") or {}).get("attachmentId"):
            parts.append(part)
        for sub in part.get("parts") or []:
            stack.append(sub)
    return parts


def fetch_gmail(message_id, max_pages=6):
    os.makedirs(MEDIA_DIR, exist_ok=True)
    os.chmod(MEDIA_DIR, 0o700)
    token = get_access_token()

    msg_url = f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{urllib.parse.quote(message_id)}?format=full"
    msg = json.loads(api_get_bytes(token, msg_url, timeout=20).decode("utf-8"))
    parts = _walk_parts(msg.get("payload") or {})

    saved = []
    for idx, part in enumerate(parts):
        fname = safe_filename(part.get("filename") or f"attachment_{idx}.bin")
        mime = part.get("mimeType", "application/octet-stream")
        body = part.get("body") or {}
        att_id = body.get("attachmentId")
        raw_b64 = body.get("data")
        if att_id:
            att_url = (
                f"https://gmail.googleapis.com/gmail/v1/users/me/messages/"
                f"{urllib.parse.quote(message_id)}/attachments/{urllib.parse.quote(att_id)}"
            )
            att = json.loads(api_get_bytes(token, att_url, timeout=30).decode("utf-8"))
            raw_b64 = att.get("data", "")
        if not raw_b64:
            continue
        data = base64.urlsafe_b64decode(raw_b64 + "===")
        if len(data) > MAX_BYTES:
            continue
        out_path = os.path.join(MEDIA_DIR, f"gmail_{message_id[:16]}_{idx}_{fname}")
        with open(out_path, "wb") as f:
            f.write(data)
        os.chmod(out_path, 0o600)

        pages = []
        if mime == "application/pdf" or out_path.lower().endswith(".pdf"):
            pages = render_pdf_pages(out_path, f"gmail_{message_id[:16]}_{idx}", max_pages=max_pages)
        saved.append({
            "filename": fname,
            "mime": mime,
            "bytes": len(data),
            "file": out_path,
            "pages": pages,
        })

    return {
        "source": "gmail",
        "message_id": message_id,
        "attachments": saved,
    }


def main():
    parser = argparse.ArgumentParser(description="Fetch Drive/Gmail visual media & render PDF scans")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_drive = sub.add_parser("drive")
    p_drive.add_argument("file_id")
    p_drive.add_argument("--max-pages", type=int, default=6)
    p_gmail = sub.add_parser("gmail")
    p_gmail.add_argument("message_id")
    p_gmail.add_argument("--max-pages", type=int, default=6)
    args = parser.parse_args()

    try:
        if args.cmd == "drive":
            res = fetch_drive(args.file_id, max_pages=args.max_pages)
        else:
            res = fetch_gmail(args.message_id, max_pages=args.max_pages)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    except Exception as e:
        print(json.dumps({"error": str(e)}), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
