from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from waiting_on.cli import _lead_age, _render_lead_table, main

ROOT = Path(__file__).resolve().parents[1]
DEMO_FIXTURE = ROOT / "examples" / "demo-leads.json"

CONFIG_TOML = """
[[domains]]
name = "housing"

[profiles.home]
domains = ["housing"]
"""


class LeadTableRenderTest(unittest.TestCase):
    ROWS = [
        {
            "line_id": "lead:overdue",
            "name": "Overdue Lead",
            "org": "Example Realty",
            "ball": "us",
            "due": "2026-07-10",
            "notes": "note one",
            "created_at": "2026-07-08T09:00:00Z",
        },
        {
            "line_id": "lead:today",
            "name": "Due Today",
            "org": "",
            "ball": "them",
            "due": "2026-07-16",
            "notes": "a multi\nline note that is quite long and should be cut to one line",
            "created_at": "2026-07-16T01:00:00Z",
        },
    ]

    def test_plain_render_has_header_counts_and_one_line_per_lead(self) -> None:
        text = _render_lead_table(self.ROWS, width=100, today=date(2026, 7, 16), color=False)
        lines = text.splitlines()
        self.assertEqual(lines[0], "2 leads · 1 us / 1 them")
        self.assertTrue(lines[1].startswith("BALL NAME"))
        self.assertEqual(len(lines), 4)
        self.assertNotIn("\x1b[", text)
        self.assertIn("a multi line note", lines[3])

    def test_color_marks_overdue_red_and_due_today_yellow(self) -> None:
        text = _render_lead_table(self.ROWS, width=100, today=date(2026, 7, 16), color=True)
        overdue_line, today_line = text.splitlines()[2:4]
        self.assertIn("\x1b[1m\x1b[31m2026-07-10", overdue_line)
        self.assertIn("\x1b[33m2026-07-16", today_line)

    def test_long_fields_truncate_with_ellipsis_inside_width(self) -> None:
        rows = [dict(self.ROWS[0], name="N" * 60, notes="x" * 500)]
        text = _render_lead_table(rows, width=80, today=date(2026, 7, 16), color=False)
        body = text.splitlines()[2]
        self.assertIn("…", body)
        self.assertLessEqual(len(body), 80)

    def test_empty_rows_say_no_leads_match(self) -> None:
        self.assertEqual(
            _render_lead_table([], width=80, today=date(2026, 7, 16), color=False),
            "No leads match.",
        )

    def test_age_column_counts_days_and_tolerates_garbage(self) -> None:
        self.assertEqual(_lead_age("2026-07-08T09:00:00Z", date(2026, 7, 16)), "8d")
        self.assertEqual(_lead_age("", date(2026, 7, 16)), "?")
        self.assertEqual(_lead_age(None, date(2026, 7, 16)), "?")


class LeadListFilterCliTest(unittest.TestCase):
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
        self.assertEqual(self.run_cli("lead", "seed", str(DEMO_FIXTURE), json_out=True)[0], 0)

    def run_cli(self, *args: str, json_out: bool = False) -> tuple[int, str]:
        stdout = StringIO()
        stderr = StringIO()
        argv = (["--json"] if json_out else []) + list(args)
        with patch.dict(os.environ, self.env, clear=False), redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(argv)
        return code, stdout.getvalue()

    def run_json(self, *args: str) -> tuple[int, list]:
        code, out = self.run_cli(*args, json_out=True)
        return code, json.loads(out)

    def test_ball_filter_narrows_both_json_and_verbose_output(self) -> None:
        code, rows = self.run_json("lead", "list", "--ball", "us")
        self.assertEqual(code, 0)
        self.assertTrue(rows)
        self.assertTrue(all(row["ball"] == "us" for row in rows))
        code, text = self.run_cli("lead", "list", "--ball", "them")
        self.assertEqual(code, 0)
        self.assertNotIn("[us]", text)
        self.assertIn("[them]", text)

    def test_org_filter_is_case_insensitive_substring(self) -> None:
        code, rows = self.run_json("lead", "list", "--org", "demo")
        self.assertEqual(code, 0)
        self.assertEqual({row["org"] for row in rows}, {"Demo Homes"})

    def test_match_filter_searches_notes_and_thread_ref(self) -> None:
        code, rows = self.run_json("lead", "list", "--status", "all", "--match", "sample st")
        self.assertEqual(code, 0)
        self.assertTrue(rows)
        for row in rows:
            blob = " ".join(
                str(row.get(f, "")) for f in ("name", "org", "notes", "thread_ref", "line_id")
            ).lower()
            self.assertIn("sample st", blob)

    def test_limit_applies_after_filters(self) -> None:
        code, rows = self.run_json("lead", "list", "--ball", "them", "--limit", "1")
        self.assertEqual(code, 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ball"], "them")

    def test_table_mode_prints_columns_but_json_wins_over_table(self) -> None:
        code, text = self.run_cli("lead", "list", "--table")
        self.assertEqual(code, 0)
        self.assertIn("BALL NAME", text)
        self.assertNotIn("\x1b[", text)
        code, rows = self.run_json("lead", "list", "--table")
        self.assertEqual(code, 0)
        self.assertIsInstance(rows, list)
        self.assertTrue(all(isinstance(row, dict) for row in rows))

    def test_bare_lead_alias_still_lists_without_new_flags(self) -> None:
        code, rows = self.run_json("lead")
        self.assertEqual(code, 0)
        self.assertTrue(rows)


if __name__ == "__main__":
    unittest.main()
