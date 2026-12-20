#!/usr/bin/env python3
"""Zero-LLM-token quota parser & 50% 5-hour budget gate using `agy usage`.

Parses tab-separated `agy usage` output:
  Gemini Models          Weekly Limit Remaining     0%   2026-12-08T11:26:06Z
  Gemini Models          Five Hour Limit Remaining  77%  2026-12-05T00:18:34Z
  Claude and GPT models  Weekly Limit Remaining     50%  2026-12-08T13:50:38Z
  Claude and GPT models  Five Hour Limit Remaining  100% 1970-01-01T00:00:00Z

Usage:
  python3 quota_check.py            # Print structured JSON
  python3 quota_check.py --can-run  # Exit 0 if backfill allowed (5h_rem > 50% & weekly_rem > 0%), else exit 2
"""
import argparse
import json
import os
import re
import subprocess
import sys

HOME = os.path.expanduser("~")
AGY_BIN = os.environ.get("AGY_BIN", os.path.join(HOME, ".local", "bin", "agy"))
FIVE_HOUR_MIN_REMAINING = int(os.environ.get("QUOTA_5H_MIN_REMAINING", "50"))
WEEKLY_MIN_REMAINING = int(os.environ.get("QUOTA_WEEKLY_MIN_REMAINING", "1"))


def fetch_quota():
    data = {
        "ok": False,
        "five_hour_min_remaining": FIVE_HOUR_MIN_REMAINING,
        "gemini": {
            "five_hour_remaining": None,
            "five_hour_used": None,
            "five_hour_reset": "",
            "weekly_remaining": None,
            "weekly_used": None,
            "weekly_reset": "",
        },
        "claude_gpt": {
            "five_hour_remaining": None,
            "five_hour_used": None,
            "five_hour_reset": "",
            "weekly_remaining": None,
            "weekly_used": None,
            "weekly_reset": "",
        },
        "can_run_backfill": False,
        "reason": "agy usage unavailable",
        "raw": "",
    }

    if not os.path.isfile(AGY_BIN):
        data["reason"] = f"agy binary not found at {AGY_BIN}"
        return data

    try:
        proc = subprocess.run([AGY_BIN, "usage"], capture_output=True, text=True, timeout=10)
        raw = (proc.stdout or "").strip()
        data["raw"] = raw
        if proc.returncode != 0 or not raw:
            data["reason"] = (proc.stderr or "agy usage returned empty").strip()[:200]
            return data
    except Exception as e:
        data["reason"] = str(e)
        return data

    for line in raw.splitlines():
        parts = [p.strip() for p in line.split("\t") if p.strip()]
        if len(parts) < 3:
            continue
        family, label, pct_str = parts[0].lower(), parts[1].lower(), parts[2]
        reset_ts = parts[3] if len(parts) >= 4 else ""
        bucket = data["gemini"] if "gemini" in family else (data["claude_gpt"] if ("claude" in family or "gpt" in family) else None)
        if bucket is None:
            continue

        m = re.search(r"(\d{1,3})\s*%", pct_str)
        if m:
            rem = max(0, min(100, int(m.group(1))))
            used = 100 - rem
        elif "disabled" in pct_str.lower():
            rem = 0
            used = 100
        else:
            continue

        if "five hour" in label or "5 hour" in label:
            bucket["five_hour_remaining"] = rem
            bucket["five_hour_used"] = used
            bucket["five_hour_reset"] = reset_ts
            if "disabled" in pct_str.lower():
                bucket["five_hour_disabled"] = True
        elif "weekly" in label:
            bucket["weekly_remaining"] = rem
            bucket["weekly_used"] = used
            bucket["weekly_reset"] = reset_ts

    # Select active family based on AGY_CRON_MODEL (default: gemini)
    model_name = os.environ.get("AGY_CRON_MODEL", "").lower()
    active_key = "claude_gpt" if ("claude" in model_name or "gpt" in model_name) else "gemini"
    active = data[active_key]
    data["active_family"] = active_key

    fh_rem = active["five_hour_remaining"]
    wk_rem = active["weekly_remaining"]
    if fh_rem is None and wk_rem is None:
        data["reason"] = f"Could not parse quota for {active_key}"
        return data

    data["ok"] = True
    if wk_rem is not None and wk_rem < WEEKLY_MIN_REMAINING:
        data["can_run_backfill"] = False
        data["reason"] = f"Weekly limit exhausted ({wk_rem}% remaining; resets {active['weekly_reset']})"
    elif fh_rem is None or fh_rem <= FIVE_HOUR_MIN_REMAINING:
        rem_val = 0 if fh_rem is None else fh_rem
        data["can_run_backfill"] = False
        data["reason"] = f"5h budget cap reached ({100 - rem_val}% used / {rem_val}% remaining <= {FIVE_HOUR_MIN_REMAINING}% floor)"
    else:
        headroom = fh_rem - FIVE_HOUR_MIN_REMAINING
        data["can_run_backfill"] = True
        data["reason"] = f"OK ({100 - fh_rem}% of 5h used; {headroom}% headroom before 50% cap)"

    return data


def pick_realtime_model(primary=None, fallback=None):
    """Pick primary model if its quota family has >0% remaining, else failover to fallback."""
    primary = (primary if primary is not None else os.environ.get("AGY_REALTIME_MODEL") or os.environ.get("AGY_CRON_MODEL") or "").strip()
    fallback = (fallback if fallback is not None else os.environ.get("AGY_FALLBACK_MODEL") or "claude-sonnet-5-5-low").strip()
    res = fetch_quota()
    if not res.get("ok") or not fallback:
        return primary or fallback, "quota_unavailable"

    def _family(m):
        ml = (m or "").lower()
        return "claude_gpt" if ("claude" in ml or "gpt" in ml) else "gemini"

    p_fam = res.get(_family(primary), {})
    p_wk = p_fam.get("weekly_remaining")
    p_5h = p_fam.get("five_hour_remaining")
    if (p_wk is not None and p_wk <= 0) or (p_5h is not None and p_5h <= 0):
        f_fam = res.get(_family(fallback), {})
        f_wk = f_fam.get("weekly_remaining")
        f_5h = f_fam.get("five_hour_remaining")
        if (f_wk is None or f_wk > 0) and (f_5h is None or f_5h > 0):
            return fallback, f"failover ({_family(primary)} exhausted -> {fallback})"
    return primary, "primary_ok"


def main():
    parser = argparse.ArgumentParser(description="Check Antigravity 5h & weekly quota")
    parser.add_argument("--can-run", action="store_true", help="Exit 0 if backfill allowed, 2 otherwise")
    parser.add_argument("--pick-realtime-model", action="store_true", help="Print best available model for critical realtime services")
    args = parser.parse_args()

    if args.pick_realtime_model:
        model, why = pick_realtime_model()
        print(model)
        sys.stderr.write(f"[quota_check] realtime model={model} ({why})\n")
        return

    res = fetch_quota()
    if args.can_run:
        print(f"[quota_check] {res['reason']}", flush=True)
        sys.exit(0 if res["can_run_backfill"] else 2)

    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
