from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from waiting_on.config import WaitingOnConfig
from waiting_on.gmail_mcp import load_fixture
from waiting_on.ledger import Ledger
from waiting_on.studio import StudioApp
from waiting_on.tuning import TuningConfig

ROOT = Path(__file__).resolve().parent
FIXTURE = ROOT / "fixtures" / "basic_threads.json"
AGENT_ROOT = ROOT / "fixtures" / "agent_sessions"
AGENT_NOW = datetime(2026, 7, 7, 12, 0, 0, tzinfo=timezone.utc)

CONFIG_TOML = f"""
[[accounts]]
account = "alex@example.com"
identity_emails = ["alex@example.com"]

[[domains]]
name = "alpha"
accounts = ["alex@example.com"]

[[domains]]
name = "agents"
agent_roots = ["{AGENT_ROOT.resolve()}"]
"""


class StudioAppTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        config_path = root / "config.toml"
        config_path.write_text(CONFIG_TOML, encoding="utf-8")
        self.tuning_path = root / "tuning.toml"
        self.env = {
            "WAITING_ON_CONFIG": str(config_path),
            "WAITING_ON_STATE_DIR": str(root / "state"),
            "WAITING_ON_REPORT_DIR": str(root / "reports"),
            "WAITING_ON_TUNING": str(self.tuning_path),
            "WAITING_ON_PROFILE": "",
        }
        self._saved = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        self.addCleanup(self._restore_env)

        # Populate both domains before booting the read-only app.
        config = WaitingOnConfig.load()
        ledger = Ledger(config)
        ledger.refresh_email(load_fixture(FIXTURE), source="fixture")
        ledger.refresh_agents(now=AGENT_NOW, idle_hours=2.0)

    def _restore_env(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _app(self) -> StudioApp:
        # Fixed clock so agent view-time reclassification is deterministic.
        return StudioApp(config=WaitingOnConfig.load(), now=AGENT_NOW)

    async def test_boot_and_domain_tabs_reflect_allowed_domains(self) -> None:
        app = self._app()
        async with app.run_test() as pilot:
            from textual.widgets import Tabs

            labels = [str(tab.label) for tab in app.query_one(Tabs).query("Tab")]
            self.assertEqual(labels, ["All", "alpha", "agents"])
            # Boots with rows loaded (email + agent) and a selected detail card.
            self.assertTrue(app._rows)
            # A row is auto-selected on boot, so the detail card is populated.
            self.assertTrue(str(app.query_one("#detail").render()).strip())
            await pilot.pause()

    async def test_layout_regions_are_on_screen(self) -> None:
        # Regression: an unpinned Tabs widget once claimed the whole vertical,
        # pushing the table/detail/statusline BELOW the screen (visible-but-empty
        # app). Assert every region actually fits on screen and the table has
        # real height.
        app = self._app()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            from textual.widgets import DataTable

            table = app.query_one(DataTable)
            self.assertGreater(table.region.height, 3, "loops table has no visible height")
            self.assertLess(table.region.y, 12, "loops table pushed down off-screen")
            for selector in ("#chips", "#ball-label", "#detail", "#statusline"):
                region = app.query_one(selector).region
                self.assertLess(region.y, 30, f"{selector} rendered below the screen edge")

    async def test_channel_chip_filters_rows(self) -> None:
        app = self._app()
        async with app.run_test() as pilot:
            channels = {r["channel"] for r in app._rows.values()}
            self.assertIn("email", channels)
            self.assertIn("agent", channels)
            # Toggle email off with 'e'.
            await pilot.press("e")
            channels = {r["channel"] for r in app._rows.values()}
            self.assertNotIn("email", channels)
            self.assertIn("agent", channels)
            self.assertFalse(app.query_one("#chip-email").active)

    async def test_ball_filter(self) -> None:
        app = self._app()
        async with app.run_test() as pilot:
            await pilot.press("m")  # on-you only
            self.assertTrue(app._rows)
            self.assertTrue(all(r["ball"] == "me" for r in app._rows.values()))
            await pilot.press("t")  # on-them only
            self.assertTrue(all(r["ball"] == "them" for r in app._rows.values()))
            await pilot.press("a")  # all
            balls = {r["ball"] for r in app._rows.values()}
            self.assertIn("me", balls)
            self.assertIn("them", balls)

    async def test_domain_tab_scopes_rows(self) -> None:
        app = self._app()
        async with app.run_test() as pilot:
            await pilot.press("2")  # tab index 2 == first domain (alpha)
            self.assertEqual(app.active_domain, "alpha")
            domains = {r["domain"] for r in app._rows.values()}
            self.assertEqual(domains, {"alpha"})
            await pilot.press("1")  # back to All
            self.assertIsNone(app.active_domain)

    async def test_dial_changes_tuning_and_persists(self) -> None:
        app = self._app()
        async with app.run_test() as pilot:
            before = app.tuning.idle_hours
            await pilot.press("]")  # idle +1
            self.assertEqual(app.tuning.idle_hours, before + 1)
            # Persisted to the shared tuning.toml the CLI reads.
            self.assertTrue(self.tuning_path.exists())
            reloaded = TuningConfig.load(self.tuning_path)
            self.assertEqual(reloaded.idle_hours, before + 1)

    async def test_dial_reflows_agent_loops_via_reclassify(self) -> None:
        # Loosening the idle dial well past the session's idle drops the
        # agent waiting loop from the on-you view (no re-scan).
        app = self._app()
        async with app.run_test() as pilot:
            await pilot.press("m")  # on-you
            self.assertIn("agent:claude:sess-waiting-stale", app._rows)
            for _ in range(10):  # push idle threshold to ~12h
                await pilot.press("]")
            self.assertNotIn("agent:claude:sess-waiting-stale", app._rows)


if __name__ == "__main__":
    unittest.main()
