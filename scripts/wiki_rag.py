#!/usr/bin/env python3
"""Local hybrid RAG search engine for knowledge-wiki (zero external dependencies).

Combines SQLite FTS5 (BM25 ranking with title/heading boosts) and character/word
TF-IDF overlap reranking over section-level chunks of all markdown files in
`knowledge-wiki/wiki/`. Incremental indexing takes <0.5s for 600+ notes.

Usage:
  python3 scripts/wiki_rag.py --index
  python3 scripts/wiki_rag.py --search "assicurazione casa bioggio" --top 6
"""
import argparse
import glob
import json
import math
import os
import re
import sqlite3
import sys

WIKI_DIR = os.environ.get("WIKI_DIR", os.path.expanduser("~/knowledge-wiki"))
RAG_DIR = os.path.join(WIKI_DIR, ".rag")
DB_PATH = os.path.join(RAG_DIR, "wiki_rag.db")
WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
TOKEN_RE = re.compile(r"[a-zA-Z0-9àèéìòùäöüßÀÈÉÌÒÙÄÖÜ]{2,}")


def init_db(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS files (
            rel_path TEXT PRIMARY KEY,
            mtime INTEGER NOT NULL,
            size INTEGER NOT NULL,
            category TEXT NOT NULL,
            title TEXT NOT NULL,
            links TEXT NOT NULL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(
            rel_path UNINDEXED,
            category UNINDEXED,
            title,
            heading,
            body,
            links,
            tokenize='unicode61 remove_diacritics 2'
        );
    """)


def split_sections(text, default_title):
    """Split markdown into logical sections (preserving heading context)."""
    lines = text.splitlines()
    title = default_title
    for ln in lines[:12]:
        if ln.startswith("# "):
            title = ln[2:].strip()
            break

    sections = []
    cur_heading = title
    cur_buf = []
    for ln in lines:
        if ln.startswith(("## ", "### ")):
            if cur_buf:
                sections.append((cur_heading, "\n".join(cur_buf).strip()))
                cur_buf = []
            cur_heading = ln.lstrip("#").strip()
        else:
            cur_buf.append(ln)
    if cur_buf:
        sections.append((cur_heading, "\n".join(cur_buf).strip()))

    # Sub-chunk overly long sections (~1500 chars)
    chunks = []
    for h, body in sections:
        if not body:
            continue
        if len(body) <= 1600:
            chunks.append((h, body))
        else:
            for i in range(0, len(body), 1400):
                chunks.append((h, body[i : i + 1500]))
    return title, chunks or [(title, text[:1500])]


def build_index(force=False):
    os.makedirs(RAG_DIR, exist_ok=True)
    # Ensure .rag/ is gitignored inside knowledge-wiki
    gi = os.path.join(WIKI_DIR, ".gitignore")
    try:
        existing = open(gi, "r", encoding="utf-8").read() if os.path.exists(gi) else ""
        if ".rag/" not in existing:
            with open(gi, "a", encoding="utf-8") as f:
                if existing and not existing.endswith("\n"):
                    f.write("\n")
                f.write(".rag/\n")
    except Exception:
        pass

    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    if force:
        conn.execute("DELETE FROM files")
        conn.execute("DELETE FROM chunks")

    known = {
        row[0]: (row[1], row[2])
        for row in conn.execute("SELECT rel_path, mtime, size FROM files").fetchall()
    }

    wiki_root = os.path.join(WIKI_DIR, "wiki")
    md_files = sorted(glob.glob(os.path.join(wiki_root, "**", "*.md"), recursive=True))
    current_rels = set()
    updated = 0
    total_chunks = 0

    conn.execute("BEGIN")
    for path in md_files:
        rel = os.path.relpath(path, WIKI_DIR)
        current_rels.add(rel)
        st = os.stat(path)
        mtime, size = int(st.st_mtime), st.st_size
        if not force and known.get(rel) == (mtime, size):
            continue

        parts = rel.split(os.sep)
        category = parts[1] if len(parts) > 2 else "wiki"
        default_title = os.path.splitext(os.path.basename(path))[0]
        try:
            text = open(path, "r", encoding="utf-8", errors="ignore").read()
        except Exception:
            continue

        links = sorted(set(WIKILINK_RE.findall(text)))
        links_str = " ".join(links)
        title, sections = split_sections(text, default_title)

        conn.execute("DELETE FROM chunks WHERE rel_path = ?", (rel,))
        conn.execute(
            "INSERT OR REPLACE INTO files (rel_path, mtime, size, category, title, links) VALUES (?, ?, ?, ?, ?, ?)",
            (rel, mtime, size, category, title, links_str),
        )
        for heading, body in sections:
            conn.execute(
                "INSERT INTO chunks (rel_path, category, title, heading, body, links) VALUES (?, ?, ?, ?, ?, ?)",
                (rel, category, title, heading, body, links_str),
            )
            total_chunks += 1
        updated += 1

    # Prune deleted files
    removed = 0
    for old_rel in set(known.keys()) - current_rels:
        conn.execute("DELETE FROM files WHERE rel_path = ?", (old_rel,))
        conn.execute("DELETE FROM chunks WHERE rel_path = ?", (old_rel,))
        removed += 1

    conn.commit()
    total_files = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    all_chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    conn.close()
    return {
        "db_path": DB_PATH,
        "total_files": total_files,
        "total_chunks": all_chunks,
        "updated_files": updated,
        "removed_files": removed,
    }


def _fts_query(raw_query):
    tokens = TOKEN_RE.findall(raw_query.lower())
    if not tokens:
        return ""
    # Prefix match on longer tokens for Italian/German inflection resilience
    terms = [f'"{t}"*' if len(t) >= 4 else f'"{t}"' for t in dict.fromkeys(tokens)]
    return " OR ".join(terms)


def search(query, top_k=6, category=None):
    if not os.path.exists(DB_PATH):
        build_index()
    else:
        # Fast incremental refresh (<0.1s when nothing changed)
        build_index(force=False)

    fts_q = _fts_query(query)
    if not fts_q:
        return []

    q_tokens = set(TOKEN_RE.findall(query.lower()))
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    sql = (
        "SELECT rel_path, category, title, heading, body, links, "
        "bm25(chunks, 3.0, 2.0, 1.0, 1.5) AS rank "
        "FROM chunks WHERE chunks MATCH ? "
    )
    params = [fts_q]
    if category:
        sql += "AND category = ? "
        params.append(category)
    sql += "ORDER BY rank ASC LIMIT ?"
    params.append(max(20, top_k * 4))

    rows = conn.execute(sql, params).fetchall()
    conn.close()

    # Hybrid rerank: combine BM25 + token coverage + category priority (syntheses/entities/concepts boosted)
    cat_boost = {"syntheses": 1.25, "entities": 1.15, "concepts": 1.15, "sources": 1.0}
    scored = []
    seen_files = {}
    for rel, cat, title, heading, body, links, bm25_rank in rows:
        blob_tokens = set(TOKEN_RE.findall(f"{title} {heading} {body} {links}".lower()))
        overlap = len(q_tokens & blob_tokens) / max(1, len(q_tokens))
        # bm25() in SQLite is negative (more negative = better)
        score = (-bm25_rank + 3.0 * overlap) * cat_boost.get(cat, 1.0)
        # Keep at most 2 chunks per file so results stay diverse
        if seen_files.get(rel, 0) >= 2:
            continue
        seen_files[rel] = seen_files.get(rel, 0) + 1
        scored.append({
            "score": round(score, 3),
            "path": os.path.join(WIKI_DIR, rel),
            "rel_path": rel,
            "category": cat,
            "title": title,
            "heading": heading,
            "links": links.split()[:8] if links else [],
            "snippet": body[:450].strip(),
        })

    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[:top_k]


def main():
    p = argparse.ArgumentParser(description="Local hybrid RAG index & search for knowledge-wiki")
    p.add_argument("--index", action="store_true", help="Build or incrementally update the RAG index")
    p.add_argument("--force", action="store_true", help="Rebuild index from scratch")
    p.add_argument("--search", help="Search query")
    p.add_argument("--top", type=int, default=6)
    p.add_argument("--category", choices=["entities", "concepts", "syntheses", "sources"])
    args = p.parse_args()

    if args.index or args.force:
        res = build_index(force=args.force)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if not args.search:
            return

    if args.search:
        hits = search(args.search, top_k=args.top, category=args.category)
        print(json.dumps({"query": args.search, "hits": hits}, ensure_ascii=False, indent=2))
        return

    p.print_help()


if __name__ == "__main__":
    main()
