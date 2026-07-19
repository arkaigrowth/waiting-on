from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from waiting_on.config import WaitingOnConfig
from waiting_on.gmail_mcp import load_fixture
from waiting_on.ledger import Ledger, TenantWallError

ROOT = Path(__file__).resolve().parent
FIXTURE = ROOT / "fixtures" / "basic_threads.json"

CONFIG_TOML = """
[[accounts]]
account = "alex@example.com"
identity_emails = ["alex@example.com"]

[[accounts]]
account = "work@example.com"
identity_emails = ["work@example.com"]

[[domains]]
name = "alpha"
accounts = ["alex@example.com"]

[[domains]]
name = "beta"
accounts = ["work@example.com"]

[profiles.p_alpha]
domains = ["alpha"]

[profiles.p_all]
domains = ["alpha", "beta"]
"""


class LedgerTenantWallTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        config_path = root / "config.toml"
        config_path.write_text(CONFIG_TOML, encoding="utf-8")
        self.env = {
            "WAITING_ON_CONFIG": str(config_path),
            "WAITING_ON_STATE_DIR": str(root / "state"),
            "WAITING_ON_REPORT_DIR": str(root / "reports"),
        }
        # Ensure no ambient profile leaks in from the environment.
        self.env["WAITING_ON_PROFILE"] = ""

    def _ledger(self, profile: str | None) -> Ledger:
        with patch.dict(os.environ, self.env, clear=False):
            return Ledger(WaitingOnConfig.load(), profile=profile)

    def _messages(self):
        return load_fixture(FIXTURE)

    def test_account_routes_to_its_domain(self) -> None:
        config_ledger = self._ledger("p_all")
        self.assertEqual(config_ledger.config.domain_for_account("alex@example.com"), "alpha")
        self.assertEqual(config_ledger.config.domain_for_account("work@example.com"), "beta")
        self.assertEqual(config_ledger.config.domain_for_account("stranger@example.com"), "default")

    def test_disallowed_domain_is_fail_closed(self) -> None:
        ledger = self._ledger("p_alpha")
        self.assertEqual(ledger.allowed_domains, ("alpha",))
        self.assertFalse(ledger.is_allowed("beta"))
        with self.assertRaises(TenantWallError):
            ledger.store_for("beta")

    def test_refresh_skips_disallowed_domain_and_never_writes_it(self) -> None:
        ledger = self._ledger("p_alpha")
        result = ledger.refresh_email(self._messages(), source="fixture")
        self.assertIn("beta", result["skipped_domains"])
        self.assertIn("alpha", result["domains"])
        # beta's DB must not exist: work@ mail was never written anywhere.
        beta_db = ledger.config.paths.domain_db_path("beta")
        self.assertFalse(beta_db.exists())

    def test_loops_only_surfaces_allowed_domains(self) -> None:
        # Populate both domains with an all-access profile.
        self._ledger("p_all").refresh_email(self._messages(), source="fixture")
        # A restricted session must not see beta's lines.
        restricted = self._ledger("p_alpha")
        line_ids = {row["line_id"] for row in restricted.loops(limit=50)}
        self.assertTrue(any(lid.startswith("alex@example.com:") for lid in line_ids))
        self.assertFalse(any(lid.startswith("work@example.com:") for lid in line_ids))
        # And it cannot even reach into beta explicitly.
        with self.assertRaises(TenantWallError):
            restricted.loops(domain="beta")

    def test_domains_use_separate_databases(self) -> None:
        self._ledger("p_all").refresh_email(self._messages(), source="fixture")
        ledger = self._ledger("p_all")
        alpha_db = ledger.config.paths.domain_db_path("alpha")
        beta_db = ledger.config.paths.domain_db_path("beta")
        self.assertTrue(alpha_db.exists())
        self.assertTrue(beta_db.exists())
        self.assertNotEqual(alpha_db, beta_db)
        # beta DB holds only work@ lines; alpha holds only alex@ lines.
        with closing(sqlite3.connect(beta_db)) as conn:
            beta_accounts = {row[0] for row in conn.execute("SELECT DISTINCT account FROM lines").fetchall()}
        self.assertEqual(beta_accounts, {"work@example.com"})
        with closing(sqlite3.connect(alpha_db)) as conn:
            alpha_accounts = {row[0] for row in conn.execute("SELECT DISTINCT account FROM lines").fetchall()}
        self.assertEqual(alpha_accounts, {"alex@example.com"})

    def test_loops_merges_and_ranks_across_domains(self) -> None:
        ledger = self._ledger("p_all")
        ledger.refresh_email(self._messages(), source="fixture")
        rows = ledger.loops(ball="me", limit=50)
        domains = {row["domain"] for row in rows}
        self.assertIn("alpha", domains)
        self.assertIn("beta", domains)
        priorities = [row["priority"] for row in rows]
        self.assertEqual(priorities, sorted(priorities))


AGENT_ROOT = ROOT / "fixtures" / "agent_sessions"
AGENT_NOW = datetime(2026, 7, 7, 12, 0, 0, tzinfo=timezone.utc)

AGENT_CONFIG_TOML = f"""
[[domains]]
name = "agents"
agent_roots = ["{AGENT_ROOT}"]
"""


class LedgerAgentIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        config_path = root / "config.toml"
        config_path.write_text(AGENT_CONFIG_TOML, encoding="utf-8")
        self.env = {
            "WAITING_ON_CONFIG": str(config_path),
            "WAITING_ON_STATE_DIR": str(root / "state"),
            "WAITING_ON_REPORT_DIR": str(root / "reports"),
            "WAITING_ON_PROFILE": "",
        }

    def _ledger(self) -> Ledger:
        with patch.dict(os.environ, self.env, clear=False):
            return Ledger(WaitingOnConfig.load())

    def test_agent_refresh_surfaces_waiting_loop_through_ledger(self) -> None:
        ledger = self._ledger()
        result = ledger.refresh_agents(now=AGENT_NOW, idle_hours=2.0)
        self.assertGreaterEqual(result["waiting_on_me"], 1)
        rows = ledger.loops(ball="me", channel="agent")
        line_ids = {row["line_id"] for row in rows}
        self.assertIn("agent:claude:sess-waiting-stale", line_ids)
        loop = next(row for row in rows if row["line_id"] == "agent:claude:sess-waiting-stale")
        self.assertEqual(loop["domain"], "agents")
        self.assertEqual(loop["channel"], "agent")
        self.assertEqual(loop["ball"], "me")

    def test_view_time_retune_without_rescan(self) -> None:
        from waiting_on.tuning import TuningConfig

        ledger = self._ledger()
        # Bake with a tight window: the 5h-idle session is waiting_on_me.
        ledger.refresh_agents(now=AGENT_NOW, idle_hours=2.0)

        tight = TuningConfig(idle_hours=2.0, max_age_days=14.0)
        tight_ids = {r["line_id"] for r in ledger.loops(ball="me", channel="agent", tuning=tight, now=AGENT_NOW)}
        self.assertIn("agent:claude:sess-waiting-stale", tight_ids)

        # Loosen the threshold at VIEW time only (no refresh): 5h < 10h -> not
        # stale -> the loop drops out. This is the slider working with no re-scan.
        loose = TuningConfig(idle_hours=10.0, max_age_days=14.0)
        loose_ids = {r["line_id"] for r in ledger.loops(ball="me", channel="agent", tuning=loose, now=AGENT_NOW)}
        self.assertNotIn("agent:claude:sess-waiting-stale", loose_ids)

    def test_agent_lines_land_in_agent_domain_db(self) -> None:
        ledger = self._ledger()
        ledger.refresh_agents(now=AGENT_NOW, idle_hours=2.0)
        agents_db = ledger.config.paths.domain_db_path("agents")
        self.assertTrue(agents_db.exists())
        with closing(sqlite3.connect(agents_db)) as conn:
            channels = {row[0] for row in conn.execute("SELECT DISTINCT channel FROM lines").fetchall()}
        self.assertEqual(channels, {"agent"})


VOICE_QUEUE = ROOT / "fixtures" / "voice_queue" / "basic.jsonl"

VOICE_CONFIG_TOML = f"""
[[domains]]
name = "personal"
voice_queue = "{VOICE_QUEUE}"
"""


class LedgerVoiceIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        config_path = root / "config.toml"
        config_path.write_text(VOICE_CONFIG_TOML, encoding="utf-8")
        self.env = {
            "WAITING_ON_CONFIG": str(config_path),
            "WAITING_ON_STATE_DIR": str(root / "state"),
            "WAITING_ON_REPORT_DIR": str(root / "reports"),
            "WAITING_ON_PROFILE": "",
        }

    def _ledger(self) -> Ledger:
        with patch.dict(os.environ, self.env, clear=False):
            return Ledger(WaitingOnConfig.load())

    def test_voice_refresh_surfaces_backlog_and_lands_in_domain(self) -> None:
        from datetime import datetime, timezone

        ledger = self._ledger()
        result = ledger.refresh_voice(now=datetime(2026, 7, 8, tzinfo=timezone.utc))
        self.assertIn("personal", result["domains"])
        rows = ledger.loops(channel="voice")
        line_ids = {r["line_id"] for r in rows}
        # The awaiting backlog is one aggregate line, never N.
        self.assertIn("voice:awaiting-backlog", line_ids)
        backlog = next(r for r in rows if r["line_id"] == "voice:awaiting-backlog")
        self.assertEqual(backlog["channel"], "voice")
        self.assertEqual(backlog["domain"], "personal")
        self.assertEqual(backlog["ball"], "me")

    def test_voice_absent_queue_is_soft(self) -> None:
        from datetime import datetime, timezone

        root = Path(self.temp.name)
        config_path = root / "config.toml"
        config_path.write_text(
            '[[domains]]\nname = "personal"\nvoice_queue = "/nonexistent/voice_queue.jsonl"\n',
            encoding="utf-8",
        )
        ledger = self._ledger()
        # Missing queue file -> zero lines, no exception.
        result = ledger.refresh_voice(now=datetime(2026, 7, 8, tzinfo=timezone.utc))
        self.assertEqual(result["domains"].get("personal", {}).get("lines"), 0)


if __name__ == "__main__":
    unittest.main()

