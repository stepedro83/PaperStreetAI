#!/usr/bin/env python3
"""Zero-token WhatsApp Group Social Graph Weaver for knowledge-wiki.

Reads group chats (@g.us) and sender frequencies directly from the read-only
WhatsApp SQLite database, resolves sender phone numbers to contact names and
existing wiki entities/source notes, and idempotently weaves bidirectional
[[wikilinks]] between:
  - Group concept pages: wiki/concepts/group-<slug>.md
  - Group source notes:  wiki/sources/*<group>*
  - Participant entities: wiki/entities/<person-slug>.md (reusing existing
    entities and creating clean stubs for active recurring participants)
  - Direct-chat source notes of participants

All generated sections are wrapped in <!-- AUTO_WA_GROUPS_START/END --> markers
so manual or LLM-distilled content is NEVER overwritten.
"""
import glob
import json
import os
import re
import sqlite3
import unicodedata

WIKI_DIR = os.environ.get("WIKI_DIR", os.path.expanduser("~/knowledge-wiki"))
WA_DB_PATH = os.environ.get(
    "WA_DB_PATH",
    os.path.expanduser("~/gitrepos/paperstreet-ai/state/whatsapp/messages.db"),
)
MIN_GROUP_MSGS = int(os.environ.get("WA_GROUP_MIN_MSGS", "80"))
MIN_PARTICIPANT_MSGS = int(os.environ.get("WA_PARTICIPANT_MIN_MSGS", "15"))
CREATE_ENTITY_MIN_MSGS = int(os.environ.get("WA_ENTITY_MIN_MSGS", "100"))
MAX_PARTICIPANTS_PER_GROUP = int(os.environ.get("WA_MAX_PARTICIPANTS", "20"))

START_MARK = "<!-- AUTO_WA_GROUPS_START -->"
END_MARK = "<!-- AUTO_WA_GROUPS_END -->"


def slugify(text):
    s = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^a-zA-Z0-9]+", "-", s).strip("-").lower()
    return s[:64]


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def upsert_auto_block(path, block_md, default_header=""):
    """Insert or replace the idempotent AUTO_WA_GROUPS block without touching user content."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    full_block = f"{START_MARK}\n{block_md.strip()}\n{END_MARK}\n"
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            txt = f.read()
        if START_MARK in txt and END_MARK in txt:
            pattern = re.compile(re.escape(START_MARK) + r".*?" + re.escape(END_MARK) + r"\n?", re.S)
            new_txt = pattern.sub(full_block, txt, count=1)
        else:
            sep = "\n\n" if txt and not txt.endswith("\n\n") else ("\n" if txt and not txt.endswith("\n") else "")
            new_txt = txt + sep + full_block
    else:
        new_txt = (default_header.rstrip() + "\n\n" if default_header else "") + full_block

    if not os.path.exists(path) or new_txt != (open(path, "r", encoding="utf-8", errors="replace").read() if os.path.exists(path) else ""):
        with open(path, "w", encoding="utf-8") as f:
            f.write(new_txt)
        return True
    return False


def index_existing_wiki():
    """Build lookup maps for existing entities and source notes."""
    entities = {}  # slug -> {path, title, tokens}
    entities_dir = os.path.join(WIKI_DIR, "wiki", "entities")
    if os.path.isdir(entities_dir):
        for p in sorted(glob.glob(os.path.join(entities_dir, "*.md"))):
            slug = os.path.splitext(os.path.basename(p))[0]
            title = slug
            body_head = ""
            try:
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    body_head = f.read(2000)
                for line in body_head.splitlines()[:15]:
                    if line.startswith("# "):
                        title = line[2:].strip()
                        break
            except Exception:
                pass
            entities[slug] = {
                "path": p,
                "slug": slug,
                "title": title,
                "head_low": body_head.lower(),
            }

    # Map phone digits or chat_jid -> source note slug (skip aggregated batch/backfill/audio notes!)
    sources_by_jid = {}
    sources_by_phone = {}
    sources_by_slug = set()
    sources_dir = os.path.join(WIKI_DIR, "wiki", "sources")
    if os.path.isdir(sources_dir):
        all_wa = sorted(glob.glob(os.path.join(sources_dir, "whatsapp-*.md")))
        # Sort so readable slugs beat digit-only slugs when both exist
        all_wa.sort(key=lambda p: (1 if re.match(r"^whatsapp-\d{7,}", os.path.basename(p)) else 0, os.path.basename(p)))
        for p in all_wa:
            slug = os.path.splitext(os.path.basename(p))[0]
            if any(tok in slug for tok in ("batch", "backfill", "-audio")):
                continue
            sources_by_slug.add(slug)
            try:
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    head = f.read(1200)
            except Exception:
                continue
            # Extract JID ONLY from YAML frontmatter / header metadata lines (not body mentions)
            fm_match = re.match(r"^---\n(.*?)\n---", head, re.S)
            meta_block = fm_match.group(1) if fm_match else "\n".join(head.splitlines()[:12])
            for m in re.findall(r"([0-9-]+@(?:g\.us|s\.whatsapp\.net))", meta_block):
                sources_by_jid.setdefault(m, slug)
                if m.endswith("@s.whatsapp.net"):
                    sources_by_phone.setdefault(m.split("@")[0], slug)
            for m in re.findall(r"(\d{9,15})", slug):
                sources_by_phone.setdefault(m, slug)

    return entities, sources_by_jid, sources_by_phone, sources_by_slug


def match_existing_entity(phone, name, entities):
    """Try to match a WhatsApp participant to an existing wiki/entities/<slug>.md."""
    # 1. Exact phone match inside entity file header
    if phone and len(phone) >= 9:
        for slug, info in entities.items():
            if phone in info["head_low"]:
                return slug

    # 2. Clean name -> slug match
    clean_name = re.sub(r"\b(cap|gs|karate|bioggio|scuola)\b", "", name or "", flags=re.I).strip()
    cand_slugs = {slugify(name), slugify(clean_name)} - {""}
    for cs in cand_slugs:
        if cs in entities:
            return cs

    # 3. Token overlap (require >= 2 meaningful tokens matching, e.g. first + last name)
    name_tokens = [t for t in slugify(name).split("-") if len(t) >= 3]
    if len(name_tokens) >= 2:
        for slug, info in entities.items():
            slug_tokens = set(slug.split("-"))
            if sum(1 for t in name_tokens if t in slug_tokens) >= 2:
                return slug
    return None


def main():
    if not os.path.isfile(WA_DB_PATH):
        print(f"[weave_wa_groups] WhatsApp DB not found at {WA_DB_PATH}, skipping.")
        return

    wm = load_json(os.path.join(WIKI_DIR, "whatsapp_manifest.json"), {})
    wm_chats = wm.get("chats", {})
    entities, sources_by_jid, sources_by_phone, sources_by_slug = index_existing_wiki()

    conn = sqlite3.connect(f"file:{WA_DB_PATH}?mode=ro", uri=True)

    # Resolve direct phone -> display name
    phone_to_name = {}
    for jid, name in conn.execute(
        "SELECT jid, name FROM chats WHERE jid LIKE '%@s.whatsapp.net' AND name IS NOT NULL AND name != ''"
    ):
        p = jid.split("@")[0]
        if name.strip() and name.strip() != p:
            phone_to_name[p] = name.strip()
    for jid, info in wm_chats.items():
        if jid.endswith("@s.whatsapp.net"):
            p = jid.split("@")[0]
            nm = (info.get("name") or "").strip()
            if nm and nm != p and p not in phone_to_name:
                phone_to_name[p] = nm

    # Detect owner's own phone numbers (senders appearing with is_from_me=1)
    owner_senders = {"me"}
    for (s,) in conn.execute("SELECT DISTINCT sender FROM messages WHERE is_from_me = 1 AND sender IS NOT NULL"):
        if s:
            owner_senders.add(s)

    # Fetch significant groups (@g.us)
    groups = conn.execute(
        "SELECT c.jid, c.name, COUNT(m.id) AS cnt, MIN(m.timestamp), MAX(m.timestamp) "
        "FROM chats c JOIN messages m ON m.chat_jid = c.jid "
        "WHERE c.jid LIKE '%@g.us' "
        "GROUP BY c.jid "
        "HAVING cnt >= ? "
        "ORDER BY cnt DESC",
        (MIN_GROUP_MSGS,),
    ).fetchall()

    # Track person_slug -> list of (group_slug, group_name, msg_count)
    person_groups = {}
    person_meta = {}
    groups_updated = 0
    entities_created = 0
    entities_updated = 0

    for gjid, gname_raw, total_msgs, first_ts, last_ts in groups:
        gname = (gname_raw or "").strip() or (wm_chats.get(gjid, {}).get("name") or "").strip() or gjid.split("@")[0]
        gslug_base = slugify(gname)
        if not gslug_base or gslug_base.isdigit():
            continue
        group_concept_slug = f"group-{gslug_base}"
        group_bare_jid = gjid.split("@")[0]

        senders = conn.execute(
            "SELECT sender, COUNT(*) AS c FROM messages "
            "WHERE chat_jid = ? AND sender IS NOT NULL AND sender != '' "
            "GROUP BY sender ORDER BY c DESC",
            (gjid,),
        ).fetchall()

        participants = []
        for sender, cnt in senders:
            if sender in owner_senders or sender == group_bare_jid or "-" in sender:
                continue
            if cnt < MIN_PARTICIPANT_MSGS:
                continue
            name = phone_to_name.get(sender)
            if not name:
                continue  # skip unresolved raw numbers to keep graph clean
            ent_slug = match_existing_entity(sender, name, entities)
            src_slug = sources_by_phone.get(sender)
            if not src_slug and ent_slug and f"whatsapp-{ent_slug}" in sources_by_slug:
                src_slug = f"whatsapp-{ent_slug}"
            if not src_slug:
                cand_src = f"whatsapp-{slugify(name)}"
                if cand_src in sources_by_slug:
                    src_slug = cand_src

            # Create a clean entity slug for highly active recurring group members
            if not ent_slug and (cnt >= CREATE_ENTITY_MIN_MSGS or src_slug):
                cand = slugify(name)
                if cand and len(cand) >= 3 and not cand.isdigit():
                    ent_slug = cand

            participants.append({
                "phone": sender,
                "name": name,
                "count": cnt,
                "entity_slug": ent_slug,
                "source_slug": src_slug,
            })
            if len(participants) >= MAX_PARTICIPANTS_PER_GROUP:
                break

        if not participants:
            continue

        # Build group concept note block
        lines = [
            "## 👥 Partecipanti & Relazioni (WhatsApp Group Graph)",
            f"- **Gruppo WhatsApp:** `{gname}` (`{gjid}`)",
            f"- **Messaggi totali:** {total_msgs:,} ({str(first_ts)[:10]} → {str(last_ts)[:10]})",
        ]
        grp_src_slug = sources_by_jid.get(gjid)
        if grp_src_slug:
            lines.append(f"- **Nota distillata:** [[sources/{grp_src_slug}|{gname}]]")
        lines.append("")
        lines.append("| Partecipante | Messaggi | Collegamenti |")
        lines.append("|---|---:|---|")
        for p in participants:
            links = []
            if p["entity_slug"]:
                links.append(f"[[entities/{p['entity_slug']}|{p['name']}]]")
                person_groups.setdefault(p["entity_slug"], []).append((group_concept_slug, gname, p["count"]))
                person_meta.setdefault(p["entity_slug"], {"name": p["name"], "phone": p["phone"], "source_slug": p["source_slug"]})
            if p["source_slug"]:
                links.append(f"[[sources/{p['source_slug']}|chat]]")
            link_str = " • ".join(links) if links else p["name"]
            lines.append(f"| {p['name']} | {p['count']:,} | {link_str} |")

        concept_path = os.path.join(WIKI_DIR, "wiki", "concepts", f"{group_concept_slug}.md")
        header = (
            f"---\n"
            f"title: \"Gruppo WhatsApp: {gname}\"\n"
            f"type: concept\n"
            f"category: whatsapp-group\n"
            f"chat_jid: \"{gjid}\"\n"
            f"---\n\n"
            f"# {gname} (Gruppo WhatsApp)"
        )
        if upsert_auto_block(concept_path, "\n".join(lines), default_header=header):
            groups_updated += 1

        # Also add backlink inside the group's distilled source note if it exists
        if grp_src_slug:
            src_path = os.path.join(WIKI_DIR, "wiki", "sources", f"{grp_src_slug}.md")
            if os.path.isfile(src_path):
                p_links = ", ".join(
                    f"[[entities/{p['entity_slug']}|{p['name']}]]"
                    for p in participants
                    if p["entity_slug"]
                )
                src_block = (
                    f"## 👥 Mappa Gruppo\n"
                    f"- **Nodo gruppo:** [[concepts/{group_concept_slug}|{gname}]]\n"
                    + (f"- **Partecipanti principali:** {p_links}" if p_links else "")
                )
                upsert_auto_block(src_path, src_block)

    conn.close()

    # Now weave backlinks into each participant's entity page
    for ent_slug, glist in sorted(person_groups.items()):
        meta = person_meta[ent_slug]
        ent_path = os.path.join(WIKI_DIR, "wiki", "entities", f"{ent_slug}.md")
        is_new = not os.path.exists(ent_path)
        glist_sorted = sorted(glist, key=lambda x: -x[2])
        lines = ["## 👥 Gruppi WhatsApp Condivisi"]
        for gslug, gname, cnt in glist_sorted:
            lines.append(f"- [[concepts/{gslug}|{gname}]] ({cnt:,} messaggi)")
        if meta.get("source_slug"):
            lines.append(f"- Chat diretta: [[sources/{meta['source_slug']}|{meta['name']}]]")

        header = (
            f"---\n"
            f"title: \"{meta['name']}\"\n"
            f"type: entity\n"
            f"whatsapp_phone: \"{meta['phone']}\"\n"
            f"---\n\n"
            f"# {meta['name']}\n\n"
            f"Contatto presente nei gruppi WhatsApp condivisi."
        )
        if upsert_auto_block(ent_path, "\n".join(lines), default_header=header):
            if is_new:
                entities_created += 1
            else:
                entities_updated += 1

    print(
        f"[weave_wa_groups] Done: {len(groups)} groups scanned, {groups_updated} group nodes updated, "
        f"{entities_created} entities created, {entities_updated} entities updated."
    )


if __name__ == "__main__":
    main()
