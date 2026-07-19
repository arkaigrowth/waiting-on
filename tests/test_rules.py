from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from waiting_on.rules_engine import Rule, RuleSet, append_rule

NOW = datetime(2026, 7, 8, 12, 0, 0, tzinfo=timezone.utc)


def _row(**kw):
    base = {
        "line_id": "x", "domain": "clients", "channel": "email",
        "title": "Accepted: Clients <> Client @ Wed", "counterpart": "calendar-notification@google.com",
        "state": "waiting_on_me", "ball": "me", "priority": "P2",
        "last_event_at": "2026-07-01T12:00:00Z",
    }
    base.update(kw)
    return base


class RuleMatchTest(unittest.TestCase):
    def test_hide_by_sender_and_domain(self) -> None:
        rule = Rule(id="r1", action="hide", match={"domain": "clients", "sender_regex": "calendar-notification@"})
        rows = [_row(), _row(line_id="y", counterpart="human@client.com", title="Real question")]
        kept = RuleSet([rule]).apply(rows, now=NOW)
        self.assertEqual([r["line_id"] for r in kept], ["y"])

    def test_show_beats_hide(self) -> None:
        hide = Rule(id="h", action="hide", match={"channel": "email"})
        show = Rule(id="s", action="show", match={"sender_regex": "human@"})
        rows = [_row(), _row(line_id="y", counterpart="human@client.com")]
        kept = RuleSet([hide, show]).apply(rows, now=NOW)
        self.assertEqual([r["line_id"] for r in kept], ["y"])

    def test_older_than_days(self) -> None:
        rule = Rule(id="r", action="hide", match={"older_than_days": 3})
        old = _row(line_id="old", last_event_at="2026-07-01T12:00:00Z")   # 7d
        fresh = _row(line_id="fresh", last_event_at="2026-07-07T12:00:00Z")  # 1d
        kept = RuleSet([rule]).apply([old, fresh], now=NOW)
        self.assertEqual([r["line_id"] for r in kept], ["fresh"])

    def test_pin_floats_to_top(self) -> None:
        rule = Rule(id="p", action="pin", match={"channel": "voice"})
        rows = [_row(line_id="a"), _row(line_id="v", channel="voice"), _row(line_id="b")]
        kept = RuleSet([rule]).apply(rows, now=NOW)
        self.assertEqual(kept[0]["line_id"], "v")
        self.assertTrue(kept[0].get("pinned"))

    def test_empty_match_never_fires(self) -> None:
        rule = Rule(id="r", action="hide", match={})
        rows = [_row()]
        self.assertEqual(len(RuleSet([rule]).apply(rows, now=NOW)), 1)

    def test_bad_regex_is_safe(self) -> None:
        rule = Rule(id="r", action="hide", match={"title_regex": "([unclosed"})
        rows = [_row()]
        self.assertEqual(len(RuleSet([rule]).apply(rows, now=NOW)), 1)


class RuleLogTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "rules.jsonl"

    def test_append_only_last_write_wins_and_disable(self) -> None:
        rule = Rule(id="r1", action="hide", match={"domain": "clients"}, source_utterance="hide clients noise")
        append_rule(rule, self.path)
        self.assertEqual(len(RuleSet.load(self.path).rules), 1)
        # Disabling appends; log keeps both lines; active set drops the rule.
        append_rule(Rule(id="r1", action="hide", match={"domain": "clients"}, disabled=True), self.path)
        self.assertEqual(len(self.path.read_text().splitlines()), 2)
        self.assertEqual(len(RuleSet.load(self.path).rules), 0)

    def test_malformed_line_is_skipped(self) -> None:
        self.path.write_text('not json\n{"id":"ok","action":"hide","match":{"domain":"x"}}\n')
        self.assertEqual(len(RuleSet.load(self.path).rules), 1)

    def test_env_override_via_ledger_loops(self) -> None:
        # End-to-end: a hide rule in WAITING_ON_RULES filters ledger.loops.
        from waiting_on.config import WaitingOnConfig
        from waiting_on.ledger import Ledger

        root = Path(self.temp.name)
        (root / "config.toml").write_text("", encoding="utf-8")
        env = {
            "WAITING_ON_CONFIG": str(root / "config.toml"),
            "WAITING_ON_STATE_DIR": str(root / "state"),
            "WAITING_ON_REPORT_DIR": str(root / "reports"),
            "WAITING_ON_RULES": str(self.path),
            "WAITING_ON_PROFILE": "",
        }
        with patch.dict(os.environ, env, clear=False):
            ledger = Ledger(WaitingOnConfig.load())
            from waiting_on.gmail_mcp import load_fixture

            fixture = Path(__file__).resolve().parent / "fixtures" / "basic_threads.json"
            ledger.refresh_email(load_fixture(fixture), source="fixture")
            before = {r["line_id"] for r in ledger.loops(ball="me")}
            self.assertTrue(any("thread-inbound-ask" in lid for lid in before))
            append_rule(Rule(id="kill", action="hide", match={"title_regex": "Budget review"}), self.path)
            after = {r["line_id"] for r in ledger.loops(ball="me")}
            self.assertFalse(any(r == "alex@example.com:thread-inbound-ask" for r in after))
            self.assertLess(len(after), len(before))


if __name__ == "__main__":
    unittest.main()
