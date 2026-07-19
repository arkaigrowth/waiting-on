from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from waiting_on.cli import main
from waiting_on.config import WaitingOnConfig
from waiting_on.gmail_mcp import load_fixture
from waiting_on.models import Message, parse_date
from waiting_on.rules import _personal_action_re, judge_thread
from waiting_on.storage import WaitingOnStore


ROOT = Path(__file__).resolve().parent
FIXTURE = ROOT / "fixtures" / "basic_threads.json"


class WaitingOnTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.env = {
            "WAITING_ON_CONFIG": str(root / "config.toml"),
            "WAITING_ON_STATE_DIR": str(root / "state"),
            "WAITING_ON_REPORT_DIR": str(root / "reports"),
        }

    def run_cli(self, *args: str) -> int:
        with patch.dict(os.environ, self.env, clear=False), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            return main(list(args))

    def store(self) -> WaitingOnStore:
        with patch.dict(os.environ, self.env, clear=False):
            return WaitingOnStore(WaitingOnConfig.load())

    def test_refresh_fixture_builds_expected_waiting_buckets(self) -> None:
        self.assertEqual(self.run_cli("refresh", "--fixture", str(FIXTURE)), 0)
        store = self.store()
        waiting_on_me = {row["line_id"] for row in store.list_threads(ball="me")}
        waiting_on_them = {row["line_id"] for row in store.list_threads(ball="them")}
        self.assertIn("alex@example.com:thread-inbound-ask", waiting_on_me)
        self.assertIn("alex@example.com:thread-image", waiting_on_me)
        self.assertIn("work@example.com:thread-inbound-ask", waiting_on_me)
        self.assertIn("alex@example.com:thread-outbound-ask", waiting_on_them)

    def test_resolved_and_newsletter_are_not_waiting(self) -> None:
        self.assertEqual(self.run_cli("refresh", "--fixture", str(FIXTURE)), 0)
        store = self.store()
        resolved = store.show_thread("alex@example.com:thread-resolved")["thread"]
        newsletter = store.show_thread("alex@example.com:thread-newsletter")["thread"]
        self.assertEqual(resolved["state"], "resolved")
        self.assertEqual(newsletter["state"], "ignored")
        self.assertEqual(resolved["ball"], "none")
        self.assertEqual(newsletter["ball"], "none")

    def test_same_gmail_thread_id_across_accounts_stays_separate(self) -> None:
        self.assertEqual(self.run_cli("refresh", "--fixture", str(FIXTURE)), 0)
        store = self.store()
        keys = {row["line_id"] for row in store.list_threads(limit=20)}
        self.assertIn("alex@example.com:thread-inbound-ask", keys)
        self.assertIn("work@example.com:thread-inbound-ask", keys)

    def test_image_metadata_is_stored_without_binary_path(self) -> None:
        self.assertEqual(self.run_cli("refresh", "--fixture", str(FIXTURE)), 0)
        store = self.store()
        shown = store.show_thread("alex@example.com:thread-image")
        attachments = shown["messages"][0]["attachments"]
        self.assertEqual(attachments[0]["filename"], "screenshot.png")
        self.assertTrue(attachments[0]["is_image"])
        self.assertNotIn("path", attachments[0])
        with closing(sqlite3.connect(store.paths.db_path)) as conn:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(attachments)").fetchall()]
        self.assertNotIn("quarantine_path", columns)

    def test_exports_jsonl_and_sqlite(self) -> None:
        self.assertEqual(self.run_cli("refresh", "--fixture", str(FIXTURE)), 0)
        self.assertEqual(self.run_cli("export", "--format", "jsonl"), 0)
        self.assertEqual(self.run_cli("export", "--format", "sqlite"), 0)
        store = self.store()
        jsonl_path = store.paths.export_dir / "waiting-on.jsonl"
        sqlite_path = store.paths.export_dir / "waiting-on.sqlite"
        self.assertTrue(jsonl_path.exists())
        self.assertTrue(sqlite_path.exists())
        rows = [json.loads(line) for line in jsonl_path.read_text().splitlines()]
        self.assertTrue(any(row.get("_table") == "lines" for row in rows))

    def test_health_and_reports_are_written(self) -> None:
        self.assertEqual(self.run_cli("refresh", "--fixture", str(FIXTURE)), 0)
        store = self.store()
        health = store.health()
        self.assertEqual(health["status"], "ok")
        self.assertTrue((store.paths.report_dir / "waiting-on-me.md").exists())
        self.assertTrue((store.paths.report_dir / "waiting-on-them.md").exists())
        self.assertTrue((store.paths.report_dir / "waiting-on-health.json").exists())

    def test_no_oauth_secret_columns_exist(self) -> None:
        self.assertEqual(self.run_cli("refresh", "--fixture", str(FIXTURE)), 0)
        store = self.store()
        with closing(sqlite3.connect(store.paths.db_path)) as conn:
            tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            columns = []
            for table in tables:
                columns.extend(row[1].lower() for row in conn.execute(f"PRAGMA table_info({table})").fetchall())
        self.assertNotIn("refresh_token", columns)
        self.assertNotIn("client_secret", columns)
        self.assertNotIn("oauth_token", columns)

    def test_draft_preview_records_local_draft_without_sending(self) -> None:
        self.assertEqual(self.run_cli("refresh", "--fixture", str(FIXTURE)), 0)
        self.assertEqual(self.run_cli("draft", "alex@example.com:thread-inbound-ask"), 0)
        store = self.store()
        with closing(sqlite3.connect(store.paths.db_path)) as conn:
            row = conn.execute("SELECT gmail_draft_id, subject FROM drafts").fetchone()
        self.assertIsNone(row[0])
        self.assertEqual(row[1], "Re: Budget review")

    def test_tune_persists_thresholds(self) -> None:
        from waiting_on.tuning import TuningConfig

        self.assertEqual(self.run_cli("tune", "--idle-hours", "6", "--max-age-days", "5"), 0)
        with patch.dict(os.environ, self.env, clear=False):
            loaded = TuningConfig.load()
        self.assertEqual(loaded.idle_hours, 6.0)
        self.assertEqual(loaded.max_age_days, 5.0)
        # delta adjusts the persisted value
        self.assertEqual(self.run_cli("tune", "--idle-delta", "-2"), 0)
        with patch.dict(os.environ, self.env, clear=False):
            self.assertEqual(TuningConfig.load().idle_hours, 4.0)

    def test_reset_requires_confirmation_and_removes_local_state(self) -> None:
        self.assertEqual(self.run_cli("refresh", "--fixture", str(FIXTURE)), 0)
        store = self.store()
        self.assertTrue(store.paths.db_path.exists())
        self.assertNotEqual(self.run_cli("reset"), 0)
        self.assertTrue(store.paths.db_path.exists())
        self.assertEqual(self.run_cli("reset", "--yes", "--include-exports"), 0)
        self.assertFalse(store.paths.db_path.exists())


class PaneRenderTest(unittest.TestCase):
    def _row(self, **kw):
        base = {
            "priority": "P2", "domain": "personal", "channel": "email",
            "title": "Budget review", "line_id": "a:b", "counterpart": "jordan@example.com",
        }
        base.update(kw)
        return base

    def test_pane_foregrounds_on_you_and_truncates_to_width(self) -> None:
        from waiting_on.cli import _render_pane

        text = _render_pane(
            [self._row(channel="agent", title="Set up my ACME email please and thanks")],
            [self._row(title="Contract", counterpart="taylor@example.com")],
            width=40,
            allowed=("personal",),
        )
        self.assertIn("ON YOU", text)
        self.assertIn("ON THEM", text)
        self.assertIn("personal/agent", text)
        self.assertTrue(all(len(line) <= 40 for line in text.splitlines()))

    def test_pane_shows_clear_when_empty(self) -> None:
        from waiting_on.cli import _render_pane

        text = _render_pane([], [], width=50, allowed=("personal",))
        self.assertIn("0 on you", text)
        self.assertIn("(clear)", text)


class FixtureLoadTest(unittest.TestCase):
    def test_fixture_loader_accepts_plan_shape(self) -> None:
        messages = load_fixture(FIXTURE)
        self.assertEqual(len(messages), 7)
        self.assertEqual(messages[0].account, "alex@example.com")


class RuleFilterTest(unittest.TestCase):
    def test_transaction_notification_is_ignored(self) -> None:
        judgment = judge_thread(
            [
                Message(
                    account="alex@example.com",
                    id="txn",
                    thread_id="txn-thread",
                    subject="Transaction notification",
                    from_raw="Privacy Support <support@privacy.com>",
                    to_raw="Alex <alex@example.com>",
                    date=parse_date("2026-05-12T12:00:00Z"),
                    snippet="What does this mean? Your card was authorized for $36.00.",
                )
            ],
            {"alex@example.com"},
        )
        self.assertEqual(judgment.state, "ignored")

    def test_personal_followup_from_support_like_sender_is_kept(self) -> None:
        judgment = judge_thread(
            [
                Message(
                    account="alex@example.com",
                    id="action",
                    thread_id="action-thread",
                    subject="Everflow PIM Data Approval Workflow",
                    from_raw="Dave <support@example.com>",
                    to_raw="Alex <alex@example.com>",
                    date=parse_date("2026-05-12T12:00:00Z"),
                    snippet="Hi Alex, following up on our recent discussion. Could you review this?",
                )
            ],
            {"alex@example.com"},
        )
        self.assertEqual(judgment.state, "waiting_on_me")

    def test_confirmation_reply_closes_even_with_quoted_question(self) -> None:
        judgment = judge_thread(
            [
                Message(
                    account="alex@example.com",
                    id="closed",
                    thread_id="closed-thread",
                    subject="Re: Feature Request",
                    from_raw="Darius <darius@example.com>",
                    to_raw="Alex <alex@example.com>",
                    date=parse_date("2026-05-12T12:00:00Z"),
                    snippet="No worries! Thanks for the confirmation and glad to hear it is working now. On Thu, Alex wrote: can you check?",
                )
            ],
            {"alex@example.com"},
        )
        self.assertEqual(judgment.state, "resolved")


class PersonalActionHeuristicTest(unittest.TestCase):
    def test_configured_name_matches_direct_greeting(self) -> None:
        pattern = _personal_action_re("Dana")
        self.assertTrue(pattern.search("hi dana, quick question"))
        self.assertTrue(pattern.search("Following up on our chat"))

    def test_generic_default_drops_name_but_keeps_neutral_phrases(self) -> None:
        pattern = _personal_action_re("")
        self.assertIsNone(pattern.search("hi dana, quick question"))
        self.assertTrue(pattern.search("could you send the deck"))


if __name__ == "__main__":
    unittest.main()
