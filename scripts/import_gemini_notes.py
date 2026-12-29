#!/usr/bin/env python3
"""Zero-token importer for `_PaperStreet_Knowledge_Wiki/07_sources_gemini` (Google Doc or .md)
written by Gemini Web.

Checks `modifiedTime` against `.rag/gemini_import_state.json`. When changed:
  1. Exports the Google Doc as text/plain (or downloads .md via alt=media)
  2. Writes `wiki/sources/gemini-web-notes.md` (triggers Graph Weaver automatically)
  3. Updates the local RAG index (`wiki_rag.py --index`) immediately

Zero LLM tokens! Safe to run on every cron cycle and before Graph Weaver.
"""
import datetime
import glob
import hashlib
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~")
HOMELAB_DIR = os.environ.get("HOMELAB_DIR", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WIKI_DIR = os.environ.get("WIKI_DIR", os.path.join(HOME, "knowledge-wiki"))
FOLDER_NAME = os.environ.get("WIKI_DRIVE_EXPORT_FOLDER", "_PaperStreet_Knowledge_Wiki")
DOC_NAME = os.environ.get("GEMINI_NOTES_DOC_NAME", "07_sources_gemini")
EXPORT_STATE_PATH = os.path.join(WIKI_DIR, ".rag", "drive_export_state.json")
STATE_PATH = os.path.join(WIKI_DIR, ".rag", "gemini_import_state.json")
OUT_NOTE_PATH = os.path.join(WIKI_DIR, "wiki", "sources", "gemini-web-notes.md")


def get_google_token():
    cred_dir = os.path.join(HOME, ".google_workspace_mcp", "credentials")
    user_email = os.environ.get("USER_EMAIL", "").strip()
    creds_path = os.path.join(cred_dir, f"{user_email}.json") if user_email else ""
    if not creds_path or not os.path.isfile(creds_path):
        cands = sorted(glob.glob(os.path.join(cred_dir, "*@*.json")))
        creds_path = cands[0] if cands else ""
    if not creds_path or not os.path.isfile(creds_path):
        return None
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
        with urllib.request.urlopen(req, timeout=15) as resp:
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


def drive_get(token, url, timeout=25):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def find_folder_id(token):
    if os.path.isfile(EXPORT_STATE_PATH):
        try:
            fid = json.load(open(EXPORT_STATE_PATH, "r", encoding="utf-8")).get("folder_id")
            if fid:
                return fid
        except Exception:
            pass
    q = f"name = '{FOLDER_NAME}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    url = "https://www.googleapis.com/drive/v3/files?" + urllib.parse.urlencode({"q": q, "fields": "files(id)"})
    files = json.loads(drive_get(token, url).decode("utf-8")).get("files") or []
    return files[0]["id"] if files else None


def find_gemini_doc(token, folder_id):
    q = (
        f"'{folder_id}' in parents and trashed = false and "
        f"(name = '{DOC_NAME}' or name = '{DOC_NAME}.md')"
    )
    url = "https://www.googleapis.com/drive/v3/files?" + urllib.parse.urlencode({
        "q": q,
        "fields": "files(id,name,mimeType,modifiedTime)",
        "orderBy": "modifiedTime desc",
    })
    files = json.loads(drive_get(token, url).decode("utf-8")).get("files") or []
    return files[0] if files else None


def clear_remote_doc(token, file_id, mime):
    """Empty the Google Doc (or plain Drive file) in-place after successful import."""
    if mime == "application/vnd.google-apps.document":
        doc_url = f"https://docs.googleapis.com/v1/documents/{urllib.parse.quote(file_id)}"
        doc = json.loads(drive_get(token, doc_url).decode("utf-8"))
        content = (doc.get("body") or {}).get("content") or []
        end_index = max((el.get("endIndex", 1) for el in content), default=1)
        if end_index > 2:
            payload = json.dumps({
                "requests": [{
                    "deleteContentRange": {
                        "range": {"startIndex": 1, "endIndex": end_index - 1}
                    }
                }]
            }).encode("utf-8")
            req = urllib.request.Request(
                f"{doc_url}:batchUpdate",
                data=payload,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json; charset=utf-8",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                resp.read()
        return True

    url = f"https://www.googleapis.com/upload/drive/v3/files/{urllib.parse.quote(file_id)}?uploadType=media"
    req = urllib.request.Request(
        url,
        data=b"",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "text/markdown; charset=utf-8"},
        method="PATCH",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        resp.read()
    return True


def main():
    token = get_google_token()
    if not token:
        print(json.dumps({"status": "skipped", "reason": "no_google_token"}))
        return

    folder_id = find_folder_id(token)
    if not folder_id:
        print(json.dumps({"status": "skipped", "reason": f"folder {FOLDER_NAME} not found"}))
        return

    doc = find_gemini_doc(token, folder_id)
    if not doc:
        print(json.dumps({"status": "not_found", "doc_name": DOC_NAME}))
        return

    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    state = {}
    if os.path.isfile(STATE_PATH):
        try:
            state = json.load(open(STATE_PATH, "r", encoding="utf-8"))
        except Exception:
            state = {}

    file_id = doc["id"]
    mod_time = doc.get("modifiedTime", "")
    mime = doc.get("mimeType", "")

    # Fetch content (Google Doc -> export text/plain; plain file -> alt=media)
    if mime == "application/vnd.google-apps.document":
        dl_url = f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(file_id)}/export?mimeType=text/plain"
    else:
        dl_url = f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(file_id)}?alt=media"

    raw_text = drive_get(token, dl_url).decode("utf-8-sig", errors="replace").strip()
    if len(raw_text) < 10:
        print(json.dumps({"status": "empty", "file_id": file_id}))
        return

    digest = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()[:16]
    now_str = datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    os.makedirs(os.path.dirname(OUT_NOTE_PATH), exist_ok=True)

    # Append to permanent wiki archive (skip duplicate if exact same digest was already appended)
    already_imported = state.get("sha256") == digest and os.path.isfile(OUT_NOTE_PATH)
    if not already_imported:
        if os.path.isfile(OUT_NOTE_PATH):
            existing = open(OUT_NOTE_PATH, "r", encoding="utf-8", errors="ignore").read().rstrip()
            note_md = f"{existing}\n\n---\n<!-- IMPORTED: {now_str} (Drive modified: {mod_time}) -->\n\n{raw_text}\n"
        else:
            note_md = (
                f"# Gemini Web — Estratti Knowledge Base ({DOC_NAME})\n\n"
                f"- **Fonte:** Google Drive (`{FOLDER_NAME}/{doc.get('name')}`, ID `{file_id}`)\n"
                f"- **Ultimo import:** {now_str} (Drive modified: `{mod_time}`)\n\n"
                f"---\n\n"
                f"{raw_text}\n"
            )
        tmp = OUT_NOTE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(note_md)
        os.replace(tmp, OUT_NOTE_PATH)

    # Clear remote inbox doc so it stays empty for the next Gemini Web export
    cleared = False
    clear_err = None
    try:
        cleared = clear_remote_doc(token, file_id, mime)
    except Exception as e:
        clear_err = str(e)

    state.update({
        "file_id": file_id,
        "name": doc.get("name"),
        "modifiedTime": mod_time,
        "sha256": digest,
        "imported_at": now_str,
        "bytes": len(raw_text.encode("utf-8")),
        "cleared": cleared,
    })
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)

    # Refresh local RAG immediately so Telegram & Watcher see the new notes right away
    rag_script = os.path.join(HOMELAB_DIR, "scripts", "wiki_rag.py")
    if not already_imported and os.path.isfile(rag_script):
        subprocess.run(["python3", rag_script, "--index"], capture_output=True)

    res = {
        "status": "cleared_already_imported" if already_imported else "imported_and_cleared",
        "file_id": file_id,
        "out_path": OUT_NOTE_PATH,
        "bytes": len(raw_text.encode("utf-8")),
        "cleared": cleared,
    }
    if clear_err:
        res["clear_error"] = clear_err
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
