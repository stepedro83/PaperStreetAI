#!/usr/bin/env python3
"""Zero-token synchronizer from Google Drive API -> manifest.json.

Discovers non-folder files in Google Drive via paperstreet.google_api and populates
`{WIKI_DIR}/manifest.json` (`files[file_id]`) with `name`, `path`, `mimeType`,
`modifiedTime`, and `status="pending"` for newly discovered or updated files.

Preserves existing `compiled` / `ignored` statuses (only re-queuing when
`modifiedTime` advances). Returns gracefully when Google OAuth is unavailable.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

HOMELAB_DIR = os.environ.get("HOMELAB_DIR", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if HOMELAB_DIR not in sys.path:
    sys.path.insert(0, HOMELAB_DIR)

WIKI_DIR = os.environ.get("WIKI_DIR", os.path.expanduser("~/knowledge-wiki"))


def sync_manifest(wiki_dir: str = WIKI_DIR, max_files: int = 500) -> dict:
    try:
        from paperstreet import google_api
    except Exception as exc:
        return {"ok": False, "error": f"paperstreet.google_api unavailable: {exc}"}

    token = google_api.get_access_token()
    if not token:
        return {"ok": False, "error": "Google OAuth unavailable"}

    try:
        files = google_api.list_drive_files(token, max_files=max_files)
    except Exception as exc:
        return {"ok": False, "error": f"Drive API error: {exc}"}

    dm_path = os.path.join(wiki_dir, "manifest.json")
    dm = {}
    if os.path.exists(dm_path):
        try:
            with open(dm_path, "r", encoding="utf-8") as fh:
                dm = json.load(fh)
        except Exception:
            dm = {}
    files_map = dm.setdefault("files", {})
    if not isinstance(files_map, dict):
        return {"ok": False, "error": "manifest.json 'files' must be an object"}

    added = 0
    updated = 0
    requeued = 0
    for f in files:
        fid = str(f.get("id") or "").strip()
        if not fid:
            continue
        name = str(f.get("name") or fid)
        path = str(f.get("path") or name)
        mime = str(f.get("mimeType") or "")
        mtime = str(f.get("modifiedTime") or "")
        if fid not in files_map:
            files_map[fid] = {
                "id": fid,
                "name": name,
                "path": path,
                "mimeType": mime,
                "modifiedTime": mtime,
                "status": "pending",
            }
            added += 1
        else:
            info = files_map[fid]
            changed = False
            if mime and not (info.get("mimeType") or info.get("mime_type")):
                info["mimeType"] = mime
                changed = True
            if path and info.get("path") != path:
                info["path"] = path
                changed = True
            if name and info.get("name") != name:
                info["name"] = name
                changed = True
            prev_mtime = str(info.get("modifiedTime") or "")
            if mtime and mtime > prev_mtime:
                info["modifiedTime"] = mtime
                changed = True
                if info.get("status") == "compiled":
                    info["status"] = "pending"
                    info["requeued_reason"] = f"drive_modified ({prev_mtime}->{mtime})"
                    requeued += 1
            if changed:
                updated += 1

    if added or updated or requeued or not os.path.exists(dm_path):
        os.makedirs(wiki_dir, exist_ok=True)
        tmp = f"{dm_path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(dm, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, dm_path)

    pending = sum(1 for v in files_map.values() if v.get("status") == "pending")
    return {
        "ok": True,
        "total_manifest": len(files_map),
        "added_pending": added,
        "updated_meta": updated,
        "requeued_modified": requeued,
        "total_pending": pending,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Sync Google Drive files into manifest.json (0 LLM tokens).")
    ap.add_argument("--max-files", type=int, default=500)
    args = ap.parse_args()
    res = sync_manifest(max_files=args.max_files)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
