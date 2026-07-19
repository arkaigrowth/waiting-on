from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .paths import DEFAULT_DOMAIN, WaitingOnPaths, default_paths


DEFAULT_GMAIL_MCP_COMMAND = [
    "node",
    "/path/to/gmail-mcp-server/dist/index.js",
]


@dataclass(frozen=True)
class DomainConfig:
    """One tenant domain: which accounts and agent-session roots belong to it.

    Each domain maps to its own SQLite database, gated by an application-enforced
    profile allow-list."""

    name: str
    accounts: tuple[str, ...] = ()      # email accounts/aliases routed to this domain
    agent_roots: tuple[str, ...] = ()   # roots for the agent-threads adapter
    repos: tuple[str, ...] = ()         # repo paths that classify to this domain
    voice_queue: str = ""               # path to a voice queue events.jsonl (voice channel)

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "DomainConfig":
        return cls(
            name=str(payload.get("name") or payload.get("domain") or "").strip(),
            accounts=_string_tuple(payload.get("accounts")),
            agent_roots=_string_tuple(payload.get("agent_roots")),
            repos=_string_tuple(payload.get("repos")),
            voice_queue=str(payload.get("voice_queue") or "").strip(),
        )


@dataclass(frozen=True)
class AccountConfig:
    account: str
    identity_emails: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "AccountConfig":
        account = str(payload.get("account") or payload.get("email") or "").strip()
        identities = _string_tuple(payload.get("identity_emails"))
        aliases = _string_tuple(payload.get("aliases"))
        return cls(account=account, identity_emails=identities, aliases=aliases)

    def identities_for(self, account: str) -> set[str]:
        values = {item.lower() for item in self.identity_emails if "@" in item}
        if "@" in self.account:
            values.add(self.account.lower())
        if account == self.account and "@" in account:
            values.add(account.lower())
        return values


@dataclass(frozen=True)
class WaitingOnConfig:
    paths: WaitingOnPaths
    gmail_mcp_command: tuple[str, ...] = field(default_factory=lambda: tuple(DEFAULT_GMAIL_MCP_COMMAND))
    accounts: tuple[AccountConfig, ...] = ()
    domains: tuple[DomainConfig, ...] = ()
    profiles: dict[str, tuple[str, ...]] = field(default_factory=dict)
    default_profile: str | None = None
    default_days: int = 30
    default_max_results: int = 100
    store_body_snippets: bool = True

    @classmethod
    def load(cls, paths: WaitingOnPaths | None = None) -> "WaitingOnConfig":
        resolved_paths = paths or default_paths()
        payload: dict[str, Any] = {}
        if resolved_paths.config_path.exists():
            with resolved_paths.config_path.open("rb") as handle:
                loaded = tomllib.load(handle)
            if isinstance(loaded, dict):
                payload = loaded

        command = payload.get("gmail_mcp_command")
        if isinstance(command, str):
            gmail_mcp_command = tuple(command.split())
        elif isinstance(command, list):
            gmail_mcp_command = tuple(str(item) for item in command if str(item))
        else:
            env_command = os.environ.get("WAITING_ON_GMAIL_MCP_COMMAND")
            gmail_mcp_command = tuple(env_command.split()) if env_command else tuple(DEFAULT_GMAIL_MCP_COMMAND)

        accounts = tuple(
            AccountConfig.from_payload(item)
            for item in payload.get("accounts", [])
            if isinstance(item, dict)
        )

        domains = tuple(
            DomainConfig.from_payload(item)
            for item in payload.get("domains", [])
            if isinstance(item, dict) and (item.get("name") or item.get("domain"))
        )

        profiles: dict[str, tuple[str, ...]] = {}
        raw_profiles = payload.get("profiles")
        if isinstance(raw_profiles, dict):
            for name, spec in raw_profiles.items():
                if isinstance(spec, dict):
                    profiles[str(name)] = _string_tuple(spec.get("domains"))
                elif isinstance(spec, list):
                    profiles[str(name)] = _string_tuple(spec)

        return cls(
            paths=resolved_paths,
            gmail_mcp_command=gmail_mcp_command,
            accounts=accounts,
            domains=domains,
            profiles=profiles,
            default_profile=(str(payload["default_profile"]) if payload.get("default_profile") else None),
            default_days=_int(payload.get("default_days"), 30),
            default_max_results=_int(payload.get("default_max_results"), 100),
            store_body_snippets=bool(payload.get("store_body_snippets", True)),
        )

    # ------------------------------------------------------------ domains
    def all_domains(self) -> tuple[str, ...]:
        if not self.domains:
            return (DEFAULT_DOMAIN,)
        return tuple(domain.name for domain in self.domains)

    def domain(self, name: str) -> DomainConfig | None:
        for domain in self.domains:
            if domain.name == name:
                return domain
        return None

    def domain_for_account(self, account: str) -> str:
        """Which domain an email account routes to. Unmapped -> default."""
        normalized = account.lower()
        for domain in self.domains:
            for candidate in domain.accounts:
                if candidate.lower() == normalized:
                    return domain.name
        return DEFAULT_DOMAIN

    def resolve_allowed_domains(self, profile: str | None) -> tuple[str, ...]:
        """Resolve the domains a session may open.

        Order: explicit ``profile`` arg -> ``WAITING_ON_PROFILE`` env ->
        ``default_profile`` config. A named-but-unknown profile is FAIL CLOSED
        (no domains). When no profiles are configured at all, all configured
        domains are allowed (single-user default)."""
        selected = profile or os.environ.get("WAITING_ON_PROFILE") or self.default_profile
        if not self.profiles:
            return self.all_domains()
        if not selected:
            # profiles exist but none selected: fail closed unless a "default" profile is defined
            selected = "default"
        allowed = self.profiles.get(selected)
        if allowed is None:
            return ()
        configured = set(self.all_domains())
        return tuple(name for name in allowed if name in configured)

    def identities_for(self, account: str) -> set[str]:
        normalized = account.lower()
        identities: set[str] = set()
        for configured in self.accounts:
            configured_names = {configured.account.lower(), *[alias.lower() for alias in configured.aliases]}
            configured_identities = {item.lower() for item in configured.identity_emails if "@" in item}
            if normalized in configured_names or normalized in configured_identities:
                identities.update(configured.identities_for(configured.account))
        if "@" in normalized:
            identities.add(normalized)
        return identities


def _string_tuple(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(item).strip() for item in value if str(item).strip())


def _int(value: Any, fallback: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return fallback
    return parsed if parsed > 0 else fallback
