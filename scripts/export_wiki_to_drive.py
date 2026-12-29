#!/usr/bin/env python3
"""Zero-token export of the complete knowledge-wiki into 6 clean Markdown bundles
in a private Google Drive folder (`_PaperStreet_Knowledge_Wiki`), ideal for Gemini Gems
(10-file limit) and NotebookLM.

Files are updated IN-PLACE (PATCH by file_id) so Drive File IDs stay stable
forever and attached Gemini Gems remain synced automatically.
"""
import datetime
import glob
import json
import os
import sys
import urllib.parse
import urllib.request
import uuid

HOME = os.path.expanduser("~")
WIKI_DIR = os.environ.get("WIKI_DIR", os.path.join(HOME, "knowledge-wiki"))
FOLDER_NAME = os.environ.get("WIKI_DRIVE_EXPORT_FOLDER", "_PaperStreet_Knowledge_Wiki")
STATE_PATH = os.path.join(WIKI_DIR, ".rag", "drive_export_state.json")


def get_google_token():
    cred_dir = os.path.join(HOME, ".google_workspace_mcp", "credentials")
    user_email = os.environ.get("USER_EMAIL", "").strip()
    creds_path = os.path.join(cred_dir, f"{user_email}.json") if user_email else ""
    if not creds_path or not os.path.isfile(creds_path):
        cands = sorted(glob.glob(os.path.join(cred_dir, "*@*.json")))
        creds_path = cands[0] if cands else ""
    if not creds_path or not os.path.isfile(creds_path):
        raise RuntimeError("No Google OAuth credentials found")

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
        with urllib.request.urlopen(req, timeout=20) as resp:
            ref = json.loads(resp.read().decode("utf-8"))
        token = ref["access_token"]
        creds["token"] = token
        creds["expiry"] = (
            datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(seconds=int(ref.get("expires_in", 3600)))
        ).isoformat()
        with open(creds_path, "w", encoding="utf-8") as f:
            json.dump(creds, f, indent=2)
        os.chmod(creds_path, 0o600)
    return token


def drive_json(token, url, method="GET", body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ensure_folder(token, name):
    q = f"name = '{name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    url = "https://www.googleapis.com/drive/v3/files?" + urllib.parse.urlencode({"q": q, "fields": "files(id,name)"})
    res = drive_json(token, url)
    files = res.get("files") or []
    if files:
        return files[0]["id"]
    created = drive_json(
        token,
        "https://www.googleapis.com/drive/v3/files?fields=id,name",
        method="POST",
        body={"name": name, "mimeType": "application/vnd.google-apps.folder"},
    )
    return created["id"]


def find_file_in_folder(token, folder_id, filename):
    q = f"name = '{filename}' and '{folder_id}' in parents and trashed = false"
    url = "https://www.googleapis.com/drive/v3/files?" + urllib.parse.urlencode({"q": q, "fields": "files(id,name)"})
    res = drive_json(token, url)
    files = res.get("files") or []
    return files[0]["id"] if files else None


def upsert_markdown(token, folder_id, filename, content_str, existing_id=None):
    content_bytes = content_str.encode("utf-8")
    fid = existing_id or find_file_in_folder(token, folder_id, filename)
    if fid:
        url = f"https://www.googleapis.com/upload/drive/v3/files/{urllib.parse.quote(fid)}?uploadType=media&fields=id,name,size"
        req = urllib.request.Request(
            url,
            data=content_bytes,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "text/markdown; charset=utf-8",
            },
            method="PATCH",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8")), "updated"

    boundary = f"----AgyWikiExport{uuid.uuid4().hex}"
    meta = json.dumps({"name": filename, "parents": [folder_id], "mimeType": "text/markdown"}).encode("utf-8")
    body = (
        f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode("utf-8")
        + meta
        + f"\r\n--{boundary}\r\nContent-Type: text/markdown; charset=UTF-8\r\n\r\n".encode("utf-8")
        + content_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    url = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id,name,size"
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/related; boundary={boundary}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8")), "created"


def build_bundle(title, file_paths):
    now = datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    toc = []
    sections = []
    for p in sorted(file_paths):
        if not os.path.isfile(p):
            continue
        rel = os.path.relpath(p, WIKI_DIR)
        try:
            txt = open(p, "r", encoding="utf-8", errors="ignore").read().strip()
        except Exception:
            continue
        if not txt:
            continue
        first_hdr = rel
        for ln in txt.splitlines()[:8]:
            if ln.startswith("# "):
                first_hdr = ln[2:].strip()
                break
        toc.append(f"- `{rel}` — {first_hdr}")
        sections.append(f"---\n<!-- SOURCE: {rel} -->\n\n{txt}\n")

    header = (
        f"# {title}\n"
        f"_Exported automatically from knowledge-wiki on {now} ({len(sections)} notes)_\n\n"
        f"## Table of Contents\n" + "\n".join(toc) + "\n\n"
    )
    return header + "\n".join(sections), len(sections)


def collect_bundles():
    wiki_root = os.path.join(WIKI_DIR, "wiki")
    all_sources = sorted(glob.glob(os.path.join(wiki_root, "sources", "*.md")))

    gmail_src, wa_src, drive_src = [], [], []
    for p in all_sources:
        base = os.path.basename(p).lower()
        if base.startswith("gmail"):
            gmail_src.append(p)
        elif base.startswith(("wa-", "whatsapp-")):
            wa_src.append(p)
        else:
            drive_src.append(p)

    idx_and_syn = []
    for top in (os.path.join(WIKI_DIR, "index.md"),):
        if os.path.isfile(top):
            idx_and_syn.append(top)
    idx_and_syn.extend(sorted(glob.glob(os.path.join(wiki_root, "syntheses", "*.md"))))

    return [
        ("01_index_and_syntheses.md", "Knowledge Wiki — Index, Syntheses & Timeline", idx_and_syn),
        ("02_entities.md", "Knowledge Wiki — Entities (People, Companies, Properties)", sorted(glob.glob(os.path.join(wiki_root, "entities", "*.md")))),
        ("03_concepts.md", "Knowledge Wiki — Concepts & Projects", sorted(glob.glob(os.path.join(wiki_root, "concepts", "*.md")))),
        ("04_sources_gmail.md", "Knowledge Wiki — Gmail Sources", gmail_src),
        ("05_sources_drive.md", "Knowledge Wiki — Drive & Document Sources", drive_src),
        ("06_sources_whatsapp.md", "Knowledge Wiki — WhatsApp Sources", wa_src),
    ]


def main():
    token = get_google_token()
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    state = {}
    if os.path.isfile(STATE_PATH):
        try:
            state = json.load(open(STATE_PATH, "r", encoding="utf-8"))
        except Exception:
            state = {}

    folder_id = state.get("folder_id") or ensure_folder(token, FOLDER_NAME)
    state["folder_id"] = folder_id
    files_state = state.setdefault("files", {})

    summary = []
    for fname, title, paths in collect_bundles():
        content, count = build_bundle(title, paths)
        res, action = upsert_markdown(token, folder_id, fname, content, existing_id=files_state.get(fname))
        files_state[fname] = res["id"]
        summary.append({
            "name": fname,
            "notes": count,
            "kb": round(len(content.encode("utf-8")) / 1024, 1),
            "action": action,
            "id": res["id"],
        })

    state["last_export_at"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)

    print(json.dumps({
        "folder_name": FOLDER_NAME,
        "folder_id": folder_id,
        "folder_url": f"https://drive.google.com/drive/folders/{folder_id}",
        "bundles": summary,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
