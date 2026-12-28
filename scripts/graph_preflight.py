#!/usr/bin/env python3
"""Zero-token preflight for the async Knowledge Graph Weaver / Consolidator.

Scans wiki/sources/*.md against graph_manifest.json (tracking mtime/size),
lists existing entities/concepts/syntheses titles (compact!), and returns the
next batch of unconsolidated source notes to weave into the knowledge graph.
"""
import glob
import json
import os
import re

WIKI = os.environ.get("WIKI_DIR", os.path.expanduser("~/knowledge-wiki"))
MANIFEST_PATH = os.path.join(WIKI, "graph_manifest.json")
BATCH_SIZE = int(os.environ.get("GRAPH_BATCH_SIZE", "15"))
WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def list_md_stems(subdir):
    folder = os.path.join(WIKI, "wiki", subdir)
    if not os.path.isdir(folder):
        return []
    return sorted(
        os.path.splitext(os.path.basename(p))[0]
        for p in glob.glob(os.path.join(folder, "*.md"))
    )


def main():
    manifest = load_json(MANIFEST_PATH, {"schema_version": 1, "consolidated": {}})
    consolidated = manifest.get("consolidated", {})

    sources_dir = os.path.join(WIKI, "wiki", "sources")
    source_files = sorted(glob.glob(os.path.join(sources_dir, "*.md"))) if os.path.isdir(sources_dir) else []

    pending = []
    orphan_count = 0
    for path in source_files:
        rel = os.path.relpath(path, WIKI)
        st = os.stat(path)
        mtime = int(st.st_mtime)
        size = st.st_size
        prev = consolidated.get(rel) or {}
        needs_weave = (prev.get("mtime") != mtime) or (prev.get("size") != size)

        # Quick zero-token check for existing wikilinks + first heading
        title = os.path.splitext(os.path.basename(path))[0]
        link_count = 0
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                txt = f.read(4096)
            link_count = len(WIKILINK_RE.findall(txt))
            for line in txt.splitlines():
                if line.startswith("# "):
                    title = line[2:].strip()[:100]
                    break
        except Exception:
            pass

        if link_count == 0:
            orphan_count += 1

        if needs_weave:
            pending.append({
                "rel_path": rel,
                "title": title,
                "mtime": mtime,
                "size": size,
                "existing_links": link_count,
            })

    # Prioritize orphans & newest sources first
    pending.sort(key=lambda x: (0 if x["existing_links"] == 0 else 1, -x["mtime"]))

    out = {
        "total_sources": len(source_files),
        "total_consolidated": len(source_files) - len(pending),
        "total_pending": len(pending),
        "orphan_sources_no_links": orphan_count,
        "existing_entities": list_md_stems("entities"),
        "existing_concepts": list_md_stems("concepts"),
        "existing_syntheses": list_md_stems("syntheses"),
        "next_batch": pending[:BATCH_SIZE],
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
