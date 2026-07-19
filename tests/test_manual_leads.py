from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from waiting_on.adapters.manual_leads import ManualLead, ManualLeadAdapter
from waiting_on.cli import main
from waiting_on.config import WaitingOnConfig
from waiting_on.ledger import Ledger, TenantWallError

ROOT = Path(__file__).resolve().parents[1]
DEMO_FIXTURE = ROOT / "examples" / "demo-leads.json"

CONFIG_TOML = """
[[domains]]
name = "housing"

[[domains]]
name = "sales"

[profiles.home]
domains = ["housing"]
"""


class ManualLeadAdapterTest(unittest.TestCase):
    def test_maps_manual_fields_to_the_generic_line_contract(self) -> None:
        lead = ManualLead.from_payload(
            {
                "id": "lead:taylor-agent",
                "name": "Taylor Agent",
                "org": "Demo Homes",
                "channel": "text",
                "contact": "555-0103",
                "thread_ref": "789 Demo Rd Unit 1S",
                "ball": "us",
                "due": "2026-07-12",
                "notes": "Confirm showing",
            }
        )
        now = datetime(2026, 7, 12, 12, 0, tzinfo=timezone.utc)
        observation = list(ManualLeadAdapter([lead], now=now).collect(domain="housing"))[0]
        self.assertEqual(observation.channel, "lead")
        self.assertEqual(observation.state, "waiting_on_me")
        self.assertEqual(observation.ball, "me")
        self.assertEqual(observation.adapter_meta["ball"], "us")
        self.assertEqual(observation.adapter_meta["due"], "2026-07-12")

    def test_rejects_invalid_due_date(self) -> None:
        with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
            ManualLead.from_payload(
                {"name": "Bad date", "channel": "form", "ball": "us", "due": "07/12/2026"}
            )


class ManualLeadCliTest(unittest.TestCase):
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
            "WAITING_ON_PROFILE": "home",
        }

    def run_json(self, *args: str) -> tuple[int, dict | list]:
        stdout = StringIO()
        stderr = StringIO()
        with patch.dict(os.environ, self.env, clear=False), redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--json", *args])
        payload = json.loads(stdout.getvalue()) if stdout.getvalue() else {"error": stderr.getvalue()}
        return code, payload

    def ledger(self) -> Ledger:
        with patch.dict(os.environ, self.env, clear=False):
            return Ledger(WaitingOnConfig.load(), profile="home")

    def test_seed_creates_the_live_housing_queue_in_documented_order(self) -> None:
        code, seeded = self.run_json("lead", "seed", str(DEMO_FIXTURE))
        self.assertEqual(code, 0)
        self.assertEqual(seeded["count"], 5)

        code, rows = self.run_json("lead", "list")
        self.assertEqual(code, 0)
        self.assertEqual([row["name"] for row in rows[:2]], ["Sample delivery", "Taylor Agent"])
        self.assertEqual([row["ball"] for row in rows], ["us", "us", "them", "them", "them"])

    def test_add_show_bump_and_done_round_trip(self) -> None:
        code, added = self.run_json(
            "lead", "add",
            "--name", "New listing",
            "--org", "Example Realty",
            "--channel", "form",
            "--thread-ref", "https://example.test/listing",
            "--ball", "us",
            "--due", "2026-07-13",
            "--notes", "Submit application",
        )
        self.assertEqual(code, 0)
        line_id = added["added"]["line_id"]

        code, bumped = self.run_json(
            "lead", "bump", line_id, "--ball", "them", "--note", "Application sent"
        )
        self.assertEqual(code, 0)
        self.assertEqual(bumped["bumped"]["ball"], "them")
        self.assertEqual(bumped["bumped"]["status"], "waiting")

        code, shown = self.run_json("lead", "show", line_id)
        self.assertEqual(code, 0)
        self.assertEqual(shown["lead"]["thread_ref"], "https://example.test/listing")
        self.assertEqual(len(shown["events"]), 2)

        code, done = self.run_json("lead", "done", line_id, "--note", "Leased elsewhere")
        self.assertEqual(code, 0)
        self.assertEqual(done["done"]["status"], "done")
        self.assertEqual(self.run_json("lead", "list")[1], [])
        self.assertEqual(len(self.run_json("lead", "list", "--status", "done")[1]), 1)

    def test_profile_cannot_write_a_lead_to_another_domain(self) -> None:
        with self.assertRaises(TenantWallError):
            self.ledger().add_leads(
                "sales",
                [ManualLead(name="Blocked", contact_channel="email", ball="us")],
            )

    def test_seed_is_idempotent_by_explicit_fixture_ids(self) -> None:
        self.assertEqual(self.run_json("lead", "seed", str(DEMO_FIXTURE))[0], 0)
        self.assertEqual(self.run_json("lead", "seed", str(DEMO_FIXTURE))[0], 0)
        rows = self.run_json("lead", "list")[1]
        self.assertEqual(len(rows), 5)


# Regression coverage for F1: every fixture above defines its own "housing"
# domain, so the shipped `--domain` default was never exercised against a
# config that lacks one (as the live config does). This config mirrors the
# live shape: no "housing" domain at all, one single-domain profile and one
# multi-domain profile.
NO_HOUSING_CONFIG_TOML = """
[[domains]]
name = "personal"

[[domains]]
name = "work"

[[domains]]
name = "clients"

[profiles.solo]
domains = ["personal"]

[profiles.bare]
domains = ["personal", "work", "clients"]
"""


class ManualLeadDomainDefaultTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        config_path = root / "config.toml"
        config_path.write_text(NO_HOUSING_CONFIG_TOML, encoding="utf-8")
        self.base_env = {
            "WAITING_ON_CONFIG": str(config_path),
            "WAITING_ON_STATE_DIR": str(root / "state"),
            "WAITING_ON_REPORT_DIR": str(root / "reports"),
        }

    def run_json(self, profile: str, *args: str) -> tuple[int, dict | list]:
        env = {**self.base_env, "WAITING_ON_PROFILE": profile}
        stdout = StringIO()
        stderr = StringIO()
        with patch.dict(os.environ, env, clear=False), redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--json", *args])
        payload = json.loads(stdout.getvalue()) if stdout.getvalue() else {"error": stderr.getvalue()}
        return code, payload

    def test_single_domain_profile_defaults_without_a_housing_domain(self) -> None:
        code, added = self.run_json(
            "solo", "lead", "add", "--name", "New listing", "--channel", "form", "--ball", "us",
        )
        self.assertEqual(code, 0, added)
        self.assertEqual(added["added"]["domain"], "personal")

    def test_multi_domain_profile_requires_explicit_domain(self) -> None:
        code, result = self.run_json(
            "bare", "lead", "add", "--name", "New listing", "--channel", "form", "--ball", "us",
        )
        self.assertEqual(code, 1)
        message = result.get("error", "") if isinstance(result, dict) else ""
        self.assertIn("--domain is required", message)
        self.assertIn("personal", message)
        self.assertIn("work", message)
        self.assertIn("clients", message)

    def test_seed_also_requires_explicit_domain_when_profile_is_ambiguous(self) -> None:
        code, result = self.run_json("bare", "lead", "seed", str(DEMO_FIXTURE))
        self.assertEqual(code, 1)
        message = result.get("error", "") if isinstance(result, dict) else ""
        self.assertIn("--domain is required", message)


if __name__ == "__main__":
    unittest.main()
