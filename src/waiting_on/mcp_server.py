from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .cli import (
    cmd_draft,
    cmd_export,
    cmd_health,
    cmd_lead_add,
    cmd_lead_bump,
    cmd_lead_done,
    cmd_lead_edit,
    cmd_lead_list,
    cmd_loops,
    cmd_refresh,
    cmd_refresh_agents,
    cmd_refresh_voice,
    cmd_show,
)
from .config import WaitingOnConfig
from .ledger import Ledger
from .storage import LeadWriteConflict


def main() -> int:
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError:
        return _fallback_stdio_server()
    return _fastmcp_server(FastMCP)


# --------------------------------------------------------------------- leads
# Lead tools are module-level so both the FastMCP registration and the stdio
# fallback share one implementation, and so they are unit-testable without
# FastMCP installed. Each routes through the same `_call` -> CLI-handler path as
# every other tool, so it inherits the identical profile/tenant walls and the
# Phase 1 transactional (compare-and-swap) write path.


def lead_list_tool(
    status: str = "open",
    ball: str | None = None,
    org: str | None = None,
    match: str | None = None,
    domain: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Read the lead queue. Returns the same row shape as `--json lead list`.

    An invalid filter value returns a structured error instead of a misleading
    empty list; a listing that skipped malformed rows returns a structured
    partial-listing marker (from the CLI handler) so a caller never mistakes a
    partial or corrupt queue for an empty one."""
    try:
        return _call(
            "lead-list", status=status, ball=ball, org=org, match=match, domain=domain, limit=limit
        )
    except ValueError as exc:
        return {"error": "invalid_filter", "message": str(exc)}


def lead_add_tool(
    name: str,
    channel: str,
    ball: str,
    org: str = "",
    contact: str = "",
    thread_ref: str = "",
    status: str | None = None,
    due: str = "",
    notes: str = "",
    domain: str | None = None,
) -> dict[str, Any]:
    """Add one lead through the CLI's validation path."""
    return _call(
        "lead-add",
        name=name,
        channel=channel,
        ball=ball,
        org=org,
        contact=contact,
        thread_ref=thread_ref,
        status=status,
        due=due,
        notes=notes,
        domain=domain,
    )


def lead_bump_tool(
    line_id: str, ball: str, note: str, domain: str | None = None
) -> dict[str, Any]:
    """Set who holds the ball and record a note (transactional)."""
    return _lead_write("lead-bump", line_id=line_id, ball=ball, note=note, domain=domain)


def lead_done_tool(
    line_id: str, note: str | None = None, domain: str | None = None
) -> dict[str, Any]:
    """Mark a lead done (transactional)."""
    return _lead_write("lead-done", line_id=line_id, note=note, domain=domain)


def lead_edit_tool(
    line_id: str,
    due: str | None = None,
    org: str | None = None,
    contact: str | None = None,
    notes: str | None = None,
    domain: str | None = None,
) -> dict[str, Any]:
    """Edit a lead's details in place, recording an event (transactional)."""
    return _lead_write(
        "lead-edit", line_id=line_id, due=due, org=org, contact=contact, notes=notes, domain=domain
    )


def _lead_write(command: str, **kwargs: Any) -> dict[str, Any]:
    """Run a transactional lead write, converting a lost CAS race into an
    explicit structured conflict result instead of raising.

    On conflict the agent is told to re-read the lead and re-apply its intent.
    There is deliberately NO auto-retry: a blind retry re-derives the same stale
    target and reintroduces exactly the clobber the compare-and-swap prevented."""
    try:
        return _call(command, **kwargs)
    except LeadWriteConflict as exc:
        return {
            "error": "conflict",
            "line_id": exc.line_id,
            "message": str(exc),
            "remedy": (
                "Another writer changed this lead between your read and your "
                "write. Re-read it (waiting_on_lead_list, filtering by this "
                "line_id), re-derive your intended change from the CURRENT "
                "state, then call this tool again. Do not blindly retry the "
                "same arguments: that re-applies your stale target and "
                "reintroduces the clobber."
            ),
        }


_LEAD_TOOLS = {
    "waiting_on_lead_list": lead_list_tool,
    "waiting_on_lead_add": lead_add_tool,
    "waiting_on_lead_bump": lead_bump_tool,
    "waiting_on_lead_done": lead_done_tool,
    "waiting_on_lead_edit": lead_edit_tool,
}


def _fastmcp_server(fastmcp_cls: Any) -> int:
    mcp = fastmcp_cls("waiting-on")

    @mcp.tool()
    def waiting_on_refresh(
        account: str = "all",
        days: int = 30,
        max_results: int = 100,
        query: str | None = None,
        fixture: str | None = None,
    ) -> dict[str, Any]:
        return _call(
            "refresh",
            account=account,
            days=days,
            max_results=max_results,
            query=query,
            fixture=fixture,
        )

    @mcp.tool()
    def waiting_on_refresh_agents(idle_hours: float = 2.0, max_age_days: float = 14.0) -> dict[str, Any]:
        return _call("refresh-agents", idle_hours=idle_hours, max_age_days=max_age_days)

    @mcp.tool()
    def waiting_on_refresh_voice() -> dict[str, Any]:
        return _call("refresh-voice")

    @mcp.tool()
    def waiting_on_loops(
        ball: str | None = None,
        state: str | None = None,
        channel: str | None = None,
        domain: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        return _call("loops", ball=ball, state=state, channel=channel, domain=domain, limit=limit)

    @mcp.tool()
    def waiting_on_list(ball: str | None = None, state: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return _call("loops", ball=ball, state=state, limit=limit)

    @mcp.tool()
    def waiting_on_show(thread_key: str) -> dict[str, Any]:
        return _call("show", thread_key=thread_key)

    @mcp.tool()
    def waiting_on_draft_reply(
        thread_key: str,
        tone: str = "concise",
        body: str | None = None,
        create_gmail_draft: bool = False,
    ) -> dict[str, Any]:
        return _call(
            "draft",
            thread_key=thread_key,
            tone=tone,
            body=body,
            create_gmail_draft=create_gmail_draft,
        )

    @mcp.tool()
    def waiting_on_health() -> dict[str, Any]:
        return _call("health")

    @mcp.tool()
    def waiting_on_export(format: str = "jsonl", output: str | None = None) -> dict[str, Any]:
        return _call("export", format=format, output=output)

    @mcp.tool()
    def waiting_on_lead_list(
        status: str = "open",
        ball: str | None = None,
        org: str | None = None,
        match: str | None = None,
        domain: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        return lead_list_tool(status=status, ball=ball, org=org, match=match, domain=domain, limit=limit)

    @mcp.tool()
    def waiting_on_lead_add(
        name: str,
        channel: str,
        ball: str,
        org: str = "",
        contact: str = "",
        thread_ref: str = "",
        status: str | None = None,
        due: str = "",
        notes: str = "",
        domain: str | None = None,
    ) -> dict[str, Any]:
        return lead_add_tool(
            name=name,
            channel=channel,
            ball=ball,
            org=org,
            contact=contact,
            thread_ref=thread_ref,
            status=status,
            due=due,
            notes=notes,
            domain=domain,
        )

    @mcp.tool()
    def waiting_on_lead_bump(line_id: str, ball: str, note: str, domain: str | None = None) -> dict[str, Any]:
        return lead_bump_tool(line_id=line_id, ball=ball, note=note, domain=domain)

    @mcp.tool()
    def waiting_on_lead_done(line_id: str, note: str | None = None, domain: str | None = None) -> dict[str, Any]:
        return lead_done_tool(line_id=line_id, note=note, domain=domain)

    @mcp.tool()
    def waiting_on_lead_edit(
        line_id: str,
        due: str | None = None,
        org: str | None = None,
        contact: str | None = None,
        notes: str | None = None,
        domain: str | None = None,
    ) -> dict[str, Any]:
        return lead_edit_tool(line_id=line_id, due=due, org=org, contact=contact, notes=notes, domain=domain)

    mcp.run()
    return 0


def _fallback_stdio_server() -> int:
    tools = [
        {
            "name": "waiting_on_refresh",
            "description": "Refresh waiting-on from Gmail_multi or a fixture.",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "waiting_on_refresh_agents",
            "description": "Refresh agent-thread open loops (Claude Code + Codex sessions).",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "waiting_on_refresh_voice",
            "description": "Refresh voice-queue open loops (JSONL event log; observe-only).",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "waiting_on_loops",
            "description": "Open loops across all allowed domains and channels.",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "waiting_on_list",
            "description": "List tracked threads by ball or state (alias of loops).",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "waiting_on_show",
            "description": "Show one thread with evidence snippets.",
            "inputSchema": {"type": "object", "properties": {"thread_key": {"type": "string"}}},
        },
        {
            "name": "waiting_on_draft_reply",
            "description": "Preview or create a Gmail draft. Never sends.",
            "inputSchema": {"type": "object", "properties": {"thread_key": {"type": "string"}}},
        },
        {
            "name": "waiting_on_health",
            "description": "Show waiting-on health.",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "waiting_on_export",
            "description": "Export waiting-on data.",
            "inputSchema": {"type": "object", "properties": {"format": {"type": "string"}}},
        },
        {
            "name": "waiting_on_lead_list",
            "description": "List manual leads (our ball first). Filters: status/ball/org/match/domain.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": ["open", "waiting", "done", "all"]},
                    "ball": {"type": "string", "enum": ["us", "them"]},
                    "org": {"type": "string"},
                    "match": {"type": "string"},
                    "domain": {"type": "string"},
                    "limit": {"type": "integer"},
                },
            },
        },
        {
            "name": "waiting_on_lead_add",
            "description": "Add one manual lead. Requires name, channel, and ball.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "channel": {"type": "string"},
                    "ball": {"type": "string"},
                    "org": {"type": "string"},
                    "contact": {"type": "string"},
                    "thread_ref": {"type": "string"},
                    "status": {"type": "string"},
                    "due": {"type": "string"},
                    "notes": {"type": "string"},
                    "domain": {"type": "string"},
                },
                "required": ["name", "channel", "ball"],
            },
        },
        {
            "name": "waiting_on_lead_bump",
            "description": "Set who has the ball and record a note. Transactional; returns a structured conflict on a lost race.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "line_id": {"type": "string"},
                    "ball": {"type": "string"},
                    "note": {"type": "string"},
                    "domain": {"type": "string"},
                },
                "required": ["line_id", "ball", "note"],
            },
        },
        {
            "name": "waiting_on_lead_done",
            "description": "Mark a lead done. Transactional; returns a structured conflict on a lost race.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "line_id": {"type": "string"},
                    "note": {"type": "string"},
                    "domain": {"type": "string"},
                },
                "required": ["line_id"],
            },
        },
        {
            "name": "waiting_on_lead_edit",
            "description": "Edit a lead's due/org/contact/notes in place. Transactional; returns a structured conflict on a lost race.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "line_id": {"type": "string"},
                    "due": {"type": "string"},
                    "org": {"type": "string"},
                    "contact": {"type": "string"},
                    "notes": {"type": "string"},
                    "domain": {"type": "string"},
                },
                "required": ["line_id"],
            },
        },
    ]
    for line in sys.stdin:
        if not line.strip():
            continue
        request = json.loads(line)
        request_id = request.get("id")
        method = request.get("method")
        if method == "initialize":
            _write_response(request_id, {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "waiting-on", "version": "0.1.0"}})
        elif method == "tools/list":
            _write_response(request_id, {"tools": tools})
        elif method == "tools/call":
            params = request.get("params") or {}
            name = params.get("name")
            arguments = params.get("arguments") or {}
            try:
                if name in _LEAD_TOOLS:
                    result = _LEAD_TOOLS[name](**arguments)
                else:
                    result = _call(_tool_to_command(name), **arguments)
            except Exception as exc:
                _write_response(request_id, {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True})
            else:
                _write_response(request_id, {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]})
        elif method and method.startswith("notifications/"):
            continue
        else:
            _write_error(request_id, -32601, f"Unknown method: {method}")
    return 0


def _call(command: str, **kwargs: Any) -> Any:
    config = WaitingOnConfig.load()
    ledger = Ledger(config, profile=kwargs.get("profile"))

    class Args:
        pass

    args = Args()
    for key, value in kwargs.items():
        setattr(args, key, value)

    if command == "refresh":
        args.account = getattr(args, "account", "all")
        args.days = getattr(args, "days", config.default_days)
        args.max_results = getattr(args, "max_results", config.default_max_results)
        args.query = getattr(args, "query", None)
        fixture = getattr(args, "fixture", None)
        args.fixture = Path(fixture) if fixture else None
        return cmd_refresh(args, config, ledger)
    if command == "refresh-agents":
        args.idle_hours = float(getattr(args, "idle_hours", 2.0))
        args.max_age_days = float(getattr(args, "max_age_days", 14.0))
        return cmd_refresh_agents(args, config, ledger)
    if command == "refresh-voice":
        return cmd_refresh_voice(args, config, ledger)
    if command == "loops":
        args.ball = getattr(args, "ball", None)
        args.state = getattr(args, "state", None)
        args.channel = getattr(args, "channel", None)
        args.domain = getattr(args, "domain", None)
        args.limit = getattr(args, "limit", 200)
        return cmd_loops(args, config, ledger)
    if command == "show":
        args.domain = getattr(args, "domain", None)
        return cmd_show(args, config, ledger)
    if command == "draft":
        args.domain = getattr(args, "domain", None)
        args.tone = getattr(args, "tone", "concise")
        args.body = getattr(args, "body", None)
        args.create_gmail_draft = bool(getattr(args, "create_gmail_draft", False))
        return cmd_draft(args, config, ledger)
    if command == "health":
        return cmd_health(args, config, ledger)
    if command == "lead-list":
        args.status = getattr(args, "status", None) or "open"
        args.domain = getattr(args, "domain", None)
        # Default only when None: an explicit limit of 0 must stay 0, not become
        # 200 via a truthiness fallback.
        limit = getattr(args, "limit", None)
        args.limit = 200 if limit is None else limit
        args.ball = getattr(args, "ball", None)
        args.org = getattr(args, "org", None)
        args.match = getattr(args, "match", None)
        # Force the JSON row shape (never the human --table view) so the tool
        # returns the same projection as the frozen `--json lead list` contract.
        args.table = False
        args.json = True
        # Mark this as a machine (MCP) caller so a partial listing comes back as
        # a structured marker rather than an exit code the tool cannot observe.
        args._mcp = True
        return cmd_lead_list(args, config, ledger)
    if command == "lead-add":
        args.name = getattr(args, "name", None)
        args.org = getattr(args, "org", None) or ""
        args.channel = getattr(args, "channel", None)
        args.contact = getattr(args, "contact", None) or ""
        args.thread_ref = getattr(args, "thread_ref", None) or ""
        args.status = getattr(args, "status", None)
        args.ball = getattr(args, "ball", None)
        args.due = getattr(args, "due", None) or ""
        args.notes = getattr(args, "notes", None) or ""
        args.domain = getattr(args, "domain", None)
        return cmd_lead_add(args, config, ledger)
    if command == "lead-bump":
        args.domain = getattr(args, "domain", None)
        return cmd_lead_bump(args, config, ledger)
    if command == "lead-done":
        args.domain = getattr(args, "domain", None)
        args.note = getattr(args, "note", None)
        return cmd_lead_done(args, config, ledger)
    if command == "lead-edit":
        args.domain = getattr(args, "domain", None)
        args.due = getattr(args, "due", None)
        args.org = getattr(args, "org", None)
        args.contact = getattr(args, "contact", None)
        args.notes = getattr(args, "notes", None)
        return cmd_lead_edit(args, config, ledger)
    if command == "export":
        args.format = getattr(args, "format", "jsonl")
        args.domain = getattr(args, "domain", None)
        output = getattr(args, "output", None)
        args.output = Path(output) if output else None
        return cmd_export(args, config, ledger)
    raise ValueError(f"Unknown command: {command}")


def _tool_to_command(name: str) -> str:
    mapping = {
        "waiting_on_refresh": "refresh",
        "waiting_on_refresh_agents": "refresh-agents",
        "waiting_on_refresh_voice": "refresh-voice",
        "waiting_on_loops": "loops",
        "waiting_on_list": "loops",
        "waiting_on_show": "show",
        "waiting_on_draft_reply": "draft",
        "waiting_on_health": "health",
        "waiting_on_export": "export",
    }
    if name not in mapping:
        raise ValueError(f"Unknown tool: {name}")
    return mapping[name]


def _write_response(request_id: Any, result: Any) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}) + "\n")
    sys.stdout.flush()


def _write_error(request_id: Any, code: int, message: str) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    raise SystemExit(main())
