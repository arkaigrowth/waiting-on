"""View-time filter rules for the open-loops ledger.

Spine-aligned: rules live in an append-only JSONL event log
(``~/.config/waiting-on/rules.jsonl``), one JSON object per line, last write
wins per rule id, ``disabled`` is sticky-but-reversible (append a disabled
copy rather than deleting). Rules are applied when you look, after view-time
reclassification - they change what the view SHOWS, never the state of a loop,
and they can never act.

Schema is the ``waiting_on_filter_rule`` branch of
``contracts/voice_hint_grammar.schema.json`` (the shared grammar co-designed
with the voice spine): ``{id, action: hide|show|pin, match: {...}, note,
source_utterance, disabled}``. The raw NL utterance that produced a rule is
persisted verbatim so a future parser improvement can recompute the parse
without losing the fact.

Precedence: ``show`` beats ``hide`` (an explicit keep always wins); ``pin``
floats matching rows to the top of the view.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import parse_date

ACTIONS = ("hide", "show", "pin")

_MATCH_KEYS = (
    "domain",
    "channel",
    "sender_regex",
    "title_regex",
    "older_than_days",
    "state",
    "ball",
)


@dataclass(frozen=True)
class Rule:
    id: str
    action: str                              # one of ACTIONS
    match: dict[str, Any] = field(default_factory=dict)
    note: str = ""
    source_utterance: str = ""
    disabled: bool = False

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "Rule | None":
        rule_id = str(payload.get("id") or "").strip()
        action = str(payload.get("action") or "").strip()
        if not rule_id or action not in ACTIONS:
            return None
        raw_match = payload.get("match")
        match: dict[str, Any] = {}
        if isinstance(raw_match, dict):
            for key in _MATCH_KEYS:
                if key in raw_match and raw_match[key] is not None:
                    match[key] = raw_match[key]
        return cls(
            id=rule_id,
            action=action,
            match=match,
            note=str(payload.get("note") or ""),
            source_utterance=str(payload.get("source_utterance") or ""),
            disabled=bool(payload.get("disabled", False)),
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "action": self.action,
            "match": self.match,
            "note": self.note,
            "source_utterance": self.source_utterance,
            "disabled": self.disabled,
        }

    def matches(self, row: dict[str, Any], *, now: datetime) -> bool:
        """All present match keys must hold (AND). Empty match never fires -
        a rule that would affect every line must say so via explicit keys."""
        if not self.match:
            return False
        m = self.match
        if "domain" in m and row.get("domain") != m["domain"]:
            return False
        if "channel" in m and row.get("channel") != m["channel"]:
            return False
        if "state" in m and row.get("state") != m["state"]:
            return False
        if "ball" in m and row.get("ball") != m["ball"]:
            return False
        if "sender_regex" in m:
            counterpart = str(row.get("counterpart") or "")
            if not _safe_search(str(m["sender_regex"]), counterpart):
                return False
        if "title_regex" in m:
            title = str(row.get("title") or "")
            if not _safe_search(str(m["title_regex"]), title):
                return False
        if "older_than_days" in m:
            last = parse_date(row.get("last_event_at"))
            if last is None:
                return False
            try:
                threshold = float(m["older_than_days"])
            except (TypeError, ValueError):
                return False
            age_days = (now - last).total_seconds() / 86400.0
            if age_days <= threshold:
                return False
        return True


class RuleSet:
    """The active rules, reconstructed from the append-only log."""

    def __init__(self, rules: list[Rule]):
        self.rules = rules

    @classmethod
    def load(cls, path: Path | None = None) -> "RuleSet":
        resolved = path or default_rules_path()
        latest: dict[str, Rule] = {}
        if resolved.exists():
            try:
                raw = resolved.read_text(encoding="utf-8")
            except OSError:
                raw = ""
            for line in raw.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except (ValueError, TypeError):
                    continue  # one bad line never kills the rules
                if not isinstance(payload, dict):
                    continue
                rule = Rule.from_payload(payload)
                if rule is not None:
                    latest[rule.id] = rule  # last write wins
        active = [rule for rule in latest.values() if not rule.disabled]
        return cls(active)

    def apply(self, rows: list[dict[str, Any]], *, now: datetime | None = None) -> list[dict[str, Any]]:
        """Filter + order rows. show > hide; pin floats to the top (stable)."""
        if not self.rules:
            return rows
        now = now or datetime.now(timezone.utc)
        shows = [r for r in self.rules if r.action == "show"]
        hides = [r for r in self.rules if r.action == "hide"]
        pins = [r for r in self.rules if r.action == "pin"]

        kept: list[dict[str, Any]] = []
        for row in rows:
            if any(rule.matches(row, now=now) for rule in shows):
                kept.append(row)
                continue
            if any(rule.matches(row, now=now) for rule in hides):
                continue
            kept.append(row)

        if pins:
            pinned = [row for row in kept if any(rule.matches(row, now=now) for rule in pins)]
            rest = [row for row in kept if row not in pinned]
            for row in pinned:
                row["pinned"] = True
            kept = pinned + rest
        return kept


def append_rule(rule: Rule, path: Path | None = None) -> Path:
    resolved = path or default_rules_path()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    with resolved.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(rule.to_payload(), ensure_ascii=False) + "\n")
    try:
        resolved.chmod(0o600)
    except PermissionError:
        pass
    return resolved


def default_rules_path() -> Path:
    override = os.environ.get("WAITING_ON_RULES")
    if override:
        return Path(override).expanduser()
    config = os.environ.get("WAITING_ON_CONFIG")
    if config:
        return Path(config).expanduser().parent / "rules.jsonl"
    return Path("~/.config/waiting-on/rules.jsonl").expanduser()


def _safe_search(pattern: str, text: str) -> bool:
    try:
        return re.search(pattern, text, re.IGNORECASE) is not None
    except re.error:
        return False
