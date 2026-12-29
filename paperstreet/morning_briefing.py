#!/usr/bin/env python3
"""Zero-token Morning Briefing (daily wake-up Telegram summary) for paperstreet-ai.

Combines:
  1. Today's & upcoming 7-day Google Calendar events (Calendar REST API)
  2. Open urgent items from wiki/syntheses/urgent-action-items.md
  3. Upcoming deadlines from wiki/syntheses/timeline-and-appointments.md
  4. Optional Home Assistant quick status (if HA_URL + HA_TOKEN configured)

Sends a concise, HTML-formatted morning message via telegram-bridge/notify.py.
"""
import argparse
import datetime
import glob
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~")
HOMELAB_DIR = os.environ.get("HOMELAB_DIR", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WIKI_DIR = os.environ.get("WIKI_DIR", os.path.join(HOME, "knowledge-wiki"))
NOTIFY_SCRIPT = os.environ.get("NOTIFY_SCRIPT", os.path.join(HOMELAB_DIR, "telegram-bridge", "notify.py"))
HA_URL = os.environ.get("HA_URL", "").strip().rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN", "").strip()


def get_google_token():
    cred_dir = os.path.join(HOME, ".google_workspace_mcp", "credentials")
    user_email = os.environ.get("USER_EMAIL", "").strip()
    creds_path = os.path.join(cred_dir, f"{user_email}.json") if user_email else ""
    if not creds_path or not os.path.isfile(creds_path):
        cands = sorted(glob.glob(os.path.join(cred_dir, "*@*.json")))
        creds_path = cands[0] if cands else ""
    if not creds_path or not os.path.isfile(creds_path):
        return None
    try:
        with open(creds_path, "r", encoding="utf-8") as f:
            creds = json.load(f)
        token = creds.get("token")
        expiry_str = creds.get("expiry")
        needs_refresh = not token
        if expiry_str and not needs_refresh:
            try:
                exp = datetime.datetime.fromisoformat(expiry_str.replace("Z", "+00:00"))
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=datetime.timezone.utc)
                if exp <= datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=90):
                    needs_refresh = True
            except Exception:
                needs_refresh = True
        if needs_refresh and creds.get("refresh_token"):
            payload = urllib.parse.urlencode({
                "client_id": creds["client_id"],
                "client_secret": creds["client_secret"],
                "refresh_token": creds["refresh_token"],
                "grant_type": "refresh_token",
            }).encode("utf-8")
            req = urllib.request.Request(
                creds.get("token_uri", "https://oauth2.googleapis.com/token"),
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                ref = json.loads(resp.read().decode("utf-8"))
            token = ref["access_token"]
            creds["token"] = token
            creds["expiry"] = (
                datetime.datetime.now(datetime.timezone.utc)
                + datetime.timedelta(seconds=int(ref.get("expires_in", 3600)))
            ).isoformat()
            with open(creds_path, "w", encoding="utf-8") as f:
                json.dump(creds, f, indent=2)
            os.chmod(creds_path, 0o600)
        return token
    except Exception:
        return None


def fetch_calendar_events(days=7):
    token = get_google_token()
    if not token:
        return [], []
    now = datetime.datetime.now().astimezone()
    start_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end_window = start_today + datetime.timedelta(days=days)
    params = urllib.parse.urlencode({
        "timeMin": start_today.isoformat(),
        "timeMax": end_window.isoformat(),
        "singleEvents": "true",
        "orderBy": "startTime",
        "maxResults": 30,
    })
    url = f"https://www.googleapis.com/calendar/v3/calendars/primary/events?{params}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return [], []

    today_str = now.strftime("%Y-%m-%d")
    today_events, upcoming_events = [], []
    is_it = (os.environ.get("WIKI_LANGUAGE") or "English").strip().lower().startswith("it")
    for ev in data.get("items") or []:
        summary = (ev.get("summary") or ("(senza titolo)" if is_it else "(untitled)")).strip()
        start = ev.get("start") or {}
        raw_dt = start.get("dateTime") or start.get("date") or ""
        loc = (ev.get("location") or "").strip()
        if "T" in raw_dt:
            day = raw_dt[:10]
            hhmm = raw_dt[11:16]
            label = f"`{hhmm}` **{summary}**" + (f" ({loc})" if loc else "")
        else:
            day = raw_dt[:10]
            all_day_lbl = "tutto il giorno" if is_it else "all day"
            label = f"**{summary}** *({all_day_lbl})*" + (f" ({loc})" if loc else "")
        if day == today_str:
            today_events.append(label)
        else:
            upcoming_events.append(f"`{day}` {label}")
    return today_events, upcoming_events[:6]


def read_open_todos(rel_path, limit=6):
    p = os.path.join(WIKI_DIR, rel_path)
    if not os.path.isfile(p):
        return []
    items = []
    with open(p, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            s = line.strip()
            if s.startswith("- [ ] "):
                clean = re.sub(r"\[\[([^\]]+)\]\]", r"\1", s[6:]).strip()
                items.append(clean[:140])
                if len(items) >= limit:
                    break
    return items


def fetch_ha_quick_status():
    if not HA_URL or not HA_TOKEN or HA_TOKEN == "CHANGE_ME":
        return []
    try:
        req = urllib.request.Request(
            f"{HA_URL}/api/states",
            headers={"Authorization": f"Bearer {HA_TOKEN}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            states = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return []

    notes = []
    for s in states:
        eid = s.get("entity_id", "")
        st = s.get("state", "")
        attrs = s.get("attributes") or {}
        name = attrs.get("friendly_name") or eid
        if eid.startswith("binary_sensor.") and any(k in eid.lower() for k in ("alarm", "leak", "smoke", "error", "overpower")):
            if st in ("on", "problem", "detected", "error"):
                notes.append(f"⚠️ {name}: `{st}`")
        elif eid.startswith("weather.") and st not in ("unknown", "unavailable"):
            temp = attrs.get("temperature")
            unit = attrs.get("temperature_unit", "°C")
            notes.append(f"🌤️ Meteo: `{st}`" + (f", `{temp}{unit}`" if temp is not None else ""))
    return notes[:4]


def build_briefing(prune: bool = True):
    # Auto-prune expired (>2d past date) & duplicate urgent items before building briefing
    if prune:
        try:
            from paperstreet.prune_urgent import prune_urgent_file
            prune_urgent_file(grace_days=2)
        except Exception:
            pass

    now = datetime.datetime.now().astimezone()
    wiki_lang = (os.environ.get("WIKI_LANGUAGE") or "English").strip().lower()
    is_it = wiki_lang.startswith("it")
    if is_it:
        days = ["Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato", "Domenica"]
        header = f"☀️ **Buongiorno! {days[now.weekday()]} {now.strftime('%d/%m/%Y')}**"
        lbl_today, lbl_none = "📅 **Oggi in calendario:**", "- Nessun evento in programma oggi."
        lbl_week, lbl_urg, lbl_home = "🗓️ **Prossimi 7 giorni:**", "🚨 **Priorità aperte:**", "🏠 **Casa:**"
    else:
        days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
        header = f"☀️ **Good morning! {days[now.weekday()]} {now.strftime('%Y-%m-%d')}**"
        lbl_today, lbl_none = "📅 **Today on calendar:**", "- No events scheduled today."
        lbl_week, lbl_urg, lbl_home = "🗓️ **Next 7 days:**", "🚨 **Open priorities:**", "🏠 **Home:**"

    today_ev, upcoming_ev = fetch_calendar_events(days=7)
    urgents = read_open_todos("wiki/syntheses/urgent-action-items.md", limit=5)
    ha_notes = fetch_ha_quick_status()

    lines = [header, ""]
    lines.append(lbl_today)
    if today_ev:
        for e in today_ev:
            lines.append(f"- {e}")
    else:
        lines.append(lbl_none)

    if upcoming_ev:
        lines.append("")
        lines.append(lbl_week)
        for e in upcoming_ev:
            lines.append(f"- {e}")

    if urgents:
        lines.append("")
        lines.append(lbl_urg)
        for u in urgents:
            lines.append(f"- {u}")

    if ha_notes:
        lines.append("")
        lines.append(lbl_home)
        for n in ha_notes:
            lines.append(f"- {n}")

    return "\n".join(lines)


def main():
    p = argparse.ArgumentParser(description="Send daily Morning Briefing via Telegram")
    p.add_argument("--dry-run", action="store_true", help="Print briefing without sending to Telegram")
    args = p.parse_args()

    msg = build_briefing(prune=not args.dry_run)
    if args.dry_run:
        print(msg)
        return

    subprocess.run(["python3", NOTIFY_SCRIPT, "--send", msg], check=True)


if __name__ == "__main__":
    main()
