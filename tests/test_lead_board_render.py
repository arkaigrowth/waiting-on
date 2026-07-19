from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

from render_lead_board import (
    build_board_html,
    main,
    query_rows,
    resolve_render_domains,
    sanitize_rows,
)

SAMPLE_ROWS = [
    {
        "line_id": "lead:jane-realtor",
        "name": "Jane Realtor",
        "org": "Example Realty",
        "channel": "email",
        "contact": "",
        "thread_ref": "123 Example Ave",
        "status": "waiting",
        "ball": "them",
        "due": "2026-07-20",
        "notes": "Example Ave application",
        "created_at": "2026-07-12T09:00:00Z",
        "domain": "housing",
        "entity": "lead",
    },
    {
        "line_id": "lead:hostile",
        "name": "</script><script>alert(1)</script>",
        "org": "Evil & Co <b>",
        "channel": "text",
        "contact": "555-0100",
        "thread_ref": "",
        "status": "open",
        "ball": "us",
        "due": "",
        "notes": 'quotes " and </SCRIPT> and é',
        "created_at": "",
        "domain": "housing",
        "entity": "lead",
    },
]


class BuildBoardHtmlTest(unittest.TestCase):
    def build(self) -> str:
        return build_board_html(
            SAMPLE_ROWS,
            generated_at="2026-07-16 12:00 CDT",
            regen_cmd="python3 scripts/render_lead_board.py --domain housing",
        )

    def test_is_deterministic_for_identical_input(self) -> None:
        self.assertEqual(self.build(), self.build())

    def test_embeds_rows_as_json_island_with_all_names(self) -> None:
        html = self.build()
        start = html.index('<script type="application/json" id="lead-data">')
        end = html.index("</script>", start)
        island = html[start:end].split(">", 1)[1].replace("<\\/", "</")
        rows = json.loads(island)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["name"], "Jane Realtor")
        self.assertEqual(rows[1]["notes"], 'quotes " and </SCRIPT> and é')

    def test_hostile_content_cannot_close_the_script_block(self) -> None:
        html = self.build()
        island_start = html.index('id="lead-data">') + len('id="lead-data">')
        island_end = html.index("</script>", island_start)
        island = html[island_start:island_end]
        self.assertNotIn("</script", island.lower())
        self.assertIn("<\\/script><script>alert(1)<\\/script>", island)

    def test_generated_at_and_regen_command_render_in_footer(self) -> None:
        html = self.build()
        self.assertIn("2026-07-16 12:00 CDT", html)
        self.assertIn("render_lead_board.py --domain housing", html)

    def test_sanitize_projects_unknown_fields_and_stringifies(self) -> None:
        rows = sanitize_rows([
            {"name": "X", "ball": "us", "secret_future_field": "leak-me", "due": None},
            "not-a-dict",
        ])
        self.assertEqual(len(rows), 1)
        self.assertNotIn("secret_future_field", rows[0])
        self.assertEqual(rows[0]["due"], "")
        self.assertEqual(
            set(rows[0]),
            {"line_id", "name", "org", "thread_ref",
             "status", "ball", "due", "notes", "created_at", "domain"},
        )
        html = build_board_html(
            [{"name": "X", "ball": "us", "secret_future_field": "leak-me"}],
            generated_at="t", regen_cmd="c",
        )
        self.assertNotIn("leak-me", html)

    def test_contact_and_channel_never_reach_the_page(self) -> None:
        html = self.build()
        self.assertNotIn("555-0100", html)
        self.assertNotIn('"contact"', html)
        self.assertNotIn('"channel"', html)

    def test_note_containing_a_template_token_stays_literal(self) -> None:
        rows = [dict(SAMPLE_ROWS[0], notes="ping me re __REGEN_CMD__ and __GENERATED_AT__")]
        html = build_board_html(rows, generated_at="STAMP", regen_cmd="CMD")
        self.assertIn("__REGEN_CMD__ and __GENERATED_AT__", html)

    def test_regen_command_with_ampersand_is_html_escaped(self) -> None:
        html = build_board_html(
            SAMPLE_ROWS, generated_at="t", regen_cmd="render.py --out 'a&b.html'"
        )
        self.assertIn("a&amp;b.html", html)

    def test_falsy_non_string_values_survive_sanitize(self) -> None:
        rows = sanitize_rows([{"name": 0, "ball": "us", "due": False}])
        self.assertEqual(rows[0]["name"], "0")
        self.assertEqual(rows[0]["due"], "False")


class RenderCliTest(unittest.TestCase):
    def test_input_file_to_out_file_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "rows.json"
            out = Path(tmp) / "board.html"
            src.write_text(json.dumps(SAMPLE_ROWS), encoding="utf-8")
            code = main(["--input", str(src), "--out", str(out)])
            self.assertEqual(code, 0)
            html = out.read_text(encoding="utf-8")
            self.assertIn("Jane Realtor", html)
            self.assertIn("Regenerable TWIN", html)

    def test_input_and_domain_are_mutually_exclusive(self) -> None:
        self.assertEqual(main(["--input", "x.json", "--domain", "housing"]), 2)

    def test_page_has_no_external_requests(self) -> None:
        html = build_board_html(SAMPLE_ROWS, generated_at="t", regen_cmd="c")
        for marker in ("http://", "https://", "src=", "@import", "url("):
            self.assertNotIn(marker, html)

    def test_html_parses_with_stdlib_parser(self) -> None:
        from html.parser import HTMLParser

        class Collector(HTMLParser):
            def __init__(self) -> None:
                super().__init__()
                self.tags: list[str] = []

            def handle_starttag(self, tag: str, attrs) -> None:
                self.tags.append(tag)

        parser = Collector()
        parser.feed(build_board_html(SAMPLE_ROWS, generated_at="t", regen_cmd="c"))
        for tag in ("html", "table", "script", "footer", "input"):
            self.assertIn(tag, parser.tags)


class BoardPolishTest(unittest.TestCase):
    """Multi-domain, partial-listing, color/context polish (feat/board-polish)."""

    def test_partial_banner_appears_only_when_rows_were_skipped(self) -> None:
        clean = build_board_html(SAMPLE_ROWS, generated_at="t", regen_cmd="c", skipped=0)
        self.assertNotIn("Partial data", clean)
        partial = build_board_html(SAMPLE_ROWS, generated_at="t", regen_cmd="c", skipped=3)
        self.assertIn("Partial data", partial)
        self.assertIn("3 malformed rows skipped", partial)
        self.assertIn('role="alert"', partial)
        # singular grammar for one row
        self.assertIn("1 malformed row skipped", build_board_html(SAMPLE_ROWS, generated_at="t", regen_cmd="c", skipped=1))

    def test_query_rows_treats_exit_3_as_partial_not_fatal(self) -> None:
        fake = SimpleNamespace(
            returncode=3,
            stdout=json.dumps([{"line_id": "lead:a", "name": "A"}]),
            stderr="waiting-on: warning: skipping malformed lead in domain 'personal' (invalid field(s): name)\n"
                   "waiting-on: warning: skipping malformed lead in domain 'personal' (invalid field(s): due)\n",
        )
        with patch("render_lead_board.subprocess.run", return_value=fake):
            rows, skipped = query_rows(profile="bare", domain="personal", limit=10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(skipped, 2)

    def test_query_rows_stays_fatal_on_other_nonzero(self) -> None:
        fake = SimpleNamespace(returncode=1, stdout="", stderr="boom")
        with patch("render_lead_board.subprocess.run", return_value=fake):
            with self.assertRaises(RuntimeError):
                query_rows(profile="bare", domain="personal", limit=10)

    def test_context_column_and_org_else_domain_fallback_are_wired(self) -> None:
        html = build_board_html(SAMPLE_ROWS, generated_at="t", regen_cmd="c")
        self.assertIn('label: "Context"', html)
        self.assertIn("contextValue", html)
        self.assertIn("row.org || row.domain", html)

    def test_semantic_color_tokens_and_glyph_labels_present(self) -> None:
        html = build_board_html(SAMPLE_ROWS, generated_at="t", regen_cmd="c")
        # ball=us -> action accent (blue); ball=them -> neutral waiting ink.
        for token in ("--accent-action", "--waiting-ink", ".ball.us", ".ball.them",
                      ".badge.soon", ".badge.overdue", ".badge.done", ".tile.us", ".tile.them"):
            self.assertIn(token, html)
        # color is never alone: glyphs ride with the labels.
        self.assertIn("US", html)
        self.assertIn("THEM", html)

    def test_filter_chips_carry_the_same_semantic_hues_as_rows_and_tiles(self) -> None:
        html = build_board_html(SAMPLE_ROWS, generated_at="t", regen_cmd="c")
        # The chip semantic classes and their hue bindings exist...
        for token in (".sem-us", ".sem-them", ".sem-done", "chipSemClass"):
            self.assertIn(token, html)
        self.assertIn("--sem: var(--accent-action)", html)  # us chip -> action blue
        self.assertIn("--sem: var(--waiting-ink)", html)    # them chip -> neutral gray
        self.assertIn("--sem: var(--status-good)", html)    # done chip -> muted green
        # ...the hue survives selection (colored border + text on aria-pressed)...
        self.assertIn('button.chip.sem[aria-pressed="true"]', html)
        # ...and the done chip keeps an icon + label pairing.
        self.assertIn("\\u2713 Done", html)

    def test_no_url_function_in_css(self) -> None:
        # The no-external-requests guard also forbids url(); keep it true after styling.
        self.assertNotIn("url(", build_board_html(SAMPLE_ROWS, generated_at="t", regen_cmd="c"))


CONFIG_TOML = """
[[domains]]
name = "personal"

[[domains]]
name = "clients"

[profiles.bare]
domains = ["personal", "clients"]

[profiles.solo]
domains = ["personal"]
"""


class ResolveRenderDomainsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        cfg = Path(self.temp.name) / "config.toml"
        cfg.write_text(CONFIG_TOML, encoding="utf-8")
        self.env = {
            "WAITING_ON_CONFIG": str(cfg),
            "WAITING_ON_STATE_DIR": str(Path(self.temp.name) / "state"),
            "WAITING_ON_REPORT_DIR": str(Path(self.temp.name) / "reports"),
        }

    def test_domain_all_expands_to_every_profile_allowed_domain(self) -> None:
        with patch.dict(os.environ, self.env, clear=False):
            domains = resolve_render_domains(profile="bare", requested=["all"])
        self.assertEqual(sorted(domains), ["clients", "personal"])

    def test_explicit_domains_pass_through(self) -> None:
        with patch.dict(os.environ, self.env, clear=False):
            self.assertEqual(resolve_render_domains(profile="bare", requested=["personal"]), ["personal"])

    def test_default_resolves_sole_domain_for_single_domain_profile(self) -> None:
        with patch.dict(os.environ, self.env, clear=False):
            self.assertEqual(resolve_render_domains(profile="solo", requested=None), ["personal"])


if __name__ == "__main__":
    unittest.main()
