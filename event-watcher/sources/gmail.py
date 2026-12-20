"""Gmail OAuth2 REST event source (zero external pip dependencies)."""
import datetime
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

from config import has_urgent_keyword, is_noise_email, is_vip_sender, load_json, save_json
from triggers import build_gmail_prompt

OAUTH_ALERT_COOLDOWN_SECONDS = 43200  # 12h
NOTIFY_SCRIPT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "telegram-bridge",
    "notify.py",
)


def _notify_oauth_expired(reason):
    """Send a zero-LLM Telegram alert when Google OAuth refresh fails."""
    msg = (
        "⚠️ **Google Workspace OAuth scaduto/revocato** (`"
        + str(reason)[:120]
        + "`).\nGmail/Drive sul server non sono accessibili finché non rinnovi il token."
    )
    try:
        subprocess.run(
            [sys.executable, NOTIFY_SCRIPT, "--send", msg],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except Exception as exc:
        print(f"[gmail] Failed to send OAuth Telegram alert: {exc}", file=sys.stderr, flush=True)


def _get_access_token(creds_path, dry_run=False):
    if not os.path.exists(creds_path):
        return None
    creds = load_json(creds_path, {})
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
        except ValueError:
            needs_refresh = True

    if needs_refresh and creds.get("refresh_token"):
        payload = urllib.parse.urlencode(
            {
                "client_id": creds["client_id"],
                "client_secret": creds["client_secret"],
                "refresh_token": creds["refresh_token"],
                "grant_type": "refresh_token",
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            creds.get("token_uri", "https://oauth2.googleapis.com/token"),
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            refreshed = json.loads(resp.read().decode("utf-8"))
        token = refreshed["access_token"]
        expires_in = int(refreshed.get("expires_in", 3600))
        new_exp = (
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=expires_in)
        ).isoformat()
        if not dry_run:
            creds["token"] = token
            creds["expiry"] = new_exp
            save_json(creds_path, creds)

    return token


def _api_get(token, path, params=None):
    url = f"https://gmail.googleapis.com/gmail/v1/users/me/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


class GmailSource:
    name = "gmail"

    def __init__(self, cfg):
        self.cfg = cfg
        self.last_poll_epoch = 0.0

    def poll_new(self, state, dry_run=False):
        token = _get_access_token(self.cfg["gmail_creds_path"], dry_run=dry_run)
        if not token:
            return []

        gm_manifest = load_json(self.cfg["gmail_manifest_path"], {})
        known = set(state.get("gmail_seen_threads", [])) | set(gm_manifest.get("threads", {}).keys())

        listing = _api_get(token, "messages", {"q": self.cfg["gmail_query"], "maxResults": 15})
        candidates = []
        seen_in_pass = set()

        for m in listing.get("messages", []):
            tid = m.get("threadId")
            mid = m.get("id")
            if not tid or tid in known or tid in seen_in_pass:
                continue
            seen_in_pass.add(tid)

            meta = _api_get(
                token,
                f"messages/{mid}",
                {"format": "metadata", "metadataHeaders": ["From", "Subject", "Date", "List-Unsubscribe"]},
            )
            headers = {h["name"].lower(): h["value"] for h in meta.get("payload", {}).get("headers", [])}
            sender = headers.get("from", "")
            subject = headers.get("subject", "")
            has_unsub = "list-unsubscribe" in headers

            if is_noise_email(sender, subject, has_unsub, self.cfg):
                if not dry_run:
                    state.setdefault("gmail_seen_threads", []).append(tid)
                continue

            candidates.append(
                {
                    "thread_id": tid,
                    "message_id": mid,
                    "from": sender,
                    "subject": subject,
                    "date": headers.get("date", ""),
                    "snippet": meta.get("snippet", "")[:240],
                    "urgent": is_vip_sender(sender, self.cfg) or has_urgent_keyword(subject, self.cfg),
                }
            )

        if not dry_run and len(state.get("gmail_seen_threads", [])) > 500:
            state["gmail_seen_threads"] = state["gmail_seen_threads"][-500:]

        return candidates

    def dry_run(self, state):
        err = None
        items = []
        try:
            items = self.poll_new(state, dry_run=True)
        except Exception as e:
            err = str(e)
        return {
            "creds_exists": os.path.exists(self.cfg["gmail_creds_path"]),
            "error": err,
            "new_personal_threads": items,
        }

    def collect_ready_events(self, state, now_epoch):
        if (now_epoch - self.last_poll_epoch) < self.cfg["gmail_poll_seconds"]:
            return [], False
        self.last_poll_epoch = now_epoch
        try:
            items = self.poll_new(state, dry_run=False)
        except urllib.error.HTTPError as e:
            if e.code in (400, 401):
                last_alert = float(state.get("gmail_oauth_alert_ts", 0) or 0)
                if (now_epoch - last_alert) >= OAUTH_ALERT_COOLDOWN_SECONDS:
                    _notify_oauth_expired(f"HTTP {e.code} {e.reason}")
                    state["gmail_oauth_alert_ts"] = now_epoch
                    return [], True
            raise

        dirty = False
        if state.pop("gmail_oauth_alert_ts", None) is not None:
            dirty = True
        ready = []
        for item in items:
            state.setdefault("gmail_seen_threads", []).append(item["thread_id"])
            ready.append((f"Gmail:{item['subject'][:60]}", build_gmail_prompt(item, self.cfg)))
        return ready, dirty or bool(items)
