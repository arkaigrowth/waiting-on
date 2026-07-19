"""Voice queue (JSONL event log) adapter for the open-loops ledger.

Deterministic, zero-LLM, zero-network collector over a local voice queue event
log (an append-only ``voice_queue.jsonl``). It is the third adapter class after
email and agent-threads, and the mapping onto the ``lines`` schema is almost
mechanical: each queue item is an open loop whose state is derived by a
last-event-wins replay of its append-only event stream.

Design constraints:

- **Observe-only.** This adapter *reads* the queue log. It never shells, wraps,
  or suggests the queue's own ``approve|skip|retry`` verbs -- those are
  human-only and TTY-guarded in the source tool by construction. waiting-on
  surfaces the loop; the human resolves it.
- **Backlog is a burn-down, not N live loops.** The ``awaiting_approval`` items
  (which can number in the hundreds) collapse into ONE aggregate line, never one
  line each, so voice cannot drown the email/agent signal in the pane. Individual
  ``waiting_on_me`` lines are reserved for quarantined failures and (when
  detectable) needs-human reviews.
- **Privacy.** ``private: true`` items carry only their ``item_id`` and state
  into the ledger -- never the ``file_name``, error text, duration, or source.
- **Fail soft.** A missing queue file (no voice source configured) yields
  nothing, not an error. One malformed line never kills the parse.
- The clock is injected (``now``) so any date math is deterministic under test;
  this module never calls ``datetime.now()``.

Depends only on ``adapters/base.py`` and the standard library.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .base import LineEventObs, LineObservation

# Queue event_type -> derived item state. Any event_type not in this map is
# tolerated (forward-compat): it advances ``last_event_at`` but never changes the
# derived state, so an unknown future event cannot corrupt the replay or crash.
_STATE_EVENTS: dict[str, str] = {
    "enqueued": "awaiting_approval",
    "reset_for_retry": "awaiting_approval",
    "approved": "processing",
    "processing_started": "processing",
    "completed": "done",
    "failed": "failed",
    "skipped": "skipped",
}

# Derived item state -> (line state, ball). The single source of truth for the
# item-state -> ledger-state mapping.
_LINE_STATE: dict[str, tuple[str, str]] = {
    "awaiting_approval": ("waiting_on_me", "me"),
    "processing": ("waiting_on_them", "them"),
    "failed": ("waiting_on_me", "me"),
    "done": ("resolved", "none"),
    "skipped": ("resolved", "none"),
}

_AWAITING_BACKLOG_ID = "voice:awaiting-backlog"

# How many sample item ids to stash on the aggregate line for spot-checking.
_SAMPLE_LIMIT = 5


def _parse_ts(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp; tz-naive is treated as UTC. None on junk."""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass
class _Item:
    """A queue item reconstructed by last-event-wins replay of its events."""

    item_id: str
    state: str = ""                       # derived queue-item state (values of _STATE_EVENTS)
    last_event_type: str = ""             # latest event seen (may be unknown/forward-compat)
    last_event_at: datetime | None = None
    # Metadata captured from the enqueued event's ``data`` block.
    file_name: str = ""
    duration_seconds: float | None = None
    source: str = ""
    private: bool = False
    error: str = ""                       # from a failed event's data.error
    needs_human: bool = False             # forward-compat hook (see _apply)

    @property
    def short_id(self) -> str:
        return self.item_id[:8]


class VoiceAdapter:
    """Collect open loops from a voice queue event log.

    ``queue_path`` points at a ``voice_queue.jsonl``. The adapter reads only this
    file -- no network, no other state, no transcript text.
    """

    name = "voice"
    channel = "voice"
    source = "voice-queue"

    def __init__(self, queue_path: Path, *, now: datetime) -> None:
        self.queue_path = Path(queue_path)
        self.now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)

    # -- public contract ---------------------------------------------------

    def collect(
        self,
        *,
        domain: str,
        since: datetime | None = None,
        config: Any = None,
    ) -> Iterable[LineObservation]:
        since = self._as_aware(since)
        items = self._replay()
        if not items:
            return

        awaiting: list[_Item] = []
        for item in items.values():
            if not item.state:
                continue  # only ever saw unknown event types -> not classifiable
            if item.state == "awaiting_approval":
                awaiting.append(item)
                continue
            obs = self._individual(item, domain=domain, since=since)
            if obs is not None:
                yield obs

        # The whole awaiting backlog is a single burn-down line, never N lines.
        if awaiting:
            yield self._aggregate(awaiting, domain=domain)

    # -- replay ------------------------------------------------------------

    def _replay(self) -> dict[str, _Item]:
        """Reconstruct per-item state from the append-only log (last event wins).

        Fail soft: a missing/unreadable file yields ``{}``; a single malformed
        line is skipped without aborting the parse.
        """
        try:
            raw = self.queue_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return {}  # file missing / work not installed -> zero lines, no error

        items: dict[str, _Item] = {}
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except (ValueError, TypeError):
                continue  # one bad line never kills the replay
            if not isinstance(event, dict):
                continue
            item_id = event.get("item_id")
            if not isinstance(item_id, str) or not item_id:
                continue
            item = items.get(item_id)
            if item is None:
                item = _Item(item_id=item_id)
                items[item_id] = item
            self._apply(item, event)
        return items

    @staticmethod
    def _apply(item: _Item, event: dict[str, Any]) -> None:
        """Fold one event into the item's running state."""
        event_type = event.get("event_type")
        ts = _parse_ts(event.get("timestamp"))
        # last_event_at advances on ANY event (even unknown), so the item's
        # newest activity is always tracked for forward-compat event types.
        if ts is not None and (item.last_event_at is None or ts > item.last_event_at):
            item.last_event_at = ts
        if isinstance(event_type, str) and event_type:
            item.last_event_type = event_type

        data = event.get("data")
        if not isinstance(data, dict):
            data = {}

        if event_type == "enqueued":
            # The enqueued event is the only carrier of item metadata.
            item.private = bool(data.get("private", False))
            item.file_name = str(data.get("file_name") or "")
            dur = data.get("duration_seconds")
            item.duration_seconds = float(dur) if isinstance(dur, (int, float)) else None
            item.source = str(data.get("source") or "")
        elif event_type == "reset_for_retry":
            # Back into the approval queue; clear the prior failure signal.
            item.error = ""
            item.needs_human = False
        elif event_type == "failed":
            item.error = str(data.get("error") or "")
        elif event_type == "completed":
            # Forward-compat: the queue does not carry needs-human today (it lives
            # in an external system, out of scope for this observe-only adapter),
            # but honor the flag if a future event ever sets it.
            item.needs_human = bool(data.get("needs_human", False))

        # Only known state-affecting events move the derived state; unknown event
        # types are ignored here so they cannot corrupt the replay.
        mapped = _STATE_EVENTS.get(event_type) if isinstance(event_type, str) else None
        if mapped is not None:
            item.state = mapped

    # -- line construction -------------------------------------------------

    def _title(self, item: _Item) -> str:
        if item.private:
            # Privacy: never the file_name for a private recording.
            return f"private recording {item.short_id}"
        if item.file_name:
            return item.file_name
        return f"recording {item.short_id}"

    def _base_meta(self, item: _Item) -> dict[str, Any]:
        """adapter_meta for an individual line, privacy-scrubbed for private items."""
        if item.private:
            # Private items carry ONLY id + state -- no file_name/source/duration/error.
            return {"item_id": item.item_id, "state": item.state, "private": True}
        return {
            "item_id": item.item_id,
            "state": item.state,
            "private": False,
            "file_name": item.file_name,
            "source": item.source,
            "duration_seconds": item.duration_seconds,
        }

    def _individual(
        self, item: _Item, *, domain: str, since: datetime | None
    ) -> LineObservation | None:
        line_state, ball = _LINE_STATE[item.state]

        # Resolved lines (done/clean, skipped) are closed loops. Emit them only
        # inside the ``since`` window so the append-only history of completed
        # items does not accumulate unboundedly in the ledger. Active loops
        # (failed / processing) always surface regardless of age.
        if line_state == "resolved" and since is not None:
            if item.last_event_at is not None and item.last_event_at < since:
                return None

        # A clean done becomes waiting_on_me only if a needs-human review flag is
        # set (forward-compat hook; not present in today's queue).
        if item.state == "done" and item.needs_human:
            line_state, ball = "waiting_on_me", "me"

        priority = "P2" if line_state == "waiting_on_me" else "P3"

        if item.state == "failed":
            reason_codes: tuple[str, ...] = ("voice_failed_quarantined",)
        elif item.state == "done" and item.needs_human:
            reason_codes = ("voice_needs_human",)
        else:
            reason_codes = (f"voice_{item.state}",)

        # Evidence is state-only for private items; for a public failure the
        # (non-transcript) error string is a useful, non-sensitive hint.
        evidence = ""
        if not item.private and item.state == "failed" and item.error:
            evidence = _clean(item.error, limit=280)

        last_ref = f"voice:{item.item_id}"
        event = LineEventObs(
            event_id=item.last_event_type or item.state,
            ts=item.last_event_at,
            direction="internal",
            actor="voice",
            ref=last_ref,
            summary=item.last_event_type or item.state,  # event name only; no content
            raw_meta={},
        )

        return LineObservation(
            line_id=last_ref,
            domain=domain,
            channel=self.channel,
            source=self.source,
            title=self._title(item),
            state=line_state,
            ball=ball,
            priority=priority,
            events=(event,),
            participants=("me", "voice"),
            counterpart="voice",
            last_event_at=item.last_event_at,
            last_event_ref=last_ref,
            last_event_direction="internal",
            evidence=evidence,
            reason_codes=reason_codes,
            confidence=1.0,  # deterministic replay, not a heuristic guess
            adapter_meta=self._base_meta(item),
        )

    def _aggregate(self, awaiting: list[_Item], *, domain: str) -> LineObservation:
        count = len(awaiting)
        dated = [i.last_event_at for i in awaiting if i.last_event_at is not None]
        oldest = min(dated) if dated else None
        newest = max(dated) if dated else None
        oldest_date = oldest.date().isoformat() if oldest is not None else "unknown"

        # Sample the oldest few item ids (ids only -- always safe, even private).
        by_age = sorted(
            awaiting,
            key=lambda i: (i.last_event_at is None, i.last_event_at or self.now),
        )
        sample_ids = [i.item_id for i in by_age[:_SAMPLE_LIMIT]]

        oldest_age_days: float | None = None
        if oldest is not None:
            oldest_age_days = round((self.now - oldest).total_seconds() / 86400.0, 2)

        title = (
            f"{count} recording{'s' if count != 1 else ''} awaiting approval "
            f"(backlog, oldest {oldest_date})"
        )

        meta: dict[str, Any] = {
            "kind": "awaiting_backlog",
            "count": count,
            "oldest": oldest.isoformat() if oldest is not None else None,
            "oldest_date": oldest_date,
            "oldest_age_days": oldest_age_days,
            "newest": newest.isoformat() if newest is not None else None,
            "sample_item_ids": sample_ids,
        }

        return LineObservation(
            line_id=_AWAITING_BACKLOG_ID,
            domain=domain,
            channel=self.channel,
            source=self.source,
            title=title,
            state="waiting_on_me",
            ball="me",
            priority="P2",
            events=(),
            participants=("me", "voice"),
            counterpart="voice",
            last_event_at=newest,
            last_event_ref=_AWAITING_BACKLOG_ID,
            last_event_direction="internal",
            evidence=f"{count} recordings awaiting your approve/skip decision.",
            reason_codes=("voice_awaiting_backlog",),
            confidence=1.0,
            adapter_meta=meta,
        )

    # -- helpers -----------------------------------------------------------

    def _as_aware(self, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _clean(text: str, *, limit: int = 280) -> str:
    """Collapse whitespace and truncate so no source string leaks unbounded."""
    collapsed = " ".join((text or "").split()).strip()
    if len(collapsed) > limit:
        return collapsed[: limit - 1].rstrip() + "…"
    return collapsed
