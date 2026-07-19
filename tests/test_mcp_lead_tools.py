"""MCP lead tools: read/list, add/bump/done/edit, conflict path, tenant wall.

These exercise the module-level tool functions in ``waiting_on.mcp_server``
(the FastMCP wrappers and the stdio fallback both delegate to them), so the
tools are covered even where FastMCP is not installed. All fixtures are
synthetic (Jane Realtor / 555 style); no real lead values appear anywhere.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from waiting_on import mcp_server
from waiting_on.cli import main as cli_main
from waiting_on.ledger import TenantWallError
from waiting_on.storage import LeadWriteConflict

# The exporter's frozen required-field set; the MCP list tool must project the
# same row shape as the `--json lead list` machine contract it reuses.
CONTRACT_FIELDS = frozenset(
    {
        "line_id", "name", "org", "channel", "contact", "thread_ref",
        "status", "ball", "due", "notes", "created_at", "domain", "entity",
    }
)

SOLO_CONFIG_TOML = """
[[domains]]
name = "personal"

[profiles.solo]
domains = ["personal"]
"""


class McpLeadToolBase(unittest.TestCase):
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
        self._ctx = patch.dict(os.environ, self.env, clear=False)
        self._ctx.start()
        self.addCleanup(self._ctx.stop)

    def add_via_tool(self, **overrides: object) -> dict:
        payload = {
            "name": "Jane Realtor",
            "channel": "email",
            "ball": "us",
            "org": "Example Realty",
            "due": "2026-07-20",
            "notes": "Initial note",
        }
        payload.update(overrides)
        return mcp_server.lead_add_tool(**payload)["added"]


class LeadListToolTest(McpLeadToolBase):
    def test_list_returns_rows_in_the_frozen_contract_shape(self) -> None:
        self.add_via_tool()
        rows = mcp_server.lead_list_tool()
        self.assertTrue(rows)
        for row in rows:
            self.assertTrue(CONTRACT_FIELDS.issubset(row), CONTRACT_FIELDS.difference(row))
            self.assertEqual(row["entity"], "lead")
            self.assertEqual(row["domain"], "personal")

    def test_list_is_byte_identical_to_the_cli_json_projection(self) -> None:
        self.add_via_tool()
        self.add_via_tool(name="Pat Broker", ball="them", due="2026-08-01")

        tool_rows = mcp_server.lead_list_tool()

        from io import StringIO
        from contextlib import redirect_stdout

        stdout = StringIO()
        with redirect_stdout(stdout):
            cli_main(["--json", "lead", "list"])
        cli_rows = json.loads(stdout.getvalue())

        # Same projection, so the tool never drifts from the machine contract.
        self.assertEqual(tool_rows, cli_rows)

    def test_list_filters_match_the_cli(self) -> None:
        self.add_via_tool(name="Jane Realtor", ball="us")
        self.add_via_tool(name="Pat Broker", ball="them")
        ours = mcp_server.lead_list_tool(ball="us")
        self.assertEqual([r["name"] for r in ours], ["Jane Realtor"])
        matched = mcp_server.lead_list_tool(match="broker")
        self.assertEqual([r["name"] for r in matched], ["Pat Broker"])


class LeadWriteToolTest(McpLeadToolBase):
    def test_add_bump_done_edit_roundtrip(self) -> None:
        added = self.add_via_tool()
        line_id = added["line_id"]

        bumped = mcp_server.lead_bump_tool(line_id, ball="them", note="Application sent")
        self.assertEqual(bumped["bumped"]["ball"], "them")
        self.assertEqual(bumped["bumped"]["status"], "waiting")
        self.assertEqual(bumped["bumped"]["notes"], "Application sent")

        edited = mcp_server.lead_edit_tool(line_id, due="2026-09-01", org="New Brokerage")
        self.assertEqual(edited["edited"]["due"], "2026-09-01")
        self.assertEqual(edited["edited"]["org"], "New Brokerage")

        done = mcp_server.lead_done_tool(line_id, note="Leased elsewhere")
        self.assertEqual(done["done"]["status"], "done")

        # The done lead drops out of the default active queue.
        self.assertEqual(mcp_server.lead_list_tool(), [])
        self.assertTrue(mcp_server.lead_list_tool(status="all"))

    def test_edit_noop_is_refused(self) -> None:
        line_id = self.add_via_tool()["line_id"]
        with self.assertRaises(ValueError):
            mcp_server.lead_edit_tool(line_id, due="2026-07-20")


class LeadConflictPathTest(McpLeadToolBase):
    def test_lost_race_returns_a_structured_conflict_not_an_exception(self) -> None:
        """A lost compare-and-swap surfaces as an explicit conflict result that
        tells the agent to re-read and re-apply, and never auto-retries."""
        line_id = "lead:jane-realtor-abcd1234"

        real_call = mcp_server._call

        def flaky_call(command: str, **kwargs: object):
            if command == "lead-bump":
                raise LeadWriteConflict(line_id)
            return real_call(command, **kwargs)

        with patch.object(mcp_server, "_call", side_effect=flaky_call):
            result = mcp_server.lead_bump_tool(line_id, ball="us", note="Reopen")

        self.assertEqual(result["error"], "conflict")
        self.assertEqual(result["line_id"], line_id)
        self.assertIn("re-read", result["remedy"].lower())
        self.assertIn("do not blindly retry", result["remedy"].lower())

    def test_done_and_edit_also_convert_conflicts(self) -> None:
        line_id = "lead:pat-broker-99887766"
        with patch.object(mcp_server, "_call", side_effect=LeadWriteConflict(line_id)):
            self.assertEqual(mcp_server.lead_done_tool(line_id)["error"], "conflict")
            self.assertEqual(mcp_server.lead_edit_tool(line_id, notes="x")["error"], "conflict")


class LeadToolTenantWallTest(McpLeadToolBase):
    def test_list_rejects_a_domain_outside_the_profile(self) -> None:
        with self.assertRaises(TenantWallError):
            mcp_server.lead_list_tool(domain="clients")

    def test_write_rejects_a_domain_outside_the_profile(self) -> None:
        line_id = self.add_via_tool()["line_id"]
        with self.assertRaises(TenantWallError):
            mcp_server.lead_bump_tool(line_id, ball="us", note="x", domain="clients")


if __name__ == "__main__":
    unittest.main()
