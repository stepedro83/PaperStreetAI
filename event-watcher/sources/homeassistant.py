"""Home Assistant REST API state/alert monitor source for event-watcher."""
import json
import os
import re
import urllib.request

from triggers import build_ha_prompt

ALERT_ENTITY_RE = re.compile(
    r"(overpower|error_state|water_shortage|leak|smoke|moisture|alarm|picco_notificato)",
    re.IGNORECASE,
)
ALERT_ON_STATES = {"on", "problem", "detected", "error", "unsafe"}


class HomeAssistantSource:
    name = "homeassistant"

    def __init__(self, cfg):
        self.cfg = cfg
        self.ha_url = os.environ.get("HA_URL", "").strip().rstrip("/")
        # Pop token from os.environ immediately so LLM subprocesses never inherit it
        self.ha_token = os.environ.pop("HA_TOKEN", "").strip()
        self.poll_seconds = int(cfg.get("ha_poll_seconds", 60))
        self.watch_entities = set(cfg.get("ha_watch_entities", []))
        self.last_poll_epoch = 0.0

    def _is_configured(self):
        return bool(self.ha_url and self.ha_token and self.ha_token != "CHANGE_ME")

    def _fetch_states(self):
        req = urllib.request.Request(
            f"{self.ha_url}/api/states",
            headers={"Authorization": f"Bearer {self.ha_token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _should_watch(self, entity_id):
        if entity_id in self.watch_entities:
            return True
        if entity_id.startswith(("binary_sensor.", "input_boolean.")) and ALERT_ENTITY_RE.search(entity_id):
            return True
        return False

    def dry_run(self, state):
        if not self._is_configured():
            return {"configured": False, "watched_count": 0}
        try:
            all_states = self._fetch_states()
            watched = [
                {"entity_id": s["entity_id"], "state": s["state"]}
                for s in all_states
                if self._should_watch(s["entity_id"])
            ]
            return {"configured": True, "watched_count": len(watched), "watched": watched[:20]}
        except Exception as e:
            return {"configured": True, "error": str(e)}

    def collect_ready_events(self, state, now_epoch):
        if not self._is_configured():
            return [], False
        if (now_epoch - self.last_poll_epoch) < self.poll_seconds:
            return [], False
        self.last_poll_epoch = now_epoch

        prev = state.setdefault("ha_last_states", {})
        all_states = self._fetch_states()
        ready = []
        dirty = False

        for s in all_states:
            eid = s.get("entity_id", "")
            if not self._should_watch(eid):
                continue
            curr_val = str(s.get("state", "")).lower()
            old_val = prev.get(eid)
            if old_val != curr_val:
                prev[eid] = curr_val
                dirty = True
                # Only trigger on genuine transitions into an alert state (never on first seed)
                if old_val is not None and curr_val in ALERT_ON_STATES:
                    fname = s.get("attributes", {}).get("friendly_name", eid)
                    print(f"[event_watcher] HA alert transition: {eid} ({old_val} -> {curr_val})", flush=True)
                    event_bundle = {
                        "entity_id": eid,
                        "friendly_name": fname,
                        "previous_state": old_val,
                        "current_state": curr_val,
                        "last_changed": s.get("last_changed", ""),
                    }
                    ready.append((f"HA:{fname}", build_ha_prompt(event_bundle, self.cfg)))

        return ready, dirty
