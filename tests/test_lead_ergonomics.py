"""Phase 1 lead ergonomics: edit, row isolation, transactional writes, seed idempotence.

Covers review findings F2 (no due-date edit), F3 (one bad row bricks the queue),
C3 (non-transactional bump/done/edit race), and C4/C5 (seed idempotence + in-batch
duplicate ids). All fixtures are synthetic (Jane Realtor / 555 numbers style).
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from waiting_on.adapters.manual_leads import ManualLead, ManualLeadAdapter, lead_from_line
from waiting_on.cli import main
from waiting_on.config import WaitingOnConfig
from waiting_on.ledger import Ledger, LeadWriteConflict

SOLO_CONFIG_TOML = """
[[domains]]
name = "personal"

[profiles.solo]
domains = ["personal"]
"""


class LeadErgonomicsBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        config_path = root / "config.toml"
        config_path.write_text(SOLO_CONFIG_TOML, encoding="utf-8")
        self.env = {
            "WAITING_ON_CONFIG": str(config_path),
            "WAITING_ON_STATE_DIR": str(root / "state"),
            "WAITING_ON_REPORT_DIR": str(root / "reports"),
            "WAITING_ON_PROFILE": "solo",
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
            return Ledger(WaitingOnConfig.load(), profile="solo")

    def add_lead(self, **overrides: str) -> str:
        args = {
            "--name": "Jane Realtor",
            "--channel": "email",
            "--ball": "us",
            "--due": "2026-07-20",
            "--notes": "Initial note",
        }
        args.update(overrides)
        flat = [item for pair in args.items() for item in pair]
        code, added = self.run_json("lead", "add", *flat)
        self.assertEqual(code, 0, added)
        return added["added"]["line_id"]


class LeadEditTest(LeadErgonomicsBase):
    def test_edit_changes_due_and_records_an_event(self) -> None:
        line_id = self.add_lead()
        code, before = self.run_json("lead", "show", line_id)
        events_before = len(before["events"])

        code, edited = self.run_json("lead", "edit", line_id, "--due", "2026-08-15")
        self.assertEqual(code, 0, edited)
        self.assertEqual(edited["edited"]["due"], "2026-08-15")

        code, after = self.run_json("lead", "show", line_id)
        self.assertEqual(after["lead"]["due"], "2026-08-15")
        self.assertEqual(len(after["events"]), events_before + 1)

    def test_edit_updates_org_contact_and_notes_together(self) -> None:
        line_id = self.add_lead()
        code, edited = self.run_json(
            "lead", "edit", line_id,
            "--org", "New Brokerage", "--contact", "555-0175", "--notes", "Reschedule for Fri",
        )
        self.assertEqual(code, 0, edited)
        self.assertEqual(edited["edited"]["org"], "New Brokerage")
        self.assertEqual(edited["edited"]["contact"], "555-0175")
        self.assertEqual(edited["edited"]["notes"], "Reschedule for Fri")
        # due untouched because it was not supplied
        self.assertEqual(edited["edited"]["due"], "2026-07-20")

    def test_edit_rejects_a_bad_date(self) -> None:
        line_id = self.add_lead()
        code, result = self.run_json("lead", "edit", line_id, "--due", "08/15/2026")
        self.assertEqual(code, 1)
        self.assertIn("YYYY-MM-DD", result.get("error", ""))

    def test_edit_with_no_fields_is_refused(self) -> None:
        line_id = self.add_lead()
        code, result = self.run_json("lead", "edit", line_id)
        self.assertEqual(code, 1)
        self.assertIn("at least one", result.get("error", ""))

    def test_edit_that_changes_nothing_is_refused_as_a_noop(self) -> None:
        line_id = self.add_lead()
        code, result = self.run_json("lead", "edit", line_id, "--due", "2026-07-20")
        self.assertEqual(code, 1)
        self.assertIn("no-op", result.get("error", ""))


class LeadRowIsolationTest(LeadErgonomicsBase):
    def _inject_malformed_row(self, ledger: Ledger, line_id: str, meta: dict) -> None:
        store = ledger.store_for("personal")
        store.init()
        with store.connection() as conn:
            conn.execute(
                """
                INSERT INTO lines (line_id, domain, channel, state, ball, priority,
                                   adapter_meta_json, updated_at)
                VALUES (?, 'personal', 'lead', 'waiting_on_me', 'me', 'P2', ?, '2026-07-18T00:00:00Z')
                """,
                (line_id, json.dumps(meta)),
            )
            conn.commit()

    def test_one_bad_row_does_not_brick_the_queue(self) -> None:
        good_id = self.add_lead(**{"--name": "Pat Broker"})
        ledger = self.ledger()
        # A future adapter or hand-edit writes a lead row with no name and a
        # malformed due date. It must be skipped, not fatal.
        self._inject_malformed_row(
            ledger, "lead:broken-row", {"name": "", "channel": "email", "ball": "us", "due": "notadate"}
        )

        stderr = StringIO()
        with redirect_stderr(stderr):
            rows = self.ledger().lead_list()

        names = [row["name"] for row in rows]
        self.assertIn("Pat Broker", names)
        self.assertNotIn("", names)
        warning = stderr.getvalue()
        self.assertIn("skipping malformed lead", warning)
        # Field names are named; values never are.
        self.assertIn("name", warning)
        self.assertIn("due", warning)
        self.assertNotIn("notadate", warning)

    def test_warning_never_echoes_field_values(self) -> None:
        ledger = self.ledger()
        self._inject_malformed_row(
            ledger, "lead:secret-row",
            {"name": "Secret Person", "channel": "carrier-pigeon", "ball": "us"},
        )
        stderr = StringIO()
        with redirect_stderr(stderr):
            self.ledger().lead_list()
        warning = stderr.getvalue()
        self.assertIn("channel", warning)
        self.assertNotIn("carrier-pigeon", warning)
        self.assertNotIn("Secret Person", warning)


class LeadTransactionTest(LeadErgonomicsBase):
    def test_compare_and_swap_refuses_a_stale_write(self) -> None:
        """Deterministic CAS: a writer holding an out-of-date version is refused."""
        line_id = self.add_lead()
        ledger = self.ledger()
        name, store = ledger.find_line(line_id)
        stale_version = store.current_row_version(line_id)

        # A first writer commits, moving the version forward.
        ledger.update_lead(line_id, status="done", notes="Leased elsewhere", action="done")

        # A second writer built on the stale read now loses the compare-and-swap.
        current = lead_from_line(store.show_thread(line_id)["line"])
        stale_update = replace(current, ball="us", status="open", notes="Reopen me")
        obs = list(ManualLeadAdapter([stale_update], action="bump").collect(domain=name))[0]
        with self.assertRaises(LeadWriteConflict):
            store.apply_lead_update(obs, expected_version=stale_version)

        # The completed lead was not silently reopened.
        self.assertEqual(self.run_json("lead", "show", line_id)[1]["lead"]["status"], "done")

    def test_two_interleaved_writers_do_not_silently_clobber(self) -> None:
        """Two real threads read the same version, then both write; exactly one
        wins and the other is refused rather than silently reopening the lead."""
        line_id = self.add_lead()
        # Pre-init both connections' schema so the race is only over the write.
        self.ledger().lead_list()

        barrier = threading.Barrier(2)
        results: dict[str, str] = {}

        def writer(tag: str, *, status: str, ball: str, note: str) -> None:
            ledger = self.ledger()
            name, store = ledger.find_line(line_id)
            current = lead_from_line(store.show_thread(line_id)["line"])
            version = store.current_row_version(line_id)
            barrier.wait()  # both threads now hold the same version
            updated = replace(current, ball=ball, status=status, notes=note)
            obs = list(ManualLeadAdapter([updated], action="bump").collect(domain=name))[0]
            try:
                store.apply_lead_update(obs, expected_version=version)
                results[tag] = "ok"
            except LeadWriteConflict:
                results[tag] = "conflict"

        with patch.dict(os.environ, self.env, clear=False):
            done_thread = threading.Thread(
                target=writer, args=("done",), kwargs={"status": "done", "ball": "us", "note": "Closed"}
            )
            reopen_thread = threading.Thread(
                target=writer, args=("reopen",), kwargs={"status": "open", "ball": "us", "note": "Still live"}
            )
            done_thread.start()
            reopen_thread.start()
            done_thread.join()
            reopen_thread.join()

        outcomes = sorted(results.values())
        self.assertEqual(outcomes, ["conflict", "ok"], results)


class SeedIdempotenceTest(LeadErgonomicsBase):
    def _fixture(self, path: Path, leads: list[dict]) -> Path:
        path.write_text(json.dumps({"leads": leads}), encoding="utf-8")
        return path

    def test_reseeding_preserves_created_at_and_appends_no_events(self) -> None:
        fixture = self._fixture(
            Path(self.temp.name) / "leads.json",
            [{"id": "lead:jane-realtor", "name": "Jane Realtor", "channel": "email", "ball": "us",
              "status": "open", "notes": "Example Ave"}],
        )
        self.assertEqual(self.run_json("lead", "seed", str(fixture))[0], 0)
        first = self.run_json("lead", "show", "lead:jane-realtor")[1]
        created_first = first["lead"]["created_at"]
        events_first = len(first["events"])

        # Re-seed the identical fixture.
        self.assertEqual(self.run_json("lead", "seed", str(fixture))[0], 0)
        second = self.run_json("lead", "show", "lead:jane-realtor")[1]

        self.assertEqual(second["lead"]["created_at"], created_first)
        self.assertEqual(len(second["events"]), events_first)
        self.assertEqual(len(self.run_json("lead", "list")[1]), 1)

    def test_reseeding_changed_content_records_a_new_event(self) -> None:
        base = {"id": "lead:pat-broker", "name": "Pat Broker", "channel": "email", "ball": "us",
                "status": "open", "notes": "First"}
        fixture = self._fixture(Path(self.temp.name) / "leads.json", [base])
        self.assertEqual(self.run_json("lead", "seed", str(fixture))[0], 0)
        events_first = len(self.run_json("lead", "show", "lead:pat-broker")[1]["events"])

        changed = self._fixture(Path(self.temp.name) / "leads2.json", [{**base, "notes": "Second"}])
        self.assertEqual(self.run_json("lead", "seed", str(changed))[0], 0)
        shown = self.run_json("lead", "show", "lead:pat-broker")[1]
        self.assertEqual(len(shown["events"]), events_first + 1)
        self.assertEqual(shown["lead"]["notes"], "Second")

    def test_duplicate_ids_in_one_batch_are_rejected(self) -> None:
        fixture = self._fixture(
            Path(self.temp.name) / "dupes.json",
            [
                {"id": "lead:jane-realtor", "name": "Jane Realtor", "channel": "email", "ball": "us"},
                {"id": "lead:jane-realtor", "name": "Jane Again", "channel": "email", "ball": "them"},
            ],
        )
        code, result = self.run_json("lead", "seed", str(fixture))
        self.assertEqual(code, 1)
        self.assertIn("duplicate lead ids", result.get("error", ""))
        self.assertIn("lead:jane-realtor", result.get("error", ""))
        # Nothing was written.
        self.assertEqual(self.run_json("lead", "list", "--status", "all")[1], [])


class JsonPlacementTeachingTest(LeadErgonomicsBase):
    """A misplaced global flag (--json/--profile after the subcommand) is still a
    parsing error (SystemExit 2, per the frozen contract), but now teaches the
    exact corrected invocation instead of argparse's opaque complaint."""

    def _run_expecting_exit(self, *argv: str) -> tuple[int, str]:
        stderr = StringIO()
        with patch.dict(os.environ, self.env, clear=False), redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                main(list(argv))
        code = ctx.exception.code if isinstance(ctx.exception.code, int) else 1
        return code, stderr.getvalue()

    def test_trailing_json_teaches_the_correct_order(self) -> None:
        code, err = self._run_expecting_exit("lead", "list", "--json")
        self.assertEqual(code, 2)
        self.assertIn("--json must come before the subcommand", err)
        # A static shape with a placeholder, not the reconstructed argv.
        self.assertIn("global flags go first", err)

    def test_trailing_profile_names_the_flag_without_echoing_its_value(self) -> None:
        code, err = self._run_expecting_exit("lead", "list", "--profile", "solo", "--status", "open")
        self.assertEqual(code, 2)
        self.assertIn("--profile must come before the subcommand", err)
        # The teacher must NOT reconstruct the user's argv (that leaks values and
        # de-quotes shell hazards): the profile value never appears.
        self.assertNotIn("solo", err)

    def test_placement_teacher_never_leaks_private_argument_values(self) -> None:
        # A private --notes body sent with a misplaced --json must not be echoed
        # back (the red-team finding: reconstruction leaked the note and produced
        # an unquoted, shell-hazardous 'copyable' command).
        code, err = self._run_expecting_exit(
            "lead", "add", "--name", "X", "--channel", "email", "--ball", "us",
            "--notes", "SENSITIVE; rm -rf ~", "--json",
        )
        self.assertEqual(code, 2)
        self.assertNotIn("SENSITIVE", err)
        self.assertNotIn("rm -rf", err)

    def test_a_genuinely_unknown_flag_is_not_swallowed_by_the_teacher(self) -> None:
        # Non-global junk keeps argparse's normal usage error, not the teach path.
        code, err = self._run_expecting_exit("lead", "list", "--bogus")
        self.assertEqual(code, 2)
        self.assertIn("unrecognized arguments", err)


if __name__ == "__main__":
    unittest.main()
