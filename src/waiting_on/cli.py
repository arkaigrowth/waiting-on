from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .config import WaitingOnConfig
from .drafting import draft_body, preview, subject_for_reply
from .gmail_mcp import create_gmail_draft, load_fixture, refresh_from_gmail_mcp
from .ledger import Ledger
from .tuning import TuningConfig


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    parser = build_parser()
    args, extras = parser.parse_known_args(argv)
    if extras:
        # argparse rejects `--json`/`--profile` placed AFTER the subcommand with a
        # generic "unrecognized arguments" that teaches an agent nothing. These
        # are top-level global flags; catch the misplacement and show the exact
        # corrected invocation instead. The frozen contract command is unchanged;
        # this only improves the error for the wrong form.
        if _has_misplaced_global(extras):
            # Same failure mode as argparse (usage error -> SystemExit(2)), so the
            # frozen contract's "this is a parsing error" semantics are unchanged;
            # only the message improves.
            print(_placement_help(extras), file=sys.stderr)
            raise SystemExit(2)
        parser.error("unrecognized arguments: %s" % " ".join(extras))
    config = WaitingOnConfig.load()
    ledger = Ledger(config, profile=getattr(args, "profile", None))
    try:
        result = args.func(args, config, ledger)
    except Exception as exc:
        print(f"waiting-on: error: {exc}", file=sys.stderr)
        return 1
    if result is not None:
        _print_result(result, json_output=getattr(args, "json", False))
    # A handler may request a nonzero exit without raising (e.g. a machine list
    # that skipped malformed rows must fail closed while still printing rows).
    return getattr(args, "_exit_code", 0)


# `--json` and `--profile` are the only top-level global flags. argparse only
# accepts them before the subcommand; placed after, they land in the leftover
# args as an unhelpful "unrecognized arguments".
_GLOBAL_FLAGS = ("--json", "--profile")


def _has_misplaced_global(extras: list[str]) -> bool:
    return any(
        token in _GLOBAL_FLAGS or token.startswith("--profile=") for token in extras
    )


def _placement_help(extras: list[str]) -> str:
    """Build a corrective message for a misplaced global flag.

    Names ONLY the misplaced flag and shows the required shape with a
    placeholder. It deliberately never echoes the user's argv: the leftover
    tokens can carry private lead values (a `--notes` body) or shell-hazardous
    strings, and reconstructing them into a 'copyable' command both leaks the
    values and de-quotes the hazards."""
    names = _misplaced_global_names(extras)
    flags = " and ".join(names) or "--json/--profile"
    return (
        f"waiting-on: error: {flags} must come before the subcommand.\n"
        f"  global flags go first, e.g.: waiting-on --json --profile PROFILE lead list --status open"
    )


def _misplaced_global_names(extras: list[str]) -> list[str]:
    names: list[str] = []
    for token in extras:
        if token == "--json":
            names.append("--json")
        elif token == "--profile" or token.startswith("--profile="):
            names.append("--profile")
    return list(dict.fromkeys(names))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="waiting-on", description="Local open-loops ledger.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    parser.add_argument("--profile", help="Tenant profile selecting which domains are visible.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    refresh = subparsers.add_parser("refresh", help="Refresh the ledger from Gmail_multi or a fixture.")
    refresh.add_argument("--account", default="all", help="Gmail account email/alias, or 'all'.")
    refresh.add_argument("--days", type=int, default=None, help="Gmail newer_than window.")
    refresh.add_argument("--max-results", type=int, default=None, help="Max Gmail search results per account.")
    refresh.add_argument("--query", help="Override Gmail search query.")
    refresh.add_argument("--fixture", type=Path, help="Load a JSON fixture instead of Gmail_multi.")
    refresh.set_defaults(func=cmd_refresh)

    refresh_agents = subparsers.add_parser(
        "refresh-agents", help="Refresh agent-thread open loops (Claude Code + Codex sessions)."
    )
    refresh_agents.add_argument(
        "--idle-hours", type=float, default=2.0,
        help="A blocked session must be idle at least this long to count as a forgotten loop.",
    )
    refresh_agents.add_argument(
        "--max-age-days", type=float, default=14.0,
        help="Sessions idle longer than this are abandoned, not forgotten; not surfaced. 0 disables.",
    )
    refresh_agents.set_defaults(func=cmd_refresh_agents)

    refresh_voice = subparsers.add_parser(
        "refresh-voice", help="Refresh voice-queue open loops (JSONL event log; observe-only)."
    )
    refresh_voice.set_defaults(func=cmd_refresh_voice)

    lead = subparsers.add_parser("lead", help="Manage manual leads in the local ledger.")
    lead_sub = lead.add_subparsers(dest="lead_command")

    lead_add = lead_sub.add_parser("add", help="Add one manual lead.")
    lead_add.add_argument("--name", required=True)
    lead_add.add_argument("--org", default="")
    lead_add.add_argument("--channel", choices=["email", "text", "phone", "form"], required=True)
    lead_add.add_argument("--contact", default="")
    lead_add.add_argument("--thread-ref", default="")
    lead_add.add_argument("--status", choices=["open", "waiting", "done"])
    lead_add.add_argument("--ball", choices=["us", "them"], required=True)
    lead_add.add_argument("--due", default="", help="Optional due date in YYYY-MM-DD form.")
    lead_add.add_argument("--notes", default="")
    lead_add.add_argument("--domain", help="Domain to write to. Required unless the active profile allows exactly one.")
    lead_add.set_defaults(func=cmd_lead_add)

    lead_list = lead_sub.add_parser("list", help="List active leads with our ball first.")
    lead_list.add_argument("--status", choices=["open", "waiting", "done", "all"], default="open")
    lead_list.add_argument("--domain", help="Restrict to one allowed domain.")
    lead_list.add_argument("--limit", type=int, default=200)
    lead_list.add_argument("--ball", choices=["us", "them"], help="Only leads where this side holds the ball.")
    lead_list.add_argument("--org", help="Case-insensitive substring filter on the org field.")
    lead_list.add_argument(
        "--match", help="Case-insensitive substring filter across name, org, notes, thread-ref, and id."
    )
    lead_list.add_argument(
        "--table", action="store_true",
        help="Compact aligned-column view for humans. Ignored with --json; agents keep the verbose format.",
    )
    lead_list.set_defaults(func=cmd_lead_list)

    lead_done = lead_sub.add_parser("done", help="Mark a lead done.")
    lead_done.add_argument("line_id")
    lead_done.add_argument("--note", default=None)
    lead_done.add_argument("--domain")
    lead_done.set_defaults(func=cmd_lead_done)

    lead_bump = lead_sub.add_parser("bump", help="Update who has the ball and record a note.")
    lead_bump.add_argument("line_id")
    lead_bump.add_argument("--ball", choices=["us", "them"], required=True)
    lead_bump.add_argument("--note", required=True)
    lead_bump.add_argument("--domain")
    lead_bump.set_defaults(func=cmd_lead_bump)

    lead_edit = lead_sub.add_parser(
        "edit", help="Edit a lead's due date or details, recording an event.")
    lead_edit.add_argument("line_id")
    lead_edit.add_argument("--due", default=None, help="New due date in YYYY-MM-DD form (or '' to clear).")
    lead_edit.add_argument("--org", default=None, help="New org.")
    lead_edit.add_argument("--contact", default=None, help="New contact.")
    lead_edit.add_argument("--notes", default=None, help="New notes (replaces the visible note).")
    lead_edit.add_argument("--domain")
    lead_edit.set_defaults(func=cmd_lead_edit)

    lead_show = lead_sub.add_parser("show", help="Show one lead and its activity.")
    lead_show.add_argument("line_id")
    lead_show.add_argument("--domain")
    lead_show.set_defaults(func=cmd_lead_show)

    lead_seed = lead_sub.add_parser("seed", help="Import leads from a local JSON fixture.")
    lead_seed.add_argument("fixture", type=Path)
    lead_seed.add_argument("--domain", help="Domain to write to. Required unless the active profile allows exactly one.")
    lead_seed.set_defaults(func=cmd_lead_seed)

    lead.set_defaults(
        func=cmd_lead_list, status="open", domain=None, limit=200,
        ball=None, org=None, match=None, table=False,
    )

    loops = subparsers.add_parser("loops", help="Open loops across all allowed domains and channels.")
    loops.add_argument("--ball", choices=["me", "them", "none"], help="Filter by who has the ball.")
    loops.add_argument("--state", help="Filter by state.")
    loops.add_argument("--channel", help="Filter by channel (email, agent, ...).")
    loops.add_argument("--domain", help="Restrict to a single domain.")
    loops.add_argument("--idle-hours", type=float, default=None, help="View-time staleness threshold (agent lines).")
    loops.add_argument("--max-age-days", type=float, default=None, help="View-time max-age ceiling (agent lines).")
    loops.add_argument("--limit", type=int, default=200)
    loops.add_argument("--tui", action="store_true", help="Tab-separated line_id + display, one per row (for fzf).")
    loops.add_argument("--idle-delta", type=float, default=None, help="Adjust + persist idle-hours, then list (one process for the TUI).")
    loops.add_argument("--age-delta", type=float, default=None, help="Adjust + persist max-age-days, then list.")
    loops.add_argument("--with-header", action="store_true", help="Emit the status header as line 1 (fzf --header-lines=1).")
    loops.add_argument("--waiting", action="store_true", help="Only open loops (ball me or them); hides the resolved/no-action tail.")
    loops.set_defaults(func=cmd_loops)

    rules = subparsers.add_parser("rules", help="List, add, or disable view-time filter rules (rules.jsonl).")
    rules_sub = rules.add_subparsers(dest="rules_command")
    rules_list = rules_sub.add_parser("list", help="Show active rules.")
    rules_list.set_defaults(func=cmd_rules_list)
    rules_add = rules_sub.add_parser("add", help="Append a rule (hide/show/pin what the view shows; never acts).")
    rules_add.add_argument("--action", choices=["hide", "show", "pin"], required=True)
    rules_add.add_argument("--id", help="Stable rule id (default: derived from the match).")
    rules_add.add_argument("--domain")
    rules_add.add_argument("--channel")
    rules_add.add_argument("--state")
    rules_add.add_argument("--ball", choices=["me", "them", "none"])
    rules_add.add_argument("--sender-regex")
    rules_add.add_argument("--title-regex")
    rules_add.add_argument("--older-than-days", type=float)
    rules_add.add_argument("--note", default="")
    rules_add.add_argument("--utterance", default="", help="The NL request that produced this rule (persisted verbatim).")
    rules_add.set_defaults(func=cmd_rules_add)
    rules_disable = rules_sub.add_parser("disable", help="Disable a rule by id (reversible; appends, never deletes).")
    rules_disable.add_argument("rule_id")
    rules_disable.set_defaults(func=cmd_rules_disable)
    rules.set_defaults(func=cmd_rules_list)

    tune = subparsers.add_parser("tune", help="Show or adjust view-time tuning thresholds (persists tuning.toml).")
    tune.add_argument("--idle-hours", type=float, default=None, help="Set idle threshold (hours).")
    tune.add_argument("--max-age-days", type=float, default=None, help="Set max-age ceiling (days).")
    tune.add_argument("--idle-delta", type=float, default=None, help="Adjust idle threshold by this many hours.")
    tune.add_argument("--age-delta", type=float, default=None, help="Adjust max-age ceiling by this many days.")
    tune.add_argument("--header", action="store_true", help="Print a compact one-line header (for the TUI).")
    tune.set_defaults(func=cmd_tune)

    pane = subparsers.add_parser("pane", help="Compact open-loops view for a cmux/terminal pane.")
    pane.add_argument("--domain", help="Restrict to a single domain.")
    pane.add_argument("--width", type=int, default=None, help="Pane width (default: $COLUMNS or 72).")
    pane.add_argument("--them", action="store_true", help="Also show loops waiting on them.")
    pane.add_argument("--idle-hours", type=float, default=None, help="View-time staleness threshold (agent lines).")
    pane.add_argument("--max-age-days", type=float, default=None, help="View-time max-age ceiling (agent lines).")
    pane.add_argument("--limit", type=int, default=40)
    pane.set_defaults(func=cmd_pane)

    list_cmd = subparsers.add_parser("list", help="Alias of loops for one domain (email-era name).")
    list_cmd.add_argument("--ball", choices=["me", "them", "none"], help="Filter by who has the ball.")
    list_cmd.add_argument("--state", help="Filter by state.")
    list_cmd.add_argument("--channel", help="Filter by channel.")
    list_cmd.add_argument("--domain", help="Restrict to a single domain.")
    list_cmd.add_argument("--limit", type=int, default=50)
    list_cmd.set_defaults(func=cmd_loops)

    show = subparsers.add_parser("show", help="Show a line with evidence snippets.")
    show.add_argument("thread_key", metavar="line_id")
    show.add_argument("--domain", help="Restrict lookup to a single domain.")
    show.add_argument("--brief", action="store_true", help="Human-readable card instead of JSON.")
    show.set_defaults(func=cmd_show)

    draft = subparsers.add_parser("draft", help="Prepare a safe reply draft (email lines only).")
    draft.add_argument("thread_key", metavar="line_id")
    draft.add_argument("--domain", help="Restrict lookup to a single domain.")
    draft.add_argument("--tone", choices=["concise", "warm"], default="concise")
    draft.add_argument("--body", help="Use an explicit draft body instead of the deterministic template.")
    draft.add_argument("--create-gmail-draft", action="store_true", help="Create a Gmail draft through Gmail_multi. Never sends.")
    draft.set_defaults(func=cmd_draft)

    health = subparsers.add_parser("health", help="Show waiting-on health across allowed domains.")
    health.set_defaults(func=cmd_health)

    export = subparsers.add_parser("export", help="Export one domain's waiting-on data.")
    export.add_argument("--format", choices=["sqlite", "jsonl", "parquet"], required=True)
    export.add_argument("--domain", help="Domain to export (default: default).")
    export.add_argument("--output", type=Path)
    export.set_defaults(func=cmd_export)

    paths = subparsers.add_parser("paths", help="Show config, state, report, and export paths.")
    paths.set_defaults(func=cmd_paths)

    reset = subparsers.add_parser("reset", help="Delete local waiting-on state. Never touches Gmail.")
    reset.add_argument("--yes", action="store_true", help="Confirm deletion of local waiting-on state.")
    reset.add_argument("--domain", help="Domain to reset (default: default).")
    reset.add_argument("--keep-reports", action="store_true", help="Keep generated Markdown/JSON reports.")
    reset.add_argument("--include-exports", action="store_true", help="Also delete generated exports.")
    reset.set_defaults(func=cmd_reset)

    return parser


def cmd_refresh(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any]:
    if args.fixture:
        messages = load_fixture(args.fixture, store_body_snippet=config.store_body_snippets)
        source = f"fixture:{args.fixture}"
    else:
        messages = refresh_from_gmail_mcp(
            config,
            account=args.account,
            days=args.days or config.default_days,
            max_results=args.max_results or config.default_max_results,
            query=args.query,
        )
        source = "gmail_mcp"
    result = ledger.refresh_email(messages, source=source)
    result["allowed_domains"] = list(ledger.allowed_domains)
    return result


def cmd_refresh_agents(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any]:
    result = ledger.refresh_agents(
        idle_hours=args.idle_hours,
        max_age_days=getattr(args, "max_age_days", 14.0),
    )
    result["allowed_domains"] = list(ledger.allowed_domains)
    return result


def cmd_refresh_voice(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any]:
    result = ledger.refresh_voice()
    result["allowed_domains"] = list(ledger.allowed_domains)
    return result


def _resolve_write_domain(args: argparse.Namespace, ledger: Ledger) -> str:
    """Resolve the domain a write command should target.

    An explicit `--domain` always wins. Otherwise default to the profile's
    sole allowed domain; a profile allowing more than one domain has no safe
    default, so the caller must say which one."""
    domain = getattr(args, "domain", None)
    if domain:
        return domain
    allowed = ledger.allowed_domains
    if len(allowed) == 1:
        return allowed[0]
    raise ValueError(
        "--domain is required: the active profile allows more than one domain "
        f"({', '.join(allowed) or 'none'})"
    )


def cmd_lead_add(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any]:
    from .adapters.manual_leads import ManualLead

    del config
    domain = _resolve_write_domain(args, ledger)
    status = args.status or ("waiting" if args.ball == "them" else "open")
    lead = ManualLead.from_payload(
        {
            "name": args.name,
            "org": args.org,
            "channel": args.channel,
            "contact": args.contact,
            "thread_ref": args.thread_ref,
            "status": status,
            "ball": args.ball,
            "due": args.due,
            "notes": args.notes,
        }
    )
    return {"added": ledger.add_leads(domain, [lead])[0]}


LEAD_STATUS_CHOICES = ("open", "waiting", "done", "all")
LEAD_BALL_CHOICES = ("us", "them")


def cmd_lead_list(
    args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger
) -> list[dict[str, Any]] | dict[str, Any] | None:
    del config
    # Validate filters here (not only in argparse) so the MCP tool, which builds
    # args directly, rejects a bad status/ball with a clear error instead of
    # returning a misleading empty list.
    _validate_lead_filters(args)
    limit = args.limit
    if limit is None:
        limit = 200
    # Fetch past the caller's limit so the filters below see the full queue; the
    # user's limit is applied after filtering.
    skipped: list[dict[str, Any]] = []
    rows = ledger.lead_list(
        status=args.status, domain=args.domain, limit=max(limit, 100000), skipped=skipped
    )
    rows = _filter_leads(
        rows,
        ball=getattr(args, "ball", None),
        org=getattr(args, "org", None),
        match=getattr(args, "match", None),
    )
    rows = rows[:limit]
    json_mode = getattr(args, "json", False)
    if getattr(args, "table", False) and not json_mode:
        # Human/table output keeps pure skip-and-warn: the warning already went
        # to stderr; do not fail the exit code for an interactive reader.
        print(_render_lead_table(rows))
        return None
    if skipped and json_mode:
        if getattr(args, "_mcp", False):
            # A machine consumer must be able to tell a partial listing from a
            # genuinely empty queue; hand it a structured marker alongside rows.
            return {"error": "partial_listing", "skipped": len(skipped), "leads": rows}
        # CLI --json: still print the array, but exit 3 so an exporter fails
        # closed instead of ingesting a falsely-empty or partial snapshot.
        args._exit_code = 3
    return rows


def _validate_lead_filters(args: argparse.Namespace) -> None:
    status = getattr(args, "status", None) or "open"
    if status not in LEAD_STATUS_CHOICES:
        raise ValueError(
            f"invalid --status '{status}'; choose one of {', '.join(LEAD_STATUS_CHOICES)}"
        )
    ball = getattr(args, "ball", None)
    if ball is not None and ball not in LEAD_BALL_CHOICES:
        raise ValueError(
            f"invalid --ball '{ball}'; choose one of {', '.join(LEAD_BALL_CHOICES)}"
        )


def _filter_leads(
    rows: list[dict[str, Any]],
    *,
    ball: str | None = None,
    org: str | None = None,
    match: str | None = None,
) -> list[dict[str, Any]]:
    if ball:
        rows = [row for row in rows if row.get("ball") == ball]
    if org:
        needle = org.lower()
        rows = [row for row in rows if needle in str(row.get("org", "")).lower()]
    if match:
        needle = match.lower()
        rows = [
            row
            for row in rows
            if any(
                needle in str(row.get(field, "")).lower()
                for field in ("name", "org", "notes", "thread_ref", "line_id")
            )
        ]
    return rows


def cmd_lead_done(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any]:
    del config
    return {
        "done": ledger.update_lead(
            args.line_id,
            domain=args.domain,
            status="done",
            notes=args.note,
            action="done",
        )
    }


def cmd_lead_bump(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any]:
    del config
    return {
        "bumped": ledger.update_lead(
            args.line_id,
            domain=args.domain,
            ball=args.ball,
            status="open" if args.ball == "us" else "waiting",
            notes=args.note,
            action="bump",
        )
    }


def cmd_lead_edit(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any]:
    del config
    edits = {"due": args.due, "org": args.org, "contact": args.contact, "notes": args.notes}
    if all(value is None for value in edits.values()):
        raise ValueError(
            "lead edit needs at least one of --due, --org, --contact, or --notes"
        )
    return {
        "edited": ledger.update_lead(
            args.line_id,
            domain=args.domain,
            action="edit",
            **edits,
        )
    }


def cmd_lead_show(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any]:
    del config
    return ledger.lead_show(args.line_id, domain=args.domain)


def cmd_lead_seed(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any]:
    from .adapters.manual_leads import ManualLead

    del config
    domain = _resolve_write_domain(args, ledger)
    try:
        payload = json.loads(args.fixture.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"could not read lead fixture: {args.fixture}") from exc
    raw_leads = payload.get("leads") if isinstance(payload, dict) else payload
    if not isinstance(raw_leads, list):
        raise ValueError("lead fixture must be a JSON list or an object with a 'leads' list")
    leads = [ManualLead.from_payload(item) for item in raw_leads if isinstance(item, dict)]
    if len(leads) != len(raw_leads):
        raise ValueError("every lead fixture item must be a JSON object")
    _reject_duplicate_ids(leads)
    return {"seeded": ledger.seed_leads(domain, leads), "count": len(leads)}


def _reject_duplicate_ids(leads: list[Any]) -> None:
    """Fail loudly if two fixture rows share an explicit id.

    Without this, both rows upsert onto one line and their event histories
    commingle silently, so an agent treating seed as a safe reconcile step
    corrupts state. Auto-generated ids are unique and never collide here."""
    seen: set[str] = set()
    duplicates: list[str] = []
    for lead in leads:
        if lead.line_id and lead.line_id in seen:
            duplicates.append(lead.line_id)
        seen.add(lead.line_id)
    if duplicates:
        unique = ", ".join(sorted(set(duplicates)))
        raise ValueError(f"duplicate lead ids in fixture: {unique}")


def cmd_rules_list(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> list[dict[str, Any]]:
    from .rules_engine import RuleSet

    return [rule.to_payload() for rule in RuleSet.load().rules]


def cmd_rules_add(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any]:
    import hashlib

    from .rules_engine import Rule, append_rule

    match: dict[str, Any] = {}
    for key, value in (
        ("domain", args.domain),
        ("channel", args.channel),
        ("state", args.state),
        ("ball", args.ball),
        ("sender_regex", args.sender_regex),
        ("title_regex", args.title_regex),
        ("older_than_days", args.older_than_days),
    ):
        if value is not None:
            match[key] = value
    if not match:
        raise ValueError("a rule needs at least one match condition (--domain/--channel/--sender-regex/...)")
    rule_id = args.id or f"{args.action}-{hashlib.sha256(json.dumps(match, sort_keys=True).encode()).hexdigest()[:8]}"
    rule = Rule(
        id=rule_id,
        action=args.action,
        match=match,
        note=args.note,
        source_utterance=args.utterance,
    )
    path = append_rule(rule)
    return {"added": rule.to_payload(), "rules_file": str(path)}


def cmd_rules_disable(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any]:
    from .rules_engine import Rule, RuleSet, append_rule, default_rules_path

    # Reconstruct the latest version of the rule (including disabled ones) so we
    # can append a disabled copy - the log is append-only, never edited.
    latest: dict[str, Rule] = {}
    path = default_rules_path()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                payload = json.loads(line)
            except (ValueError, TypeError):
                continue
            if isinstance(payload, dict):
                rule = Rule.from_payload(payload)
                if rule is not None:
                    latest[rule.id] = rule
    rule = latest.get(args.rule_id)
    if rule is None:
        raise ValueError(f"no rule with id: {args.rule_id}")
    disabled = Rule(
        id=rule.id, action=rule.action, match=rule.match,
        note=rule.note, source_utterance=rule.source_utterance, disabled=True,
    )
    append_rule(disabled)
    return {"disabled": rule.id, "active_rules": len(RuleSet.load().rules)}


def cmd_tune(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any] | None:
    current = TuningConfig.load()
    idle = current.idle_hours
    age = current.max_age_days
    if args.idle_hours is not None:
        idle = args.idle_hours
    if args.idle_delta is not None:
        idle = idle + args.idle_delta
    if args.max_age_days is not None:
        age = args.max_age_days
    if args.age_delta is not None:
        age = age + args.age_delta
    idle = max(0.0, round(idle, 2))
    age = max(0.0, round(age, 2))
    updated = TuningConfig(idle_hours=idle, max_age_days=age)
    changed = updated != current
    if changed:
        updated.save()
    if args.header:
        age_label = "off" if age == 0 else f"≤{_num(age)}d"
        try:
            on_me = len(ledger.loops(ball="me", tuning=updated))
            on_them = len(ledger.loops(ball="them", tuning=updated))
            counts = f"⏳ {on_me} on you · {on_them} on them   "
        except Exception:
            counts = ""
        print(
            f"{counts}idle ≥{_num(idle)}h  age {age_label}"
            f"   [ ]idle  {{ }}age  ⏎show  ^R rescan  ^E draft"
        )
        return None
    return {"idle_hours": idle, "max_age_days": age, "changed": changed}


def _num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def cmd_pane(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> None:
    width = args.width or _int_env("COLUMNS", 72)
    width = max(32, min(width, 120))
    domain = getattr(args, "domain", None)
    tuning = _tuning_from_args(args)
    on_me = ledger.loops(ball="me", domain=domain, limit=args.limit, tuning=tuning)
    on_them = ledger.loops(ball="them", domain=domain, limit=args.limit, tuning=tuning) if args.them else []

    print(_render_pane(on_me, on_them, width=width, allowed=ledger.allowed_domains))


def _render_pane(
    on_me: list[dict[str, Any]],
    on_them: list[dict[str, Any]],
    *,
    width: int,
    allowed: tuple[str, ...],
) -> str:
    from .models import iso_now

    lines: list[str] = []
    rule = "─" * width
    header = f"OPEN LOOPS  ·  {len(on_me)} on you"
    if on_them:
        header += f"  ·  {len(on_them)} on them"
    lines.append(header[:width])
    lines.append(f"{iso_now()}  ·  {'/'.join(allowed) or 'default'}"[:width])
    lines.append(rule)
    lines.extend(_render_pane_section("● ON YOU", on_me, width))
    if on_them:
        lines.append("")
        lines.extend(_render_pane_section("○ ON THEM", on_them, width))
    return "\n".join(lines)


def _render_pane_section(title: str, rows: list[dict[str, Any]], width: int) -> list[str]:
    out = [title]
    if not rows:
        out.append("  (clear)")
        return out
    for row in rows:
        tag = f"{row['priority']} {row.get('domain', '?')}/{row.get('channel', '?')}"
        title_text = row.get("title") or row.get("line_id") or ""
        head = f"  {tag}  "
        out.append((head + title_text)[:width])
        counterpart = row.get("counterpart") or ""
        if counterpart:
            out.append(f"       ↳ {counterpart}"[:width])
    return out


def _int_env(name: str, fallback: int) -> int:
    import os

    try:
        return int(os.environ.get(name, "") or fallback)
    except (TypeError, ValueError):
        return fallback


def _tuning_from_args(args: argparse.Namespace) -> TuningConfig:
    tuning = TuningConfig.load()
    # Deltas adjust AND persist (the TUI's one-process-per-keypress path).
    idle_delta = getattr(args, "idle_delta", None)
    age_delta = getattr(args, "age_delta", None)
    if idle_delta is not None or age_delta is not None:
        tuning = TuningConfig(
            idle_hours=max(0.0, round(tuning.idle_hours + (idle_delta or 0.0), 2)),
            max_age_days=max(0.0, round(tuning.max_age_days + (age_delta or 0.0), 2)),
        )
        tuning.save()
    return tuning.with_overrides(
        idle_hours=getattr(args, "idle_hours", None),
        max_age_days=getattr(args, "max_age_days", None),
    )


def _header_line(ledger: Ledger, tuning: TuningConfig, *, ball: str | None = None) -> str:
    age_label = "off" if tuning.max_age_days == 0 else f"≤{_num(tuning.max_age_days)}d"
    try:
        on_me = len(ledger.loops(ball="me", tuning=tuning))
        on_them = len(ledger.loops(ball="them", tuning=tuning))
        counts = (
            f"\033[38;5;209m● {on_me} on you\033[0m · "
            f"\033[38;5;110m○ {on_them} on them\033[0m   "
        )
    except Exception:
        counts = ""
    bold = "\033[1m"
    dim = "\033[2m"
    off = "\033[0m"
    showing = ""
    if ball == "me":
        showing = f"  {dim}(showing only on-you){off}"
    elif ball == "them":
        showing = f"  {dim}(showing only on-them){off}"
    return (
        f"{counts}{showing}{dim}dials:{off} idle ≥{bold}{_num(tuning.idle_hours)}h{off}"
        f"  age {bold}{age_label}{off}"
        f"   {dim}[ ]idle · {{ }}age · ⏎ open · ? help{off}"
    )


def cmd_loops(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> list[dict[str, Any]] | None:
    tuning = _tuning_from_args(args)  # applies + persists any --idle-delta/--age-delta ONCE
    rows = ledger.loops(
        ball=args.ball,
        state=args.state,
        channel=getattr(args, "channel", None),
        domain=getattr(args, "domain", None),
        limit=args.limit,
        tuning=tuning,
        waiting=getattr(args, "waiting", False),
    )
    if getattr(args, "tui", False):
        if getattr(args, "with_header", False):
            # The dummy first field matters: fzf's --with-nth=2.. applies to
            # header lines too, so an untabbed header would render as nothing.
            print(f"__header__\t{_header_line(ledger, tuning, ball=args.ball)}")
        for row in rows:
            ball = row.get("ball")
            glyph = "\033[38;5;209m●\033[0m" if ball == "me" else ("\033[38;5;110m○\033[0m" if ball == "them" else "·")
            # Priority is hidden while every waiting line is P2 (a column that
            # never varies is noise); it returns when triage scoring exists.
            # P1 would still be worth shouting about:
            p1 = "\033[31mP1!\033[0m " if row.get("priority") == "P1" else ""
            # Fixed-width tag column so titles align into a scannable grid.
            tag_plain = f"{row.get('domain','?')}/{row.get('channel','?')}"
            tag = f"\033[2m{tag_plain:<15}\033[0m"
            display = f"{glyph} {tag} {p1}{row.get('title','')}"
            # Counterpart is signal for email (who you owe); for agent/voice it
            # just repeats the channel - drop it there to cut the noise.
            counterpart = row.get("counterpart") or ""
            if counterpart and row.get("channel") == "email":
                display += f"  \033[2m↳ {counterpart}\033[0m"
            print(f"{row['line_id']}\t{display}")
        return None
    return rows


def cmd_show(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any] | None:
    _, store = ledger.find_line(args.thread_key, domain=getattr(args, "domain", None))
    shown = store.show_thread(args.thread_key)
    if getattr(args, "brief", False):
        print(_brief_card(shown))
        return None
    return shown


_STATE_LABELS = {
    "waiting_on_me": ("\033[38;5;209m", "● waiting on YOU"),
    "waiting_on_them": ("\033[38;5;110m", "○ waiting on them"),
    "resolved": ("\033[32m", "✓ resolved"),
    "ignored": ("\033[2m", "- ignored"),
    "no_action": ("\033[2m", "· nothing owed"),
}


def _brief_card(shown: dict[str, Any]) -> str:
    line = shown.get("line") or shown.get("thread") or {}
    bold, dim, off = "\033[1m", "\033[2m", "\033[0m"
    color, label = _STATE_LABELS.get(line.get("state", ""), (dim, line.get("state", "?")))
    out: list[str] = []
    out.append(f"{bold}{line.get('title') or '(untitled)'}{off}")
    out.append(f"{color}{label}{off}   {dim}{line.get('domain','?')}/{line.get('channel','?')}{off}")
    if line.get("counterpart") and line.get("channel") == "email":
        out.append(f"{dim}with{off} {line['counterpart']}")
    if line.get("last_event_at"):
        out.append(f"{dim}last activity{off} {line['last_event_at']}  {dim}({line.get('last_event_direction','')}){off}")
    reasons = line.get("reason_codes") or []
    if reasons:
        out.append(f"{dim}why:{off} " + ", ".join(str(r).replace("_", " ") for r in reasons))
    if line.get("evidence"):
        out.append("")
        out.append(f"{dim}“{off}{line['evidence']}{dim}”{off}")
    events = shown.get("events") or []
    if events:
        out.append("")
        out.append(f"{dim}recent activity{off}")
        for event in events[-6:]:
            ts = (event.get("ts") or "")[:16].replace("T", " ")
            actor = event.get("actor") or ""
            summary = (event.get("summary") or "")[:90]
            out.append(f"  {dim}{ts}{off}  {actor:<10} {summary}")
    out.append("")
    out.append(f"{dim}id {line.get('line_id','')}{off}")
    return "\n".join(out)


def cmd_draft(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any]:
    _, store = ledger.find_line(args.thread_key, domain=getattr(args, "domain", None))
    shown = store.show_thread(args.thread_key)
    thread = shown["thread"]
    if thread.get("channel") != "email":
        raise ValueError(f"draft is only supported for email lines, not '{thread.get('channel')}'")
    body = args.body or draft_body(
        counterpart=thread["counterpart"],
        evidence=thread["evidence"],
        tone=args.tone,
    )
    subject = subject_for_reply(thread["subject"])
    result: dict[str, Any] = {
        "created_gmail_draft": False,
        "thread_key": args.thread_key,
        "account": thread["account"],
        "to": thread["counterpart"],
        "subject": subject,
        "body": body,
        "safety": "No email was sent.",
    }
    gmail_draft_id: str | None = None
    if args.create_gmail_draft:
        gmail_result = create_gmail_draft(
            config,
            account=thread["account"],
            to=thread["counterpart"],
            subject=subject,
            body=body,
            thread_id=thread["gmail_thread_id"],
        )
        gmail_draft_id = str(gmail_result.get("id") or "")
        result["created_gmail_draft"] = True
        result["gmail_result"] = gmail_result
    store.record_draft(
        thread_key=args.thread_key,
        account=thread["account"],
        gmail_draft_id=gmail_draft_id,
        to_raw=thread["counterpart"],
        subject=subject,
        body_preview=preview(body),
    )
    return result


def cmd_health(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any]:
    return ledger.health()


def cmd_export(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any]:
    domain = getattr(args, "domain", None) or "default"
    store = ledger.store_for(domain)
    path = store.export(format_name=args.format, output=args.output)
    return {"format": args.format, "domain": domain, "path": str(path)}


def cmd_paths(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any]:
    paths = config.paths
    return {
        "config": str(paths.config_path),
        "state_dir": str(paths.state_dir),
        "database": str(paths.db_path),
        "domains_dir": str(paths.domains_dir),
        "report_dir": str(paths.report_dir),
        "export_dir": str(paths.export_dir),
        "allowed_domains": list(ledger.allowed_domains),
    }


def cmd_reset(args: argparse.Namespace, config: WaitingOnConfig, ledger: Ledger) -> dict[str, Any]:
    if not args.yes:
        raise ValueError("reset requires --yes because it deletes local waiting-on state")
    domain = getattr(args, "domain", None) or "default"
    return ledger.store_for(domain).reset(
        include_reports=not args.keep_reports,
        include_exports=bool(args.include_exports),
    )


_ANSI = {
    "reset": "\x1b[0m",
    "bold": "\x1b[1m",
    "dim": "\x1b[2m",
    "red": "\x1b[31m",
    "yellow": "\x1b[33m",
}


def _render_lead_table(
    rows: list[dict[str, Any]],
    *,
    width: int | None = None,
    today: date | None = None,
    color: bool | None = None,
) -> str:
    """Compact aligned-column lead view. The verbose default output and the
    --json contract are unchanged; agents keep parsing those."""
    if color is None:
        color = sys.stdout.isatty()
    if today is None:
        today = date.today()
    if width is None:
        width = shutil.get_terminal_size((120, 24)).columns

    def paint(text: str, *styles: str) -> str:
        if not color or not styles:
            return text
        return "".join(_ANSI[s] for s in styles) + text + _ANSI["reset"]

    if not rows:
        return "No leads match."

    def cell(value: Any, cap: int) -> str:
        text = " ".join(str(value or "").split())
        return text if len(text) <= cap else text[: cap - 1] + "…"

    name_w = max(max((len(cell(r.get("name"), 28)) for r in rows), default=4), len("NAME"))
    org_w = max(max((len(cell(r.get("org"), 16)) for r in rows), default=3), len("ORG"))
    ages = [_lead_age(r.get("created_at"), today) for r in rows]
    age_w = max(max((len(a) for a in ages), default=3), len("AGE"))
    fixed = 4 + 1 + name_w + 1 + org_w + 1 + 10 + 1 + age_w + 1
    note_w = width - fixed
    if note_w < 16:
        shrink = min(16 - note_w, max(name_w - 12, 0))
        name_w -= shrink
        fixed -= shrink
        note_w = max(width - fixed, 16)

    us = sum(1 for r in rows if r.get("ball") == "us")
    lines = [
        f"{len(rows)} leads · {us} us / {len(rows) - us} them",
        f"{'BALL':<4} {'NAME':<{name_w}} {'ORG':<{org_w}} {'DUE':<10} {'AGE':<{age_w}} NOTE",
    ]
    for row, age in zip(rows, ages):
        ball = row.get("ball", "?")
        ball_cell = paint(f"{ball:<4}", *(("bold", "yellow") if ball == "us" else ("dim",)))
        due = row.get("due") or ""
        due_styles: tuple[str, ...] = ()
        if due:
            try:
                due_date = date.fromisoformat(due)
                if due_date < today:
                    due_styles = ("bold", "red")
                elif due_date == today:
                    due_styles = ("yellow",)
            except ValueError:
                pass
        due_cell = paint(f"{due:<10}", *due_styles)
        lines.append(
            f"{ball_cell} {cell(row.get('name'), name_w):<{name_w}} "
            f"{cell(row.get('org'), org_w):<{org_w}} {due_cell} "
            f"{age:<{age_w}} {cell(row.get('notes'), note_w)}"
        )
    return "\n".join(lines)


def _lead_age(created_at: Any, today: date) -> str:
    try:
        created = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return "?"
    # Compare local calendar days: `today` is the local date, so the created
    # timestamp converts to local too (matches the HTML board's view-time math).
    days = (today - created.astimezone().date()).days
    return f"{days}d"


def _print_result(result: Any, *, json_output: bool) -> None:
    if json_output or not isinstance(result, list):
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return
    if not result:
        print("No open loops.")
        return
    if all(isinstance(row, dict) and row.get("entity") == "lead" for row in result):
        for row in result:
            due = f" due {row['due']}" if row.get("due") else ""
            org = f" | {row['org']}" if row.get("org") else ""
            print(f"{row['line_id']} [{row['ball']}] {row['name']}{org}{due}")
            if row.get("notes"):
                print(f"  {row['notes']}")
        return
    for row in result:
        marker = f"[{row.get('domain', '?')}/{row.get('channel', '?')}]"
        print(f"{row['priority']} {marker} {row['line_id']} [{row['state']}] {row['title']}")
        print(f"  counterpart: {row['counterpart'] or 'unknown'}")
        print(f"  evidence: {row['evidence']}")


if __name__ == "__main__":
    raise SystemExit(main())
