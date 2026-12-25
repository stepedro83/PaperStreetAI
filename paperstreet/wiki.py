"""Safe, idempotent helpers for reading/writing knowledge-wiki notes & manifests."""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import re

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL)


def slugify(value: str, max_len: int = 72) -> str:
    s = (value or "").strip().lower()
    s = re.sub(r"\.md$", "", s)
    s = _SLUG_RE.sub("-", s).strip("-")
    return s[:max_len] or "node"


def safe_write_path(wiki_root: pathlib.Path, rel_path: str) -> pathlib.Path | None:
    root = wiki_root.resolve()
    target = (root / rel_path).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return None
    return target


def load_json(path: str | pathlib.Path, default: dict | None = None) -> dict:
    p = pathlib.Path(path)
    if not p.is_file():
        return dict(default or {})
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else dict(default or {})
    except Exception:
        return dict(default or {})


def save_json_atomic(path: str | pathlib.Path, data: dict) -> None:
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def extract_json_obj(raw: str) -> dict | None:
    text = (raw or "").strip()
    m = _JSON_FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def append_unique_bullet(
    path: pathlib.Path,
    header: str,
    title: str,
    lines: list[str],
    wikilinks: list[str],
    source_tag: str = os.environ.get("LOCAL_LLM_NAME", "local-llm"),
) -> int:
    today = datetime.date.today().isoformat()
    clean_links = [f"[[{slugify(x)}]]" for x in wikilinks if str(x).strip()]
    clean_lines = [str(ln).strip() for ln in lines if str(ln).strip()]
    if not clean_lines and not clean_links:
        return 0

    existing = path.read_text(encoding="utf-8", errors="ignore") if path.is_file() else ""
    added_links = [lk for lk in dict.fromkeys(clean_links) if lk not in existing]
    added_lines = [ln for ln in dict.fromkeys(clean_lines) if ln[:48] not in existing]
    if not added_links and not added_lines:
        return 0

    path.parent.mkdir(parents=True, exist_ok=True)
    parts: list[str] = []
    if not existing:
        parts.append(f"# {title}\n\n")
    elif not existing.endswith("\n"):
        parts.append("\n")

    section = f"\n## {header} ({today} · {source_tag})\n"
    for ln in added_lines:
        section += f"- {ln}\n"
    if added_links:
        section += f"- Collegamenti: {' · '.join(added_links)}\n"
    parts.append(section)

    with path.open("a", encoding="utf-8") as fh:
        fh.write("".join(parts))
    return len(added_links) + len(added_lines)


def write_source_note(
    wiki_root: pathlib.Path,
    rel_path: str,
    title: str,
    meta: dict[str, str],
    summary_lines: list[str],
    wikilinks: list[str] | None = None,
    overwrite: bool = False,
) -> pathlib.Path | None:
    p = safe_write_path(wiki_root, rel_path)
    if not p:
        return None
    if p.is_file() and not overwrite:
        return p
    p.parent.mkdir(parents=True, exist_ok=True)
    today = datetime.date.today().isoformat()
    out = [f"# {title}\n\n"]
    meta_items = {"Data compilazione": today, **meta}
    for k, v in meta_items.items():
        if v:
            out.append(f"- **{k}:** {v}\n")
    out.append("\n## Sintesi\n")
    for ln in summary_lines:
        ln_s = str(ln).strip()
        if ln_s:
            out.append(f"- {ln_s}\n")
    if wikilinks:
        links = [f"[[{slugify(x)}]]" for x in dict.fromkeys(wikilinks) if str(x).strip()]
        if links:
            out.append(f"\n## Collegamenti\n- {' · '.join(links)}\n")
    p.write_text("".join(out), encoding="utf-8")
    return p


def ensure_index_entry(wiki_root: pathlib.Path, rel_path: str, title: str) -> None:
    idx = safe_write_path(wiki_root, "index.md")
    if not idx or not idx.is_file():
        return
    slug = pathlib.Path(rel_path).stem
    content = idx.read_text(encoding="utf-8", errors="ignore")
    if f"[[{slug}]]" in content or rel_path in content:
        return
    with idx.open("a", encoding="utf-8") as fh:
        fh.write(f"\n- [[{slug}]] — {title}\n")


def append_log_line(wiki_root: pathlib.Path, tag: str, text: str) -> None:
    log_path = safe_write_path(wiki_root, "log.md")
    if not log_path:
        return
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(f"- **{ts}** [{tag}] {text}\n")
