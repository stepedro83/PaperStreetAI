"""Frigate NVR event + snapshot source with presence-aware filtering & known-entities library."""
import datetime
import json
import os
import re
import urllib.request

from triggers import build_frigate_prompt

TRACKED_LABELS = {"person", "car", "package", "dog", "cat"}


def _normalize_plate(plate_text):
    return re.sub(r"[^A-Z0-9]", "", str(plate_text or "").upper())


def _compact_known_entities(known_cfg):
    """Build a compact, prompt-ready summary containing only existing local reference paths."""
    faces = []
    for f in known_cfg.get("known_faces", []):
        refs = [p for p in (f.get("ref_images") or []) if p and os.path.exists(p)]
        faces.append(
            {
                "name": f.get("name", ""),
                "role": f.get("role", "family"),
                "ref_images": refs[:3],
            }
        )
    plates = [
        {
            "name": pl.get("name", ""),
            "plates": pl.get("plates") or [],
            "vehicle": pl.get("vehicle", ""),
        }
        for pl in known_cfg.get("known_plates", [])
    ]
    pets = []
    for pt in known_cfg.get("known_pets", []):
        refs = [p for p in (pt.get("ref_images") or []) if p and os.path.exists(p)]
        pets.append(
            {
                "name": pt.get("name", ""),
                "species": pt.get("species", ""),
                "notes": pt.get("notes", ""),
                "ref_images": refs[:3],
            }
        )
    return {
        "known_faces": faces,
        "known_plates": plates,
        "known_pets": pets,
    }


class FrigateSource:
    name = "frigate"

    def __init__(self, cfg):
        self.cfg = cfg
        self.frigate_url = os.environ.get("FRIGATE_URL", "http://frigate:5000").strip().rstrip("/")
        self.ha_url = os.environ.get("HA_URL", "").strip().rstrip("/")
        self.ha_token = os.environ.get("HA_TOKEN", "").strip()
        self.poll_seconds = int(cfg.get("frigate_poll_seconds", 10))
        self.cooldown_seconds = int(cfg.get("frigate_camera_cooldown_seconds", 180))
        self.car_cooldown_seconds = int(cfg.get("frigate_car_cooldown_seconds", 900))
        self.max_per_day = int(cfg.get("frigate_max_triggers_per_day", 15))
        self.min_score = float(cfg.get("frigate_min_score", 0.65))
        self.settle_seconds = int(cfg.get("frigate_event_settle_seconds", 5))
        self.known_entities_path = cfg.get("frigate_known_entities_path", "")
        self.last_poll_epoch = 0.0
        self._known_cache = None
        self._known_mtime = -1.0
        self._presence_cache = None
        self._presence_epoch = 0.0

    def _load_known_entities(self):
        default_cfg = {
            "presence": {
                "entities": ["person.owner"],
                "suppress_routine_when_home": True,
                "daytime_home_suppress_cameras": ["pool_lens1", "pool_lens2", "gatto"],
                "night_start_hour": 23,
                "night_end_hour": 7,
            },
            "known_faces": [],
            "known_plates": [],
            "known_pets": [],
        }
        path = self.known_entities_path
        if not path or not os.path.exists(path):
            return default_cfg
        try:
            mtime = os.path.getmtime(path)
            if self._known_cache is not None and mtime == self._known_mtime:
                return self._known_cache
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            merged = dict(default_cfg)
            merged.update(data or {})
            pres = dict(default_cfg["presence"])
            pres.update((data or {}).get("presence") or {})
            merged["presence"] = pres
            self._known_cache = merged
            self._known_mtime = mtime
            return merged
        except Exception as e:
            print(f"[event_watcher] Failed loading known_entities ({path}): {e}", flush=True)
            return default_cfg

    def _get_home_presence(self, known_cfg, now_epoch):
        p_cfg = known_cfg.get("presence") or {}
        night_start = int(p_cfg.get("night_start_hour", 23))
        night_end = int(p_cfg.get("night_end_hour", 7))
        hour = datetime.datetime.now().astimezone().hour
        is_night = (hour >= night_start or hour < night_end) if night_start > night_end else (night_start <= hour < night_end)

        if self._presence_cache is not None and (now_epoch - self._presence_epoch) < 30.0:
            cached = dict(self._presence_cache)
            cached["is_night"] = is_night
            return cached

        entities = list(p_cfg.get("entities") or [])
        states = {}
        if self.ha_url and self.ha_token and self.ha_token != "CHANGE_ME" and entities:
            for eid in entities:
                try:
                    req = urllib.request.Request(
                        f"{self.ha_url}/api/states/{eid}",
                        headers={"Authorization": f"Bearer {self.ha_token}"},
                    )
                    with urllib.request.urlopen(req, timeout=3) as resp:
                        payload = json.loads(resp.read().decode("utf-8"))
                    states[eid] = str(payload.get("state") or "unknown").lower()
                except Exception:
                    states[eid] = "unknown"

        vals = list(states.values())
        if any(v == "home" for v in vals):
            owner_home = True
        elif any(v == "not_home" for v in vals):
            owner_home = False
        else:
            owner_home = None

        result = {
            "owner_home": owner_home,
            "is_night": is_night,
            "states": states,
        }
        self._presence_cache = dict(result)
        self._presence_epoch = now_epoch
        return result

    def _extract_recognition(self, ev):
        sub = ev.get("sub_label")
        name = None
        score = None
        if isinstance(sub, (list, tuple)) and sub:
            name = str(sub[0]).strip() if sub[0] else None
            if len(sub) > 1 and sub[1] is not None:
                try:
                    score = float(sub[1])
                except (TypeError, ValueError):
                    score = None
        elif isinstance(sub, str) and sub.strip():
            name = sub.strip()

        data = ev.get("data") or {}
        if not name:
            plate = data.get("recognized_license_plate")
            if isinstance(plate, (list, tuple)) and plate:
                name = str(plate[0]).strip()
            elif isinstance(plate, str) and plate.strip():
                name = plate.strip()
        if not name:
            face = data.get("recognized_face")
            if isinstance(face, (list, tuple)) and face:
                name = str(face[0]).strip()
            elif isinstance(face, str) and face.strip():
                name = face.strip()
        return name, score

    def _match_known_entity(self, label, recognized_name, recognized_score, known_cfg):
        rec_low = (recognized_name or "").strip().lower()
        rec_norm = _normalize_plate(recognized_name)

        if label == "person" and rec_low:
            if recognized_score is not None and recognized_score < 0.75:
                return None
            for f in known_cfg.get("known_faces", []):
                fname = str(f.get("name") or "").strip()
                if fname and fname.lower() == rec_low:
                    return ("face", f)

        if label == "car" and (rec_low or rec_norm):
            for pl in known_cfg.get("known_plates", []):
                pname = str(pl.get("name") or "").strip()
                if pname and pname.lower() == rec_low:
                    return ("plate", pl)
                for pcode in pl.get("plates") or []:
                    norm_p = _normalize_plate(pcode)
                    if norm_p and norm_p == rec_norm:
                        return ("plate", pl)

        if label in {"cat", "dog"}:
            for pt in known_cfg.get("known_pets", []):
                pt_name = str(pt.get("name") or "").strip().lower()
                species = str(pt.get("species") or "").strip().lower()
                if rec_low and pt_name and pt_name == rec_low:
                    return ("pet", pt)
                if species == label and pt.get("auto_suppress_species") and pt.get("suppress_alerts"):
                    return ("pet", pt)

        return None

    def _fetch_events(self, limit=12):
        url = f"{self.frigate_url}/api/events?limit={limit}&has_snapshot=1"
        with urllib.request.urlopen(url, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _download_snapshot(self, event_id):
        url = f"{self.frigate_url}/api/events/{event_id}/snapshot.jpg?bbox=1"
        safe_id = "".join(c for c in str(event_id) if c.isalnum() or c in "-_.")[:64]
        out_path = f"/tmp/frigate_snap_{safe_id}.jpg"
        with urllib.request.urlopen(url, timeout=8) as resp:
            data = resp.read()
        if not data or len(data) < 1000:
            return None
        with open(out_path, "wb") as f:
            f.write(data)
        return out_path

    def dry_run(self, state):
        known_cfg = self._load_known_entities()
        presence = self._get_home_presence(known_cfg, os.times().elapsed)
        compact = _compact_known_entities(known_cfg)
        try:
            events = self._fetch_events(limit=5)
            return {
                "reachable": True,
                "url": self.frigate_url,
                "presence": presence,
                "known_entities": compact,
                "recent_events": len(events),
                "latest": [
                    {
                        "id": e.get("id"),
                        "camera": e.get("camera"),
                        "label": e.get("label"),
                        "sub_label": e.get("sub_label"),
                        "score": round(float(e.get("top_score") or (e.get("data") or {}).get("top_score") or 0), 2),
                    }
                    for e in events[:5]
                ],
            }
        except Exception as e:
            return {
                "reachable": False,
                "url": self.frigate_url,
                "presence": presence,
                "known_entities": compact,
                "error": str(e),
            }

    def collect_ready_events(self, state, now_epoch):
        if (now_epoch - self.last_poll_epoch) < self.poll_seconds:
            return [], False
        self.last_poll_epoch = now_epoch

        try:
            events = self._fetch_events(limit=12)
        except Exception:
            # Frigate may be disabled (--profile nvr off); stay silent
            return [], False

        seen_list = state.setdefault("frigate_seen_ids", [])
        seen_set = set(seen_list)
        cooldowns = state.setdefault("frigate_camera_cooldowns", {})

        # First run: seed existing events silently without notifying historical items
        if not state.get("frigate_seeded"):
            for ev in events:
                eid = ev.get("id")
                if eid and eid not in seen_set:
                    seen_list.append(eid)
                    seen_set.add(eid)
            state["frigate_seen_ids"] = seen_list[-200:]
            state["frigate_seeded"] = True
            return [], True

        known_cfg = self._load_known_entities()
        presence = self._get_home_presence(known_cfg, now_epoch)
        p_cfg = known_cfg.get("presence") or {}
        home_suppress_cams = set(p_cfg.get("daytime_home_suppress_cameras") or [])
        compact_known = _compact_known_entities(known_cfg)

        ready = []
        dirty = False

        # Process oldest-first among new events
        for ev in reversed(events):
            eid = ev.get("id")
            if not eid or eid in seen_set:
                continue

            start_ts = float(ev.get("start_time") or now_epoch)
            # Let active events settle briefly so Frigate face/LPR sub_labels and clean snapshots finalize
            if ev.get("end_time") is None and (now_epoch - start_ts) < self.settle_seconds:
                continue

            seen_list.append(eid)
            seen_set.add(eid)
            dirty = True

            label = str(ev.get("label") or "").lower()
            if label not in TRACKED_LABELS:
                continue
            score = float(ev.get("top_score") or (ev.get("data") or {}).get("top_score") or 0.0)
            if score < self.min_score:
                continue

            camera = str(ev.get("camera") or "unknown")
            rec_name, rec_score = self._extract_recognition(ev)

            # Tier 1: Deterministic zero-token suppression for known faces/plates/pets
            matched = self._match_known_entity(label, rec_name, rec_score, known_cfg)
            if matched is not None:
                m_kind, m_obj = matched
                if m_obj.get("suppress_alerts", True):
                    print(
                        f"[event_watcher] Frigate suppressed known {m_kind} "
                        f"({m_obj.get('name')}) on {camera}",
                        flush=True,
                    )
                    continue

            # Tier 1b: Suppress routine daytime backyard/garden activity when owner is at home
            if (
                presence.get("owner_home") is True
                and not presence.get("is_night")
                and p_cfg.get("suppress_routine_when_home", True)
                and camera in home_suppress_cams
                and label in {"person", "car", "dog", "cat"}
            ):
                print(
                    f"[event_watcher] Frigate suppressed daytime home event on {camera} ({label})",
                    flush=True,
                )
                continue

            cd_key = f"{camera}:{label}"
            cd_window = self.car_cooldown_seconds if label == "car" else self.cooldown_seconds
            last_cam_ts = float(cooldowns.get(cd_key, cooldowns.get(camera, 0.0)))
            if (now_epoch - last_cam_ts) < cd_window:
                print(f"[event_watcher] Frigate cooldown active for {cd_key}, skipping.", flush=True)
                continue

            # Dedicated Frigate daily cap so cameras NEVER starve WhatsApp/Gmail/AI triggers
            f_ts = [t for t in state.get("frigate_trigger_timestamps", []) if now_epoch - t < 86400]
            state["frigate_trigger_timestamps"] = f_ts
            if len(f_ts) >= self.max_per_day:
                print(f"[event_watcher] Frigate daily cap reached ({len(f_ts)}/{self.max_per_day}), skipping {cd_key}.", flush=True)
                continue

            snap_path = None
            try:
                snap_path = self._download_snapshot(eid)
            except Exception as e:
                print(f"[event_watcher] Frigate snapshot download failed ({eid}): {e}", flush=True)
            if not snap_path:
                continue

            cooldowns[cd_key] = now_epoch
            state["frigate_trigger_timestamps"].append(now_epoch)
            local_time = datetime.datetime.fromtimestamp(start_ts).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
            bundle = {
                "event_id": eid,
                "camera": camera,
                "label": label,
                "recognized_name": rec_name,
                "recognized_score": round(rec_score, 3) if rec_score is not None else None,
                "score_pct": round(score * 100),
                "zones": ev.get("zones") or [],
                "timestamp": local_time,
                "snapshot_path": snap_path,
                "presence": presence,
                "known_entities": compact_known,
            }
            print(
                f"[event_watcher] Frigate vision review queued: {camera} -> {label} "
                f"({bundle['score_pct']}%, home={presence.get('owner_home')}, rec={rec_name})",
                flush=True,
            )
            ready.append((f"Frigate:{camera}:{label}", build_frigate_prompt(bundle, self.cfg)))

        if dirty:
            state["frigate_seen_ids"] = seen_list[-200:]

        return ready, dirty
