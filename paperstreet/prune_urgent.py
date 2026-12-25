#!/usr/bin/env python3
"""Auto-prune expired and duplicate entries in wiki/syntheses/urgent-action-items.md.

Rules (zero-token, deterministic):
- Extracts all dates in each `- [ ]` item (`YYYY-MM-DD`, `YYYY-MM`, or `DD/MM/YYYY`).
  - For `YYYY-MM` without a day, uses the last day of that month.
  - When multiple dates appear (e.g. date range or "created X ... entro Y"), uses
    the LATEST date as the item's effective expiration date.
- Items whose effective date is older than `--grace-days` (default: 2 days)
  before today are automatically removed (all details remain in wiki/sources/).
- Completed `- [x]` items and duplicate open items (normalized text) are removed.
- Remaining open items are sorted chronologically (soonest first, undated last)
  and frontmatter `updated:` is refreshed when changes are written.
"""
from __future__ import annotations

import argparse
import calendar
import datetime
import os
import re
from pathlib import Path

HOME = os.path.expanduser("~")
WIKI_DIR = Path(os.environ.get("WIKI_DIR", os.path.join(HOME, "knowledge-wiki")))
URGENT_REL = Path("wiki/syntheses/urgent-action-items.md")

RE_ISO_FULL = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
RE_ISO_MONTH = re.compile(r"\b(20\d{2})-(\d{2})\b(?!-\d{2})")
RE_DMY = re.compile(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b")


def _extract_effective_date(line: str) -> datetime.date | None:
    dates: list[datetime.date] = []
    for y, m, d in RE_ISO_FULL.findall(line):
        try:
            dates.append(datetime.date(int(y), int(m), int(d)))
        except ValueError:
            pass
    for y, m in RE_ISO_MONTH.findall(line):
        try:
            yi, mi = int(y), int(m)
            last_day = calendar.monthrange(yi, mi)[1]
            dates.append(datetime.date(yi, mi, last_day))
        except ValueError:
            pass
    for d, m, y in RE_DMY.findall(line):
        try:
            dates.append(datetime.date(int(y), int(m), int(d)))
        except ValueError:
            pass
    return max(dates) if dates else None


def _normalize_for_dedup(item_text: str) -> str:
    # Strip Voice Note wrapper prefixes and markdown punctuation for dedup comparison
    s = re.sub(r"^\*\*20\d{2}-\d{2}-\d{2}[^*]*\*\*\s*\[Voice Note[^\]]*\]:\s*", "", item_text)
    s = re.sub(r"^-\s*\[[ xX]\]\s*", "", s)
    s = re.sub(r"\W+", " ", s.lower()).strip()
    return s[:120]


def prune_urgent_file(
    wiki_dir: Path = WIKI_DIR,
    grace_days: int = 2,
    dry_run: bool = False,
    today: datetime.date | None = None,
) -> dict:
    path = wiki_dir / URGENT_REL
    if not path.is_file():
        return {"changed": False, "kept": 0, "pruned": 0, "deduped": 0}

    today = today or datetime.date.today()
    cutoff = today - datetime.timedelta(days=grace_days)

    raw = path.read_text(encoding="utf-8", errors="ignore")
    lines = raw.splitlines()

    # Preserve frontmatter and heading
    header_lines: list[str] = []
    body_lines: list[str] = []
    in_frontmatter = False
    fm_done = False
    for idx, line in enumerate(lines):
        if idx == 0 and line.strip() == "---":
            in_frontmatter = True
            header_lines.append(line)
            continue
        if in_frontmatter:
            if line.strip() == "---":
                in_frontmatter = False
                fm_done = True
            header_lines.append(line)
            continue
        if not fm_done and line.startswith("# "):
            header_lines.append(line)
            fm_done = True
            continue
        if fm_done and not body_lines and (line.strip() == "" or line.startswith("# ")):
            header_lines.append(line)
            continue
        body_lines.append(line)

    kept: list[tuple[datetime.date, int, str]] = []
    seen_keys: set[str] = set()
    pruned = 0
    deduped = 0

    for idx, line in enumerate(body_lines):
        s = line.strip()
        if not s:
            continue
        if s.startswith("- [x] ") or s.startswith("- [X] "):
            pruned += 1
            continue
        if not s.startswith("- [ ] "):
            continue

        item_body = s[6:].strip()
        # Unwrap accidental nested `- [ ]` from voice note dumps
        if "[Voice Note" in item_body and "- [ ] " in item_body:
            item_body = item_body.split("- [ ] ", 1)[1].strip()
            s = f"- [ ] {item_body}"

        norm = _normalize_for_dedup(item_body)
        if norm in seen_keys:
            deduped += 1
            continue

        eff_date = _extract_effective_date(item_body)
        if eff_date is not None and eff_date < cutoff:
            pruned += 1
            continue

        seen_keys.add(norm)
        sort_date = eff_date or datetime.date(9999, 12, 31)
        kept.append((sort_date, idx, s))

    kept.sort(key=lambda t: (t[0], t[1]))

    # Rebuild frontmatter with updated date if changed
    new_header: list[str] = []
    for h in header_lines:
        if h.startswith("updated:"):
            new_header.append(f'updated: "{today.isoformat()}"')
        else:
            new_header.append(h)

    if not any(h.startswith("# ") for h in new_header):
        new_header.extend(["", "# Urgent Action Items", ""])
    elif new_header and new_header[-1].strip() != "":
        new_header.append("")

    new_lines = new_header + [t[2] for t in kept]
    new_text = "\n".join(new_lines).rstrip() + "\n"
    changed = (new_text != raw)

    if changed and not dry_run:
        path.write_text(new_text, encoding="utf-8")

    return {
        "changed": changed,
        "kept": len(kept),
        "pruned": pruned,
        "deduped": deduped,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Auto-prune expired items in urgent-action-items.md")
    ap.add_argument("--grace-days", type=int, default=2, help="Days after item date before pruning (default: 2)")
    ap.add_argument("--dry-run", action="store_true", help="Report changes without writing")
    args = ap.parse_args()

    res = prune_urgent_file(grace_days=args.grace_days, dry_run=args.dry_run)
    print(f"[prune-urgent] kept={res['kept']} pruned={res['pruned']} deduped={res['deduped']} changed={res['changed']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
