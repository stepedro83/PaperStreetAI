#!/usr/bin/env python3
"""Local Tesseract OCR (ITA+ENG+DEU+FRA) for scanned Google Drive PDFs in knowledge-wiki.

Usage:
  ocr_note.py <rel_note_path>         # OCR a single KB note (e.g. wiki/sources/tasse-2026-agrisana.md)
  ocr_note.py --batch --limit 10      # OCR up to N pending needs-ocr notes in wiki/sources/
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys

WIKI_DIR = os.environ.get("WIKI_DIR", os.path.expanduser("~/knowledge-wiki"))
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
FETCH_MEDIA = os.path.join(SCRIPTS_DIR, "fetch_media.py")
WIKI_RAG = os.path.join(SCRIPTS_DIR, "wiki_rag.py")
OCR_LANGS = os.environ.get("OCR_LANGS", "ita+eng+deu+fra")


def _extract_drive_id(content: str) -> str | None:
    m = re.search(r"drive_id:\s*[\"']?([A-Za-z0-9_-]{15,})[\"']?", content[:2500])
    if m:
        return m.group(1)
    m2 = re.search(r"https://drive\.google\.com/file/d/([A-Za-z0-9_-]{15,})", content[:2500])
    return m2.group(1) if m2 else None


def _run_tesseract_on_images(img_paths: list[str]) -> str:
    pages = []
    for idx, img in enumerate(img_paths, 1):
        res = subprocess.run(
            ["tesseract", img, "stdout", "-l", OCR_LANGS, "--psm", "6"],
            capture_output=True,
            text=True,
            timeout=90,
        )
        txt = (res.stdout or "").strip()
        # Clean excessive blank lines
        txt = re.sub(r"\n{3,}", "\n\n", txt)
        if txt:
            if len(img_paths) > 1:
                pages.append(f"### Pagina {idx}\n\n{txt}")
            else:
                pages.append(txt)
    return "\n\n".join(pages).strip()


def ocr_single_note(rel_path: str, max_pages: int = 12) -> dict:
    wiki_real = os.path.realpath(WIKI_DIR)
    full = os.path.realpath(os.path.join(wiki_real, rel_path.lstrip("/")))
    if not full.startswith(wiki_real + os.sep) or not os.path.isfile(full):
        return {"ok": False, "error": f"Note not found: {rel_path}"}

    content = open(full, "r", encoding="utf-8", errors="replace").read()
    drive_id = _extract_drive_id(content)
    if not drive_id:
        return {"ok": False, "error": "No drive_id found in note frontmatter"}

    # Fetch PDF + rendered PNG pages via existing fetch_media.py
    proc = subprocess.run(
        ["python3", FETCH_MEDIA, "drive", drive_id, "--max-pages", str(max_pages)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        return {"ok": False, "error": f"fetch_media failed: {(proc.stderr or proc.stdout)[:300]}"}

    try:
        info = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip().startswith("{") else json.loads(proc.stdout)
    except Exception:
        # Try finding JSON object in stdout
        m_json = re.search(r"\{.*\}", proc.stdout, re.S)
        if not m_json:
            return {"ok": False, "error": f"Invalid fetch_media output: {proc.stdout[:200]}"}
        info = json.loads(m_json.group(0))

    raw_list = list(info.get("pages") or []) + list(info.get("images") or []) + list(info.get("files") or [])
    if info.get("file"):
        raw_list.append(info["file"])
    img_paths = [p for p in raw_list if isinstance(p, str) and p.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".tiff"))]
    pdf_paths = [p for p in raw_list if isinstance(p, str) and p.lower().endswith(".pdf")]

    # If fetch_media returned only the PDF without rendered PNGs, render with pdftoppm
    tmp_dir = None
    if not img_paths and pdf_paths:
        tmp_dir = f"/tmp/paperstreet-ocr-{drive_id[:12]}"
        os.makedirs(tmp_dir, exist_ok=True)
        subprocess.run(
            ["pdftoppm", "-png", "-r", "200", "-l", str(max_pages), pdf_paths[0], os.path.join(tmp_dir, "page")],
            check=False,
            capture_output=True,
            timeout=90,
        )
        img_paths = sorted(glob.glob(os.path.join(tmp_dir, "page-*.png")))

    if not img_paths:
        return {"ok": False, "error": "No renderable pages/images found for OCR"}

    ocr_text = _run_tesseract_on_images(img_paths)
    if tmp_dir:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if not ocr_text or len(ocr_text) < 15:
        return {"ok": False, "error": "Tesseract extracted no readable text"}

    # Update note content cleanly
    new_content = re.sub(r"status:\s*needs[-_]ocr", "status: active", content)
    new_content = re.sub(
        r"Text could not be extracted automatically and requires OCR\.?",
        "Testo estratto automaticamente tramite OCR locale (Tesseract `ita+eng+deu+fra`).",
        new_content,
        flags=re.I,
    )
    ocr_section = f"\n\n## Testo Estratto (OCR)\n\n{ocr_text}\n"
    if "## Testo Estratto (OCR)" in new_content:
        new_content = re.sub(r"\n## Testo Estratto \(OCR\)[\s\S]*$", ocr_section, new_content)
    else:
        new_content = new_content.rstrip() + ocr_section

    with open(full, "w", encoding="utf-8") as f:
        f.write(new_content)

    # Refresh local RAG index
    if os.path.isfile(WIKI_RAG):
        subprocess.run(["python3", WIKI_RAG, "--index"], capture_output=True, timeout=60)

    return {
        "ok": True,
        "path": rel_path,
        "drive_id": drive_id,
        "pages": len(img_paths),
        "chars": len(ocr_text),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("note_path", nargs="?", help="Relative path inside knowledge-wiki")
    ap.add_argument("--batch", action="store_true", help="Process pending needs-ocr notes in wiki/sources/")
    ap.add_argument("--limit", type=int, default=10, help="Max notes to OCR in batch mode")
    ap.add_argument("--max-pages", type=int, default=12, help="Max pages per PDF")
    args = ap.parse_args()

    if args.batch:
        src_dir = os.path.join(WIKI_DIR, "wiki", "sources")
        done, errs = [], []
        for p in sorted(glob.glob(os.path.join(src_dir, "*.md"))):
            if len(done) >= args.limit:
                break
            txt = open(p, "r", encoding="utf-8", errors="ignore").read(3000)
            if "requires OCR" in txt or "needs-ocr" in txt or "needs_ocr" in txt:
                rel = os.path.relpath(p, WIKI_DIR).replace(os.sep, "/")
                res = ocr_single_note(rel, max_pages=args.max_pages)
                if res.get("ok"):
                    done.append(res)
                else:
                    errs.append({"path": rel, "error": res.get("error")})
        print(json.dumps({"ok": True, "processed": len(done), "errors": len(errs), "done": done, "errs": errs}, ensure_ascii=False))
        return

    if not args.note_path:
        print(json.dumps({"ok": False, "error": "Provide a note_path or --batch"}))
        sys.exit(1)

    res = ocr_single_note(args.note_path, max_pages=args.max_pages)
    print(json.dumps(res, ensure_ascii=False))
    if not res.get("ok"):
        sys.exit(1)


if __name__ == "__main__":
    main()
