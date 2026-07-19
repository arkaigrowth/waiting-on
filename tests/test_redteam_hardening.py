"""Regression tests for the Codex red-team findings (2026-07-18).

Each test reproduces a specific finding's failure mode. Findings covered:
1  CAS payload/version pairing hole
2  seed writes bypass CAS
3  false-empty machine snapshot (exit 3 / partial_listing)
4  (== finding 2 seed path) + 9 identical-reseed history rewrite
6  raw JSON corruption bricks the queue before isolation
6b committed-payload return (done never returns a reopened row)
7  invalid MCP list filters / limit=0
8  ambiguous cross-domain writes
9  busy-lock maps to a structured result

All fixtures are synthetic (Jane Realtor / 555 numbers style).
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from waiting_on import mcp_server
from waiting_on.adapters.manual_leads import ManualLead, ManualLeadAdapter, lead_from_line
from waiting_on.cli import main
from waiting_on.config import WaitingOnConfig
from waiting_on.ledger import AmbiguousDomainError, Ledger
from waiting_on.storage import LeadWriteBusy, LeadWriteConflict

SOLO_CONFIG_TOML = """
[[domains]]
name = "personal"

[profiles.solo]
domains = ["personal"]
"""

TWO_DOMAIN_CONFIG_TOML = """
[[domains]]
name = "personal"

[[domains]]
name = "work"

[profiles.both]
domains = ["personal", "work"]
"""


class HardeningBase(unittest.TestCase):
    config_toml = SOLO_CONFIG_TOML
    profile = "solo"

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        config_path = root / "config.toml"
        config_path.write_text(self.config_toml, encoding="utf-8")
        self.env = {
            "WAITING_ON_CONFIG": str(config_path),
            "WAITING_ON_STATE_DIR": str(root / "state"),
            "WAITING_ON_REPORT_DIR": str(root / "reports"),
            "WAITING_ON_PROFILE": self.profile,
        }

    def run_json(self, *args: str) -> tuple[int, dict | list]:
        stdout, stderr = StringIO(), StringIO()
        with patch.dict(os.environ, self.env, clear=False), redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--json", *args])
        payload = json.loads(stdout.getvalue()) if stdout.getvalue() else {"error": stderr.getvalue()}
        return code, payload

    def ledger(self) -> Ledger:
        with patch.dict(os.environ, self.env, clear=False):
            return Ledger(WaitingOnConfig.load(), profile=self.profile)

    def add_lead(self, **overrides: str) -> str:
        args = {"--name": "Jane Realtor", "--channel": "email", "--ball": "us",
                "--due": "2026-07-20", "--notes": "v1"}
        args.update(overrides)
        flat = [item for pair in args.items() for item in pair]
        code, added = self.run_json("lead", "add", *flat)
        self.assertEqual(code, 0, added)
        return added["added"]["line_id"]

    def inject_lead_row(self, domain: str, line_id: str, adapter_meta_json: str) -> None:
        ledger = self.ledger()
        store = ledger.store_for(domain)
        store.init()
        with store.connection() as conn:
            conn.execute(
                """
                INSERT INTO lines (line_id, domain, channel, state, ball, priority,
                                   adapter_meta_json, updated_at)
                VALUES (?, ?, 'lead', 'waiting_on_me', 'me', 'P2', ?, '2026-07-18T00:00:00Z')
                """,
                (line_id, domain, adapter_meta_json),
            )
            conn.commit()


class CasPairingTest(HardeningBase):
    def test_unpaired_reads_are_the_bug_a_stale_write_reverts_silently(self) -> None:
        """Finding 1, demonstrated: reading payload and version SEPARATELY lets a
        stale write pass CAS and revert a concurrent commit."""
        line_id = self.add_lead(**{"--notes": "v1"})
        ledger = self.ledger()
        name, store = ledger.find_line(line_id)

        payload_v1 = lead_from_line(store.show_thread(line_id)["line"])  # read #1 (payload)
        # A concurrent writer commits v2 between the two reads.
        self.ledger().update_lead(line_id, notes="v2-concurrent", action="edit")
        stale_version = store.current_row_version(line_id)  # read #2 (version) - now v2

        obs = list(
            ManualLeadAdapter([replace(payload_v1, notes="v1-stale")], action="edit").collect(domain=name)
        )[0]
        # Unpaired version matches the DB, so the stale payload writes and wins.
        store.apply_lead_update(obs, expected_version=stale_version)
        self.assertEqual(self.run_json("lead", "show", line_id)[1]["lead"]["notes"], "v1-stale")

    def test_update_lead_pairs_the_snapshot_and_conflicts_instead(self) -> None:
        """Finding 1, fixed: update_lead reads payload+version in one snapshot, so
        a writer sneaking in after that read loses the CAS (no silent revert)."""
        line_id = self.add_lead(**{"--notes": "v1"})
        ledger = self.ledger()
        store = ledger.store_for("personal")
        original = store.read_line_with_version
        state = {"injected": False}

        def racing_read(lid: str):
            snap = original(lid)
            if not state["injected"]:
                state["injected"] = True
                self.ledger().update_lead(line_id, notes="v2-concurrent", action="edit")
            return snap

        with patch.object(store, "read_line_with_version", side_effect=racing_read):
            with self.assertRaises(LeadWriteConflict):
                ledger.update_lead(line_id, status="done", notes="mine", action="done")

        # The concurrent write survived; our stale write was refused.
        shown = self.run_json("lead", "show", line_id)[1]["lead"]
        self.assertEqual(shown["notes"], "v2-concurrent")
        self.assertEqual(shown["status"], "open")

    def test_done_returns_the_committed_payload_not_a_post_commit_reread(self) -> None:
        """Finding 5/6b: the returned payload is what THIS write committed, even if
        a concurrent writer reopens the lead right after commit."""
        line_id = self.add_lead()
        ledger = self.ledger()
        store = ledger.store_for("personal")
        original = store.write_reports

        def reopen_after_commit() -> None:
            # Simulate a racing writer reopening the lead between our commit and
            # our return. The returned payload must still reflect OUR commit.
            self.ledger().update_lead(line_id, ball="us", status="open", notes="reopened", action="bump")
            original()

        with patch.object(store, "write_reports", side_effect=reopen_after_commit):
            done = ledger.update_lead(line_id, status="done", notes="closed", action="done")
        self.assertEqual(done["status"], "done")


class SeedCasTest(HardeningBase):
    def _fixture(self, leads: list[dict]) -> Path:
        path = Path(self.temp.name) / "seed.json"
        path.write_text(json.dumps({"leads": leads}), encoding="utf-8")
        return path

    def test_seed_racing_a_manual_edit_conflicts_and_does_not_revert(self) -> None:
        """Finding 2: a seed row must lose to a concurrent manual edit, not
        silently restore the fixture content over it."""
        fixture = self._fixture(
            [{"id": "lead:jane-realtor", "name": "Jane Realtor", "channel": "email",
              "ball": "us", "status": "open", "notes": "fixture"}]
        )
        self.assertEqual(self.run_json("lead", "seed", str(fixture))[0], 0)

        # Re-seed with CHANGED content, but a manual edit sneaks in mid-reconcile.
        changed = self._fixture(
            [{"id": "lead:jane-realtor", "name": "Jane Realtor", "channel": "email",
              "ball": "us", "status": "open", "notes": "fixture-v2"}]
        )
        ledger = self.ledger()
        store = ledger.store_for("personal")
        original = store.read_line_with_version
        state = {"injected": False}

        def racing_read(lid: str):
            snap = original(lid)
            if not state["injected"]:
                state["injected"] = True
                self.ledger().update_lead("lead:jane-realtor", notes="manual-edit", action="edit")
            return snap

        with patch.dict(os.environ, self.env, clear=False):
            with patch.object(store, "read_line_with_version", side_effect=racing_read):
                results = ledger.seed_leads("personal", [
                    ManualLead.from_payload({"id": "lead:jane-realtor", "name": "Jane Realtor",
                                             "channel": "email", "ball": "us", "notes": "fixture-v2"})
                ])
        self.assertEqual(results[0]["seed"], "conflict")
        # The manual edit survived; the seed did not overwrite it.
        self.assertEqual(self.run_json("lead", "show", "lead:jane-realtor")[1]["lead"]["notes"], "manual-edit")

    def test_identical_reseed_is_a_no_write_and_stored_created_at_always_wins(self) -> None:
        """Finding 9: an identical re-seed skips line/event/audit writes, and a
        fixture-supplied created_at never overrides the stored one."""
        fixture = self._fixture(
            [{"id": "lead:pat-broker", "name": "Pat Broker", "channel": "email",
              "ball": "us", "status": "open", "notes": "same"}]
        )
        self.assertEqual(self.run_json("lead", "seed", str(fixture))[0], 0)
        first = self.run_json("lead", "show", "lead:pat-broker")[1]
        created = first["lead"]["created_at"]
        events = len(first["events"])

        # Re-seed identical content BUT with a bogus created_at in the fixture.
        tampered = self._fixture(
            [{"id": "lead:pat-broker", "name": "Pat Broker", "channel": "email",
              "ball": "us", "status": "open", "notes": "same", "created_at": "1999-01-01T00:00:00Z"}]
        )
        code, seeded = self.run_json("lead", "seed", str(tampered))
        self.assertEqual(code, 0)
        self.assertEqual(seeded["seeded"][0]["seed"], "unchanged")

        second = self.run_json("lead", "show", "lead:pat-broker")[1]
        self.assertEqual(second["lead"]["created_at"], created)  # stored wins over 1999
        self.assertEqual(len(second["events"]), events)  # no new event appended


class FalseEmptySnapshotTest(HardeningBase):
    def test_json_list_exits_3_when_a_row_was_skipped(self) -> None:
        """Finding 3: a malformed-only active queue must not read as a clean empty
        success; --json still prints the array but exits 3 so consumers fail closed."""
        self.inject_lead_row("personal", "lead:broken",
                             json.dumps({"name": "", "channel": "email", "ball": "us"}))
        stdout, stderr = StringIO(), StringIO()
        with patch.dict(os.environ, self.env, clear=False), redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--json", "lead", "list"])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(stdout.getvalue()), [])  # rows still valid JSON
        self.assertIn("skipping malformed lead", stderr.getvalue())

    def test_clean_json_list_still_exits_0(self) -> None:
        self.add_lead()
        stdout = StringIO()
        with patch.dict(os.environ, self.env, clear=False), redirect_stdout(stdout):
            code = main(["--json", "lead", "list"])
        self.assertEqual(code, 0)

    def test_human_list_keeps_pure_skip_and_warn_exit_0(self) -> None:
        self.inject_lead_row("personal", "lead:broken",
                             json.dumps({"name": "", "channel": "email", "ball": "us"}))
        stderr = StringIO()
        with patch.dict(os.environ, self.env, clear=False), redirect_stderr(stderr):
            code = main(["lead", "list", "--table"])
        self.assertEqual(code, 0)
        self.assertIn("skipping malformed lead", stderr.getvalue())

    def test_mcp_list_returns_partial_listing_marker(self) -> None:
        self.inject_lead_row("personal", "lead:broken",
                             json.dumps({"name": "", "channel": "email", "ball": "us"}))
        with patch.dict(os.environ, self.env, clear=False):
            result = mcp_server.lead_list_tool()
        self.assertEqual(result["error"], "partial_listing")
        self.assertIn("leads", result)


class CorruptJsonRowTest(HardeningBase):
    def test_corrupt_json_column_is_skipped_not_fatal(self) -> None:
        """Finding 6: a row whose stored JSON is corrupt must be isolated as one
        skipped row, letting valid leads through; the column is named, not dumped."""
        good = self.add_lead(**{"--name": "Pat Broker"})
        self.inject_lead_row("personal", "lead:corrupt", "{not valid json at all")

        stderr = StringIO()
        with redirect_stderr(stderr):
            rows = self.ledger().lead_list()
        self.assertIn("Pat Broker", [r["name"] for r in rows])
        warning = stderr.getvalue()
        self.assertIn("adapter_meta_json", warning)
        self.assertNotIn("not valid json", warning)

    def test_genuine_database_error_propagates(self) -> None:
        # A real query failure is not a per-row skip; it must not be swallowed.
        ledger = self.ledger()
        store = ledger.store_for("personal")
        with patch.object(store, "iter_lead_rows", side_effect=sqlite3.OperationalError("no such table")):
            with self.assertRaises(sqlite3.OperationalError):
                ledger.lead_list()


class McpFilterValidationTest(HardeningBase):
    def test_invalid_status_returns_structured_error_not_empty(self) -> None:
        self.add_lead()
        with patch.dict(os.environ, self.env, clear=False):
            result = mcp_server.lead_list_tool(status="opne")
        self.assertEqual(result["error"], "invalid_filter")

    def test_invalid_ball_returns_structured_error_not_empty(self) -> None:
        self.add_lead()
        with patch.dict(os.environ, self.env, clear=False):
            result = mcp_server.lead_list_tool(ball="ours")
        self.assertEqual(result["error"], "invalid_filter")

    def test_limit_zero_is_respected_not_defaulted_to_200(self) -> None:
        self.add_lead()
        with patch.dict(os.environ, self.env, clear=False):
            rows = mcp_server.lead_list_tool(limit=0)
        self.assertEqual(rows, [])


class AmbiguousDomainTest(HardeningBase):
    config_toml = TWO_DOMAIN_CONFIG_TOML
    profile = "both"

    def test_same_id_in_two_domains_rejects_an_omitted_domain_write(self) -> None:
        """Finding 8: an explicit id living in two allowed domains cannot be
        written without naming the domain."""
        ledger = self.ledger()
        for domain in ("personal", "work"):
            ledger.add_leads(domain, [ManualLead.from_payload(
                {"id": "lead:vendor", "name": "Vendor", "channel": "email", "ball": "us"})])

        with self.assertRaises(AmbiguousDomainError):
            self.ledger().update_lead("lead:vendor", notes="which one?", action="edit")

        # Naming the domain disambiguates.
        edited = self.ledger().update_lead("lead:vendor", domain="personal", notes="personal one", action="edit")
        self.assertEqual(edited["domain"], "personal")


class BusyLockTest(HardeningBase):
    def test_busy_database_maps_to_a_structured_conflict(self) -> None:
        """Finding 9: a lock timeout becomes LeadWriteBusy (a LeadWriteConflict
        subclass), which the MCP layer converts to a structured result."""
        line_id = self.add_lead()
        ledger = self.ledger()
        store = ledger.store_for("personal")
        snapshot = store.read_line_with_version(line_id)
        obs = list(ManualLeadAdapter(
            [replace(lead_from_line(snapshot[0]), notes="x")], action="edit").collect(domain="personal"))[0]

        real_connect = store.connect

        class LockedConn:
            """Wraps a real connection but fails BEGIN IMMEDIATE as if the write
            lock could not be acquired within the busy timeout."""

            def __init__(self, real: sqlite3.Connection):
                object.__setattr__(self, "_real", real)

            def execute(self, sql, *a, **k):
                if isinstance(sql, str) and sql.strip().upper().startswith("BEGIN IMMEDIATE"):
                    raise sqlite3.OperationalError("database is locked")
                return self._real.execute(sql, *a, **k)

            def __getattr__(self, name):
                return getattr(self._real, name)

            def __setattr__(self, name, value):
                setattr(self._real, name, value)

        with patch.object(store, "connect", side_effect=lambda: LockedConn(real_connect())):
            with self.assertRaises(LeadWriteBusy):
                store.apply_lead_update(obs, expected_version=snapshot[1])
        # LeadWriteBusy is a LeadWriteConflict, so the MCP handler converts it.
        self.assertTrue(issubclass(LeadWriteBusy, LeadWriteConflict))


if __name__ == "__main__":
    unittest.main()
