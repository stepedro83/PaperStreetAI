#!/usr/bin/env python3
"""Zero-token Tidal -> Lidarr sync using Music Assistant's synced library.db (read-only).

Reads Tidal items directly from Music Assistant's SQLite store (no extra OAuth needed!):
  - Default scope: `in_library = 1` Tidal albums (album, ep, live, soundtrack; excludes singles
    unless `--include-singles` is passed).
  - Deduplicates against Lidarr's existing artists & albums (MusicBrainz ID first, then
    normalized title fallback). Never downloads full artist discographies: new artists are
    added with `monitor="none"` and only the saved Tidal album(s) are monitored & searched.
  - Strictly idempotent via `~/.config/paperstreet-watcher/tidal_lidarr_state.json`.

Usage:
  python3 tidal_lidarr_sync.py --dry-run
  python3 tidal_lidarr_sync.py --apply
  python3 tidal_lidarr_sync.py --apply --include-singles --notify
  python3 tidal_lidarr_sync.py --apply --include-artists   # also add saved Tidal artists (monitor=all)
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

MA_DB_DEFAULT = os.environ.get("MA_DB_PATH", "/home/paperstreet/ma-store/library.db")
MA_DB_PATH = os.environ.get("MA_DB_PATH", MA_DB_DEFAULT)
LIDARR_URL = os.environ.get("LIDARR_URL", "http://lidarr:8686").rstrip("/")
KEYS_PATH = Path(
    os.environ.get(
        "ARR_KEYS_PATH",
        os.path.join(
            os.environ.get("WATCHER_CONFIG_DIR", os.path.expanduser("~/.config/paperstreet-watcher")),
            "arr_keys.json",
        ),
    )
)
STATE_PATH = Path(
    os.environ.get(
        "TIDAL_LIDARR_STATE_PATH",
        os.path.join(
            os.environ.get("WATCHER_CONFIG_DIR", os.path.expanduser("~/.config/paperstreet-watcher")),
            "tidal_lidarr_state.json",
        ),
    )
)
NOTIFY_SCRIPT = os.environ.get(
    "NOTIFY_SCRIPT",
    "/home/paperstreet/app/telegram-bridge/notify.py",
)

EDITION_NOISE_RE = re.compile(
    r"\s*[\(\[]"
    r"[^)\]]*\b("
    r"deluxe|expanded|remaster(?:ed)?|anniversary|edition|special|bonus|collector|mono|stereo|"
    r"super\s+deluxe|reissue|explicit|clean|version|mix|live|original|ost|soundtrack|flac|hi-?res|"
    r"24\s*bit|16\s*bit|\d{4}"
    r")\b[^)\]]*"
    r"[\)\]]",
    re.I,
)
SKIP_ARTIST_NAMES = {"various artists", "morning coffee playlist"}


def norm(text: str, strip_edition: bool = False) -> str:
    s = str(text or "").strip()
    if strip_edition:
        s = EDITION_NOISE_RE.sub("", s)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().replace("&", " and ").replace("+", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def norm_artist(text: str) -> str:
    return re.sub(r"^the\s+", "", norm(text))


def load_lidarr_key() -> str:
    env_key = os.environ.get("LIDARR_API_KEY", "").strip()
    if env_key:
        return env_key
    if KEYS_PATH.is_file():
        data = json.loads(KEYS_PATH.read_text(encoding="utf-8"))
        if data.get("lidarr"):
            return str(data["lidarr"]).strip()
    raise RuntimeError(f"Missing Lidarr API key (checked LIDARR_API_KEY and {KEYS_PATH})")


def lidarr_req(api_key: str, path: str, method: str = "GET", payload: Any = None, timeout: int = 30) -> Any:
    url = f"{LIDARR_URL}/api/v1{path}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"X-Api-Key": api_key, "Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore")[:400]
        raise RuntimeError(f"Lidarr {method} {path} -> HTTP {exc.code}: {body}") from exc


def load_state() -> dict[str, Any]:
    if STATE_PATH.is_file():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"synced_album_keys": {}, "synced_artist_keys": {}, "last_run": None}


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE_PATH)


def read_tidal_library(
    ma_db_path: str,
    include_singles: bool = False,
    include_artists: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not os.path.isfile(ma_db_path):
        raise FileNotFoundError(f"Music Assistant DB not found: {ma_db_path}")

    con = sqlite3.connect(f"file:{ma_db_path}?mode=ro&immutable=1", uri=True)
    try:
        allowed_types = ("album", "ep", "live", "soundtrack", "single") if include_singles else ("album", "ep", "live", "soundtrack")
        placeholders = ",".join("?" for _ in allowed_types)
        album_rows = con.execute(
            f"""
            SELECT DISTINCT
                a.item_id,
                a.name,
                a.year,
                COALESCE(a.album_type, 'album'),
                pm.provider_item_id,
                EXISTS (
                    SELECT 1 FROM provider_mappings p2
                    WHERE p2.media_type='album' AND p2.item_id=a.item_id AND p2.provider_domain='filesystem_local'
                ) AS is_local
            FROM albums a
            JOIN provider_mappings pm
              ON pm.media_type='album' AND pm.item_id=a.item_id
             AND pm.provider_domain='tidal' AND pm.in_library=1
            WHERE COALESCE(a.album_type, 'album') IN ({placeholders})
            ORDER BY a.name ASC
            """,
            allowed_types,
        ).fetchall()

        albums: list[dict[str, Any]] = []
        seen_ma_album_ids: set[int] = set()
        for item_id, name, year, album_type, tidal_id, is_local in album_rows:
            if item_id in seen_ma_album_ids:
                continue
            seen_ma_album_ids.add(item_id)
            artist_rows = con.execute(
                """
                SELECT ar.item_id, ar.name,
                       (SELECT eid.external_id FROM external_id_lookup eid
                        WHERE eid.media_type='artist' AND eid.item_id=ar.item_id
                          AND eid.external_id_type='musicbrainz_artistid' LIMIT 1) AS mbid
                FROM album_artists aa
                JOIN artists ar ON ar.item_id = aa.artist_id
                WHERE aa.album_id = ?
                ORDER BY ar.item_id ASC
                """,
                (item_id,),
            ).fetchall()
            if not artist_rows:
                continue
            primary_artist_name = str(artist_rows[0][1] or "").strip()
            if not primary_artist_name or norm(primary_artist_name) in SKIP_ARTIST_NAMES:
                continue
            rg_mbid = con.execute(
                """
                SELECT external_id FROM external_id_lookup
                WHERE media_type='album' AND item_id=? AND external_id_type='musicbrainz_releasegroupid'
                LIMIT 1
                """,
                (item_id,),
            ).fetchone()
            albums.append(
                {
                    "ma_id": item_id,
                    "tidal_id": str(tidal_id or ""),
                    "title": str(name or "").strip(),
                    "year": year,
                    "album_type": str(album_type),
                    "is_local_ma": bool(is_local),
                    "artist_name": primary_artist_name,
                    "artist_mbid": str(artist_rows[0][2] or "").strip(),
                    "release_group_mbid": str(rg_mbid[0] if rg_mbid else "").strip(),
                }
            )

        artists: list[dict[str, Any]] = []
        if include_artists:
            a_rows = con.execute(
                """
                SELECT DISTINCT
                    a.item_id,
                    a.name,
                    pm.provider_item_id,
                    (SELECT eid.external_id FROM external_id_lookup eid
                     WHERE eid.media_type='artist' AND eid.item_id=a.item_id
                       AND eid.external_id_type='musicbrainz_artistid' LIMIT 1) AS mbid
                FROM artists a
                JOIN provider_mappings pm
                  ON pm.media_type='artist' AND pm.item_id=a.item_id
                 AND pm.provider_domain='tidal' AND pm.in_library=1
                ORDER BY a.name ASC
                """
            ).fetchall()
            seen_a: set[int] = set()
            for item_id, name, tidal_id, mbid in a_rows:
                if item_id in seen_a:
                    continue
                seen_a.add(item_id)
                aname = str(name or "").strip()
                if not aname or norm(aname) in SKIP_ARTIST_NAMES:
                    continue
                artists.append(
                    {
                        "ma_id": item_id,
                        "tidal_id": str(tidal_id or ""),
                        "name": aname,
                        "mbid": str(mbid or "").strip(),
                    }
                )
        return albums, artists
    finally:
        con.close()


def _send_telegram(msg: str) -> None:
    if os.path.isfile(NOTIFY_SCRIPT):
        subprocess.run(["python3", NOTIFY_SCRIPT, "--send", msg], timeout=20, check=False)


def _match_album_in_list(target_title: str, target_rg_mbid: str, lidarr_albums: list[dict[str, Any]]) -> dict[str, Any] | None:
    if target_rg_mbid:
        for alb in lidarr_albums:
            if alb.get("foreignAlbumId") == target_rg_mbid:
                return alb
    t_exact = norm(target_title)
    t_clean = norm(target_title, strip_edition=True)
    for alb in lidarr_albums:
        if norm(alb.get("title", "")) == t_exact:
            return alb
    if t_clean:
        for alb in lidarr_albums:
            if norm(alb.get("title", ""), strip_edition=True) == t_clean:
                return alb
    return None


def _lookup_artist(api_key: str, name: str, mbid: str) -> dict[str, Any] | None:
    terms = []
    if mbid:
        terms.append(f"lidarr:{mbid}")
    terms.append(name)
    n_target = norm_artist(name)
    for term in terms:
        encoded = urllib.parse.quote(term)
        res = lidarr_req(api_key, f"/artist/lookup?term={encoded}")
        if not isinstance(res, list) or not res:
            continue
        if term.startswith("lidarr:"):
            return res[0]
        for cand in res:
            if norm_artist(cand.get("artistName", "")) == n_target:
                return cand
        # Secondary safe match: only when lengths are close (>=70% overlap)
        for cand in res:
            nc = norm_artist(cand.get("artistName", ""))
            if not nc or len(n_target) < 5:
                continue
            shorter, longer = (nc, n_target) if len(nc) <= len(n_target) else (n_target, nc)
            if longer.startswith(shorter) and len(shorter) >= int(len(longer) * 0.7):
                return cand
        # Never blindly pick an unrelated fuzzy artist (e.g. parody orchestra or generic prefix)
        return None
    return None


def _ensure_artist(
    api_key: str,
    artist_name: str,
    artist_mbid: str,
    artist_by_mbid: dict[str, dict[str, Any]],
    artist_by_norm: dict[str, dict[str, Any]],
    root_folder: str,
    quality_id: int,
    metadata_id: int,
    apply: bool,
    monitor_mode: str = "none",
) -> tuple[dict[str, Any] | None, str]:
    existing = (artist_mbid and artist_by_mbid.get(artist_mbid)) or artist_by_norm.get(norm_artist(artist_name))
    if existing:
        return existing, "existing"

    cand = _lookup_artist(api_key, artist_name, artist_mbid)
    if not cand:
        return None, "artist_not_found"
    # Double-check against existing Lidarr artists by resolved foreignArtistId
    fid = str(cand.get("foreignArtistId") or "")
    if fid and fid in artist_by_mbid:
        return artist_by_mbid[fid], "existing"

    if not apply:
        return cand, "would_add_artist"

    payload = dict(cand)
    payload["rootFolderPath"] = root_folder
    payload["qualityProfileId"] = quality_id
    payload["metadataProfileId"] = metadata_id
    payload["monitored"] = True
    payload["monitorNewItems"] = "all" if monitor_mode == "all" else "none"
    payload["addOptions"] = {
        "monitor": monitor_mode,
        "searchForMissingAlbums": monitor_mode == "all",
    }
    created = lidarr_req(api_key, "/artist", method="POST", payload=payload)
    if created.get("foreignArtistId"):
        artist_by_mbid[created["foreignArtistId"]] = created
    artist_by_norm[norm_artist(created.get("artistName", artist_name))] = created
    # Brief wait so Lidarr populates the new artist's album rows
    time.sleep(2.5)
    return created, "added_artist"


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Music Assistant Tidal library to Lidarr (zero-token)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview changes without modifying Lidarr (default)")
    mode.add_argument("--apply", action="store_true", help="Actually add/monitor albums and trigger AlbumSearch in Lidarr")
    parser.add_argument("--include-singles", action="store_true", help="Also include Tidal single releases")
    parser.add_argument("--include-artists", action="store_true", help="Also add saved Tidal artists with full monitoring")
    parser.add_argument("--notify", action="store_true", help="Send Telegram summary if new items were added")
    parser.add_argument("--no-search", action="store_true", help="Monitor albums in Lidarr without triggering AlbumSearch")
    parser.add_argument("--ma-db", default=MA_DB_PATH, help="Path to Music Assistant library.db")
    parser.add_argument("--json", action="store_true", help="Print JSON summary")
    args = parser.parse_args()

    apply = bool(args.apply)
    api_key = load_lidarr_key()
    state = load_state()

    root_folders = lidarr_req(api_key, "/rootfolder")
    if not root_folders:
        raise RuntimeError("No root folder configured in Lidarr")
    rf = root_folders[0]
    root_path = rf["path"]
    quality_id = int(rf.get("defaultQualityProfileId") or 1)
    metadata_id = int(rf.get("defaultMetadataProfileId") or 1)

    tidal_albums, tidal_artists = read_tidal_library(
        args.ma_db,
        include_singles=args.include_singles,
        include_artists=args.include_artists,
    )

    lidarr_artists = lidarr_req(api_key, "/artist")
    lidarr_albums_all = lidarr_req(api_key, "/album")

    artist_by_mbid: dict[str, dict[str, Any]] = {}
    artist_by_norm: dict[str, dict[str, Any]] = {}
    for a in lidarr_artists:
        fid = str(a.get("foreignArtistId") or "")
        if fid:
            artist_by_mbid[fid] = a
        artist_by_norm[norm_artist(a.get("artistName", ""))] = a

    albums_by_artist: dict[int, list[dict[str, Any]]] = {}
    album_by_rg: dict[str, dict[str, Any]] = {}
    for alb in lidarr_albums_all:
        aid = alb.get("artistId")
        if aid is not None:
            albums_by_artist.setdefault(int(aid), []).append(alb)
        frg = str(alb.get("foreignAlbumId") or "")
        if frg:
            album_by_rg[frg] = alb

    report: dict[str, Any] = {
        "mode": "apply" if apply else "dry-run",
        "ma_db": args.ma_db,
        "tidal_albums_scanned": len(tidal_albums),
        "already_local_ma": [],
        "already_have_lidarr": [],
        "already_monitored_lidarr": [],
        "new_artists_added": [],
        "albums_to_search": [],
        "unmatched_albums": [],
        "skipped_previously_synced": 0,
        "artists_added": [],
    }
    search_album_ids: list[int] = []
    synced_album_keys = state.setdefault("synced_album_keys", {})

    for ta in tidal_albums:
        key = ta["release_group_mbid"] or ta["tidal_id"] or f"{norm(ta['artist_name'])}::{norm(ta['title'])}"
        label = f"{ta['artist_name']} — {ta['title']}" + (f" ({ta['year']})" if ta.get("year") else "")
        if ta["is_local_ma"]:
            report["already_local_ma"].append(label)
            continue
        if apply and key in synced_album_keys:
            report["skipped_previously_synced"] += 1
            continue

        # Fast path: exact release-group MBID already in Lidarr
        matched_alb = album_by_rg.get(ta["release_group_mbid"]) if ta["release_group_mbid"] else None
        artist_obj = None
        artist_status = "existing"

        if not matched_alb:
            artist_obj, artist_status = _ensure_artist(
                api_key,
                ta["artist_name"],
                ta["artist_mbid"],
                artist_by_mbid,
                artist_by_norm,
                root_path,
                quality_id,
                metadata_id,
                apply=apply,
                monitor_mode="none",
            )
            if artist_status == "would_add_artist" and artist_obj:
                if f"{artist_obj.get('artistName')}" not in report["new_artists_added"]:
                    report["new_artists_added"].append(artist_obj.get("artistName"))
                report["albums_to_search"].append(f"[NEW ARTIST] {label}")
                continue
            if artist_status == "added_artist" and artist_obj:
                report["new_artists_added"].append(artist_obj.get("artistName"))
                # Refresh this artist's albums from Lidarr
                aid = int(artist_obj["id"])
                fetched = lidarr_req(api_key, f"/album?artistId={aid}")
                if isinstance(fetched, list):
                    albums_by_artist[aid] = fetched
                    for falb in fetched:
                        if falb.get("foreignAlbumId"):
                            album_by_rg[falb["foreignAlbumId"]] = falb
            if not artist_obj or "id" not in artist_obj:
                report["unmatched_albums"].append(f"{label} ({artist_status})")
                continue
            aid = int(artist_obj["id"])
            matched_alb = _match_album_in_list(ta["title"], ta["release_group_mbid"], albums_by_artist.get(aid, []))

        if not matched_alb:
            report["unmatched_albums"].append(f"{label} (album_not_found_in_lidarr)")
            continue

        stats = matched_alb.get("statistics") or {}
        pct = float(stats.get("percentOfTracks") or 0.0)
        tcnt = int(stats.get("trackFileCount") or 0)
        if pct >= 100.0 or (tcnt > 0 and pct >= 85.0):
            report["already_have_lidarr"].append(label)
            if apply:
                synced_album_keys[key] = {"status": "have", "album_id": matched_alb["id"], "label": label}
            continue

        if matched_alb.get("monitored"):
            report["already_monitored_lidarr"].append(label)
            if apply:
                synced_album_keys[key] = {"status": "monitored", "album_id": matched_alb["id"], "label": label}
            continue

        report["albums_to_search"].append(label)
        if apply:
            upd = dict(matched_alb)
            upd["monitored"] = True
            lidarr_req(api_key, f"/album/{matched_alb['id']}", method="PUT", payload=upd)
            search_album_ids.append(int(matched_alb["id"]))
            synced_album_keys[key] = {"status": "queued", "album_id": matched_alb["id"], "label": label}

    if apply and search_album_ids and not args.no_search:
        lidarr_req(api_key, "/command", method="POST", payload={"name": "AlbumSearch", "albumIds": search_album_ids})

    if args.include_artists and tidal_artists:
        synced_artist_keys = state.setdefault("synced_artist_keys", {})
        for ar in tidal_artists:
            akey = ar["mbid"] or ar["tidal_id"] or norm(ar["name"])
            if apply and akey in synced_artist_keys:
                continue
            a_obj, a_st = _ensure_artist(
                api_key,
                ar["name"],
                ar["mbid"],
                artist_by_mbid,
                artist_by_norm,
                root_path,
                quality_id,
                metadata_id,
                apply=apply,
                monitor_mode="all",
            )
            if a_st in ("would_add_artist", "added_artist") and a_obj:
                report["artists_added"].append(a_obj.get("artistName", ar["name"]))
            if apply and a_st in ("existing", "added_artist"):
                synced_artist_keys[akey] = {"name": ar["name"], "status": a_st}

    if apply:
        state["last_run"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        save_state(state)

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"=== Tidal -> Lidarr Sync ({report['mode']}) ===")
        print(f"Tidal library albums scanned:     {report['tidal_albums_scanned']}")
        print(f"Already local (MA filesystem):    {len(report['already_local_ma'])}")
        print(f"Already downloaded (Lidarr):      {len(report['already_have_lidarr'])}")
        print(f"Already monitored (Lidarr):       {len(report['already_monitored_lidarr'])}")
        if report["skipped_previously_synced"]:
            print(f"Skipped (previously synced):      {report['skipped_previously_synced']}")
        print(f"New artists ({'added' if apply else 'would add'}):            {len(report['new_artists_added'])}")
        for a in report["new_artists_added"]:
            print(f"  + artist: {a}")
        print(f"Albums ({'monitored+searched' if apply and not args.no_search else 'would monitor+search'}): {len(report['albums_to_search'])}")
        for item in report["albums_to_search"]:
            print(f"  + album:  {item}")
        if report["unmatched_albums"]:
            print(f"Unmatched (manual check):         {len(report['unmatched_albums'])}")
            for u in report["unmatched_albums"]:
                print(f"  ? {u}")
        if report["artists_added"]:
            print(f"Saved Tidal artists added:        {len(report['artists_added'])}")

    if args.notify and apply and (report["albums_to_search"] or report["artists_added"]):
        lines = [f"🎵 **Tidal → Lidarr Sync**: aggiunti **{len(report['albums_to_search'])}** nuovi album (ricerca avviata)."]
        for item in report["albums_to_search"][:10]:
            lines.append(f"- {item}")
        if len(report["albums_to_search"]) > 10:
            lines.append(f"- ... e altri {len(report['albums_to_search']) - 10}")
        _send_telegram("\n".join(lines))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
