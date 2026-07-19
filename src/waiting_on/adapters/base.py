"""Frozen adapter contract for the open-loops ledger.

This module is the stable seam between source adapters and the ledger core.
Keep it small and channel-agnostic. Anything channel-specific belongs in
``adapter_meta`` (persisted to ``lines.adapter_meta_json``), never in a new
core field.

Contract summary
----------------
- An adapter yields ``LineObservation`` records from ``collect()``.
- Each observation carries the normalized state of one *line* (a thread, an
  agent session, a chat) plus the new *events* observed on it.
- The adapter OWNS judgment for its channel: it fills ``state``/``ball``/
  ``priority``/``evidence``/``reason_codes``/``confidence`` using whatever
  channel-appropriate logic it wants (email reuses ``rules.judge_thread``;
  agent threads use a deterministic tail heuristic). The ledger core does not
  re-judge; it only persists.
- Adapters must be deterministic in the refresh hot path (zero-LLM). Optional
  LLM enrichment is a separate, explicitly-invoked batch pass.
- Adapters never open the database. They read their source via existing token
  surfaces and return plain data.
- Adapters degrade to empty results when their source is absent: the
  deterministic file-based collectors (agent-threads, voice, manual leads) yield
  nothing rather than raising. A collector MAY still raise (for example the email
  path, which shells out to an external Gmail MCP subprocess); that exception
  propagates to the caller rather than being converted into a per-adapter soft
  failure by the ledger.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

# Canonical vocabularies (kept here so every adapter agrees on the strings).
STATES = ("waiting_on_me", "waiting_on_them", "resolved", "ignored", "no_action")
BALLS = ("me", "them", "none")
DIRECTIONS = ("inbound", "outbound", "internal")


@dataclass(frozen=True)
class LineEventObs:
    """One observed event on a line (a message, an agent turn, a chat post).

    ``ref`` is a stable pointer using the ledger convention, e.g.
    ``msg:gmail:<id>``, ``msg:imessage:th_.../m_...``, ``turn:codex:<session>/<n>``.
    ``event_id`` must be stable and unique within the line so re-collection is
    idempotent.
    """

    event_id: str
    ts: datetime | None
    direction: str = "internal"          # one of DIRECTIONS
    actor: str = ""                       # normalized identity or agent/tool name
    ref: str = ""                         # stable pointer (see above)
    summary: str = ""                     # short, human-readable, already cleaned
    raw_meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LineObservation:
    """The normalized, already-judged state of one line plus its new events.

    Identity/classification (required):
      line_id  -- stable, namespaced. Email keeps ``<account>:<thread_id>`` for
                  continuity; other channels prefix, e.g. ``agent:codex:<id>``.
      domain   -- e.g. personal|work|clients (which per-domain DB it lands in).
      channel  -- email|agent|imessage|gchat|...
      source   -- finer origin, e.g. ``gmail:work@…``, ``codex``, ``claude-<profile>``.

    Judgment (filled by the adapter; the ledger persists verbatim):
      state, ball, priority, evidence, reason_codes, confidence, next_action.

    Extensibility:
      adapter_meta -- channel-specific extras; persisted to adapter_meta_json.
                      Add here instead of growing the core schema.
    """

    line_id: str
    domain: str
    channel: str
    source: str
    title: str
    state: str                            # one of STATES
    ball: str                             # one of BALLS
    priority: str = "P3"
    account: str = ""                     # identity/routing (email mailbox, tool account); may be empty
    events: tuple[LineEventObs, ...] = ()
    participants: tuple[str, ...] = ()
    topic_tags: tuple[str, ...] = ()
    repo: str | None = None
    counterpart: str = ""
    last_event_at: datetime | None = None
    last_event_ref: str = ""
    last_event_direction: str = ""
    next_action: str | None = None
    evidence: str = ""
    reason_codes: tuple[str, ...] = ()
    confidence: float = 0.0
    adapter_meta: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class Adapter(Protocol):
    """A source adapter. Stateless w.r.t. the DB; deterministic in ``collect``."""

    name: str          # short id, e.g. "email", "agent-threads"
    channel: str       # e.g. "email", "agent"

    def collect(self, *, domain: str, since: datetime | None, config: Any) -> "Iterable[LineObservation]":
        """Yield observations for ``domain``. Reads the channel's own source.

        Must not open the ledger DB. Prefer yielding nothing when the source is
        simply absent. A raise propagates to the caller; the ledger does not
        currently swallow it into a per-adapter soft failure.
        """
        ...


# Imported lazily in the type hint above; kept out of runtime import cycle.
from collections.abc import Iterable  # noqa: E402  (placed last to avoid cycles)
