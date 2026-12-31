"""Minimal stdlib-only test suite for PaperStreetAI (zero creds/WhatsApp/Google/GPU)."""

from __future__ import annotations

import glob
import hashlib
import hmac
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))


class MinimalSetupTests(unittest.TestCase):
    def test_briefing_dry_run_does_not_mutate_wiki(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            urg = pathlib.Path(td) / "wiki" / "syntheses" / "urgent-action-items.md"
            urg.parent.mkdir(parents=True)
            orig = "# Urgent\n- [ ] Expired task (2020-01-01)\n"
            urg.write_text(orig, encoding="utf-8")
            env = os.environ.copy()
            env["WIKI_DIR"] = td
            env["WIKI_LANGUAGE"] = "English"
            proc = subprocess.run(
                [sys.executable, "-m", "paperstreet.morning_briefing", "--dry-run"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("Good morning!", proc.stdout)
            self.assertEqual(urg.read_text(encoding="utf-8"), orig)

    def test_prune_urgent_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            urg = pathlib.Path(td) / "wiki" / "syntheses" / "urgent-action-items.md"
            urg.parent.mkdir(parents=True)
            orig = "# Urgent\n- [ ] Expired task (2020-01-01)\n"
            urg.write_text(orig, encoding="utf-8")
            env = os.environ.copy()
            env["WIKI_DIR"] = td
            subprocess.run(
                [sys.executable, "-m", "paperstreet.prune_urgent", "--dry-run"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(urg.read_text(encoding="utf-8"), orig)

    def test_cron_preflight_minimal_no_wa_no_tg_and_drive_mime(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            manifest = {
                "files": {
                    "f1": {
                        "id": "f1",
                        "name": "notes.txt",
                        "path": "FolderA/notes.txt",
                        "mimeType": "text/plain",
                        "status": "pending",
                        "modifiedTime": "2026-01-01T00:00:00Z",
                    }
                }
            }
            (pathlib.Path(td) / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            env = os.environ.copy()
            env["WIKI_DIR"] = td
            env["WA_DB_PATH"] = os.path.join(td, "no_wa", "messages.db")
            env["TG_USER_DB_PATH"] = os.path.join(td, "no_tg", "messages.db")
            out = subprocess.check_output(
                [sys.executable, str(REPO_ROOT / "scripts" / "cron_preflight.py")],
                env=env,
                text=True,
            )
            pf = json.loads(out)
            self.assertEqual(pf["whatsapp"]["total_pending_chats"], 0)
            self.assertEqual(pf["telegram"]["total_pending_chats"], 0)
            self.assertEqual(pf["drive"]["next_batch"][0]["mimeType"], "text/plain")

    def test_llm_runner_signature_and_fake_claude_cli(self) -> None:
        import llm_runner

        # 1. local/role/system/temperature signature must not raise TypeError
        r = llm_runner.run_llm("ping", runner="local", role="backfill", system="sys", temperature=0.1, timeout=1)
        self.assertIn("ok", r)
        self.assertEqual(r["runner"], "local")

        # 2. Fake claude CLI executable verifies JSON parsing, session resume & secret stripping
        with tempfile.TemporaryDirectory() as td:
            fake = pathlib.Path(td) / "claude"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "prompt = sys.stdin.read()\n"
                "leaked = bool(os.environ.get('HA_TOKEN') or os.environ.get('TELEGRAM_BOT_TOKEN'))\n"
                "print(json.dumps({'result': f'ECHO:{prompt.strip()}|leaked={leaked}', 'session_id': 'sess-123'}))\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            with mock.patch.dict(
                os.environ,
                {"CLAUDE_BIN": str(fake), "HA_TOKEN": "top-secret", "TELEGRAM_BOT_TOKEN": "bot-secret"},
                clear=False,
            ):
                res = llm_runner.run_llm("hello", runner="claude", conversation_id="old", strip_secrets=True)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["conversation_id"], "sess-123")
            self.assertIn("ECHO:hello|leaked=False", res["text"])

    def test_local_backfill_drive_no_overwrite_and_gmail_cursor(self) -> None:
        from paperstreet import google_api, local_backfill

        with tempfile.TemporaryDirectory() as td:
            wr = pathlib.Path(td)
            with mock.patch.object(google_api, "get_access_token", return_value="tok"), \
                 mock.patch.object(google_api, "fetch_drive_file_text", side_effect=lambda _t, fid, **_kw: f"body-{fid}"), \
                 mock.patch.object(local_backfill, "_call_local_json", return_value=({"title": "Home", "slug": "home", "summary": ["ok"], "links": []}, {"ok": True})):
                local_backfill.process_drive(wr, {"drive": {"next_folder": "Home", "next_batch": [{"id": "idA", "name": "a.txt", "mimeType": "text/plain"}]}}, 5, 10)
                local_backfill.process_drive(wr, {"drive": {"next_folder": "Home", "next_batch": [{"id": "idB", "name": "b.txt", "mimeType": "text/plain"}]}}, 5, 10)
            notes = sorted((wr / "wiki" / "sources").glob("drive-*.md"))
            self.assertEqual(len(notes), 2)

        with tempfile.TemporaryDirectory() as td:
            wr = pathlib.Path(td)
            gm_pf = {"gmail": {"next_batch": [{"thread_id": "t1", "subject": "S1", "from": "a@b.com"}, {"thread_id": "t2", "subject": "S2", "from": "c@d.com"}]}}
            with mock.patch.object(google_api, "get_access_token", return_value="tok"), \
                 mock.patch.object(google_api, "fetch_gmail_thread", return_value={"thread_id": "t1", "subject": "S1", "from": "a@b.com", "date": "", "body": "x"}), \
                 mock.patch.object(local_backfill, "_call_local_json", return_value=({"items": [{"thread_id": "t1", "action": "ignored_noise"}]}, {"ok": True})):
                local_backfill.process_gmail(wr, gm_pf, max_items=1, timeout=10)
            gm = json.loads((wr / "gmail_manifest.json").read_text(encoding="utf-8"))
            self.assertNotIn("incremental_after", gm.get("cursors") or {})

    def test_send_confirm_hmac_token(self) -> None:
        import send_confirm

        secret = "unit-test-secret"
        tok = send_confirm.make_confirm_token(secret, "telegram", "12345", "hello world", ttl_minutes=10)
        exp_s, nonce, sig_hex = tok.split(":")
        self.assertGreater(int(exp_s), int(time.time()))
        self.assertEqual(len(nonce), 16)
        mh = hashlib.sha256(b"hello world").hexdigest()
        expected = hmac.new(secret.encode(), f"telegram|12345|{mh}|{nonce}|{exp_s}".encode(), hashlib.sha256).hexdigest()
        self.assertTrue(hmac.compare_digest(expected, sig_hex))

    def test_dashboard_demo_mode(self) -> None:
        dash_dir = str(REPO_ROOT / "dashboard")
        env = os.environ.copy()
        env["DEMO_MODE"] = "true"
        env["WIKI_DIR"] = str(REPO_ROOT / "demo-wiki")
        code = (
            f"import sys; sys.path.insert(0, {dash_dir!r}); import server; "
            "st = server.collect_status(); ah = server.collect_auth_health(force=True); pf = server.run_preflight(); "
            "assert st['auth']['telegram_user'] is True; "
            "assert st['telegram']['db_chats'] > 0; "
            "assert 'telegram' in pf; "
            "assert any(i['id'] == 'telegram_user' for i in ah['items'])"
        )
        subprocess.check_call([sys.executable, "-c", code], env=env)

    def test_dockerfiles_copy_paths_and_crontab_scripts_exist(self) -> None:
        for df in sorted(glob.glob(str(REPO_ROOT / "docker" / "*.Dockerfile"))):
            for line in pathlib.Path(df).read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if not s.startswith("COPY ") or "--from=" in s:
                    continue
                toks = [t for t in s.split()[1:] if not t.startswith("--")]
                for src in toks[:-1]:
                    self.assertTrue((REPO_ROOT / src).exists(), f"Missing COPY source {src} in {df}")

        for line in (REPO_ROOT / "docker" / "crontab").read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            m = re.search(r"/home/paperstreet/app/(\S+)", s)
            if m:
                self.assertTrue((REPO_ROOT / m.group(1)).is_file(), f"Missing crontab script {m.group(1)}")

    def test_marla_dynamic_reasoning_escalation_and_deescalation(self) -> None:
        tb_dir = str(REPO_ROOT / "telegram-bridge")
        sys.path.insert(0, tb_dir)
        try:
            import telegram_bridge as tb
            self.assertEqual(tb.choose_turn_effort("Hi Marla, what's on my calendar?"), "low")
            self.assertEqual(tb.choose_turn_effort("Think again and double-check that"), "high")
            self.assertEqual(tb.choose_turn_effort("Pensaci bene e fai un audit di sicurezza"), "high")
            self.assertEqual(tb.choose_turn_effort("Thanks!"), "low")
            self.assertEqual(tb.apply_effort_to_model("gemini-helium-medium", "low"), ("gemini-helium-low", None))
            self.assertEqual(tb.apply_effort_to_model("gemini-helium-medium", "high"), ("gemini-helium-high", None))
            self.assertEqual(tb.apply_effort_to_model("gemini-helium", "high"), ("gemini-helium", "high"))
        finally:
            if tb_dir in sys.path:
                sys.path.remove(tb_dir)


if __name__ == "__main__":
    unittest.main()
