from __future__ import annotations

import json
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .config import WaitingOnConfig
from .models import Message


class GmailMcpError(RuntimeError):
    pass


class GmailMcpClient:
    """Tiny JSON-line MCP client for the local Gmail_multi server."""

    def __init__(self, command: Iterable[str]):
        self.command = [str(item) for item in command]
        self._next_id = 1
        self._proc: subprocess.Popen[str] | None = None

    def __enter__(self) -> "GmailMcpClient":
        if not self.command:
            raise GmailMcpError("gmail_mcp_command is empty")
        self._proc = subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._proc.kill()

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        response = self.request(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
        )
        if "error" in response:
            raise GmailMcpError(json.dumps(response["error"], ensure_ascii=False))
        return _decode_tool_result(response.get("result"))

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise GmailMcpError("MCP client is not running")
        request_id = self._next_id
        self._next_id += 1
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        self._proc.stdin.write(json.dumps(payload) + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            stderr = self._proc.stderr.read() if self._proc.stderr else ""
            raise GmailMcpError(f"Gmail MCP server exited without a response: {stderr.strip()}")
        response = json.loads(line)
        if response.get("id") != request_id:
            raise GmailMcpError(f"Unexpected MCP response id: {response}")
        return response


def refresh_from_gmail_mcp(
    config: WaitingOnConfig,
    *,
    account: str,
    days: int,
    max_results: int,
    query: str | None = None,
) -> list[Message]:
    with GmailMcpClient(config.gmail_mcp_command) as client:
        account_keys = _accounts_for_refresh(client, account)
        all_messages: list[Message] = []
        search_query = query or f"newer_than:{days}d -category:promotions -category:social"
        for account_key in account_keys:
            search_results = client.call_tool(
                "gmail_search_messages",
                {
                    "account": account_key,
                    "query": search_query,
                    "max_results": max_results,
                },
            )
            thread_ids = sorted(
                {
                    str(item.get("threadId") or item.get("thread_id") or "")
                    for item in _list_payload(search_results)
                    if str(item.get("threadId") or item.get("thread_id") or "")
                }
            )
            stable_account = _profile_email(client, account_key) or account_key
            for thread_id in thread_ids:
                thread_payload = client.call_tool(
                    "gmail_read_thread",
                    {"account": account_key, "thread_id": thread_id},
                )
                for raw_message in thread_payload.get("messages", []):
                    if isinstance(raw_message, dict):
                        all_messages.append(
                            Message.from_gmail_payload(
                                stable_account,
                                raw_message,
                                store_body_snippet=config.store_body_snippets,
                            )
                        )
        return all_messages


def create_gmail_draft(
    config: WaitingOnConfig,
    *,
    account: str,
    to: str,
    subject: str,
    body: str,
    thread_id: str,
) -> dict[str, Any]:
    with GmailMcpClient(config.gmail_mcp_command) as client:
        result = client.call_tool(
            "gmail_create_draft",
            {
                "account": account,
                "to": to,
                "subject": subject,
                "body": body,
                "thread_id": thread_id,
            },
        )
    if not isinstance(result, dict):
        raise GmailMcpError(f"Unexpected gmail_create_draft result: {result!r}")
    return result


def load_fixture(path: Path, *, store_body_snippet: bool = True) -> list[Message]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    messages: list[Message] = []
    if isinstance(payload, dict) and isinstance(payload.get("threads"), list):
        for thread in payload["threads"]:
            if not isinstance(thread, dict):
                continue
            account = str(thread.get("account") or payload.get("account") or "").strip()
            thread_id = str(thread.get("threadId") or thread.get("thread_id") or "").strip()
            for raw in thread.get("messages", []):
                if not isinstance(raw, dict):
                    continue
                enriched = dict(raw)
                if thread_id and not (enriched.get("threadId") or enriched.get("thread_id")):
                    enriched["threadId"] = thread_id
                messages.append(
                    Message.from_gmail_payload(
                        account,
                        enriched,
                        store_body_snippet=store_body_snippet,
                    )
                )
    elif isinstance(payload, list):
        for raw in payload:
            if isinstance(raw, dict):
                account = str(raw.get("account") or "").strip()
                messages.append(
                    Message.from_gmail_payload(
                        account,
                        raw,
                        store_body_snippet=store_body_snippet,
                    )
                )
    else:
        raise ValueError(f"Unsupported fixture shape: {path}")
    return messages


def _decode_tool_result(result: Any) -> Any:
    if isinstance(result, dict) and result.get("isError"):
        raise GmailMcpError(str(result))
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        for item in result["content"]:
            if isinstance(item, dict) and item.get("type") == "text":
                text = str(item.get("text") or "")
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return text
    return result


def _accounts_for_refresh(client: GmailMcpClient, account: str) -> list[str]:
    if account != "all":
        return [account]
    payload = client.call_tool("gmail_list_accounts", {})
    accounts = payload.get("accounts", []) if isinstance(payload, dict) else []
    values: list[str] = []
    for item in accounts:
        if not isinstance(item, dict):
            continue
        value = item.get("email") or item.get("alias")
        if value:
            values.append(str(value))
    if not values:
        raise GmailMcpError("No Gmail accounts are configured in Gmail_multi")
    return values


def _profile_email(client: GmailMcpClient, account: str) -> str | None:
    try:
        profile = client.call_tool("gmail_get_profile", {"account": account})
    except GmailMcpError:
        return None
    if isinstance(profile, dict):
        email = profile.get("emailAddress")
        return str(email) if email else None
    return None


def _list_payload(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict) and isinstance(payload.get("messages"), list):
        return [item for item in payload["messages"] if isinstance(item, dict)]
    return []
