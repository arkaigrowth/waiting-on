"""Manual lead adapter for deterministic, local lead tracking."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any
from uuid import uuid4

from .base import LineEventObs, LineObservation

LEAD_CHANNELS = ("email", "text", "phone", "form")
LEAD_STATUSES = ("open", "waiting", "done")
LEAD_BALLS = ("us", "them")


@dataclass(frozen=True)
class ManualLead:
    name: str
    org: str = ""
    contact_channel: str = "email"
    contact: str = ""
    thread_ref: str = ""
    status: str = "open"
    ball: str = "us"
    due: str = ""
    notes: str = ""
    line_id: str = ""
    created_at: str = ""

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "ManualLead":
        return cls(
            name=_text(payload.get("name")),
            org=_text(payload.get("org")),
            contact_channel=_text(payload.get("channel") or payload.get("contact_channel")) or "email",
            contact=_text(payload.get("contact")),
            thread_ref=_text(payload.get("thread_ref")),
            status=_text(payload.get("status")) or "open",
            ball=_text(payload.get("ball")) or "us",
            due=_text(payload.get("due")),
            notes=_text(payload.get("notes")),
            line_id=_text(payload.get("line_id") or payload.get("id")),
            created_at=_text(payload.get("created_at")),
        ).validated()

    def validated(self) -> "ManualLead":
        if not self.name:
            raise ValueError("lead name is required")
        if self.contact_channel not in LEAD_CHANNELS:
            raise ValueError(f"lead channel must be one of: {', '.join(LEAD_CHANNELS)}")
        if self.status not in LEAD_STATUSES:
            raise ValueError(f"lead status must be one of: {', '.join(LEAD_STATUSES)}")
        if self.ball not in LEAD_BALLS:
            raise ValueError(f"lead ball must be one of: {', '.join(LEAD_BALLS)}")
        if self.due:
            try:
                date.fromisoformat(self.due)
            except ValueError as exc:
                raise ValueError("lead due must be an ISO date in YYYY-MM-DD form") from exc
        if self.line_id and not self.line_id.startswith("lead:"):
            raise ValueError("lead id must start with 'lead:'")
        return self

    def with_id(self) -> "ManualLead":
        if self.line_id:
            return self
        slug = re.sub(r"[^a-z0-9]+", "-", self.name.lower()).strip("-") or "lead"
        # 16 hex chars (64 bits) of randomness: collision odds are negligible at
        # this scale, and the seed insert path CAS-checks the id (expected-absent)
        # so an accidental collision surfaces as a conflict, not a silent merge.
        return ManualLead(**{**self.__dict__, "line_id": f"lead:{slug}-{uuid4().hex[:16]}"})

    def to_payload(self) -> dict[str, Any]:
        return {
            "line_id": self.line_id,
            "name": self.name,
            "org": self.org,
            "channel": self.contact_channel,
            "contact": self.contact,
            "thread_ref": self.thread_ref,
            "status": self.status,
            "ball": self.ball,
            "due": self.due or None,
            "notes": self.notes,
            "created_at": self.created_at,
        }


class ManualLeadAdapter:
    """Normalize explicit human-entered leads into ledger observations."""

    name = "manual-leads"
    channel = "lead"
    source = "manual-lead"

    def __init__(self, leads: Iterable[ManualLead], *, now: datetime | None = None, action: str = "add"):
        self.leads = tuple(lead.validated().with_id() for lead in leads)
        self.now = now or datetime.now(timezone.utc)
        if self.now.tzinfo is None:
            self.now = self.now.replace(tzinfo=timezone.utc)
        self.action = action

    def collect(
        self,
        *,
        domain: str,
        since: datetime | None = None,
        config: Any = None,
    ) -> Iterable[LineObservation]:
        del since, config
        for lead in self.leads:
            yield self._observation(lead, domain=domain)

    def _observation(self, lead: ManualLead, *, domain: str) -> LineObservation:
        done = lead.status == "done"
        ledger_ball = "none" if done else ("me" if lead.ball == "us" else "them")
        state = "resolved" if done else ("waiting_on_me" if lead.ball == "us" else "waiting_on_them")
        priority = "P3" if done or lead.ball == "them" else "P2"
        timestamp = self.now.astimezone(timezone.utc).replace(microsecond=0)
        created_at = lead.created_at or timestamp.isoformat().replace("+00:00", "Z")
        meta = {**lead.to_payload(), "created_at": created_at}
        ref = lead.thread_ref or lead.line_id
        event = LineEventObs(
            event_id=self._event_id(lead),
            ts=timestamp,
            direction="internal",
            actor="me",
            ref=ref,
            summary=lead.notes or self.action,
            raw_meta={"action": self.action, "ball": lead.ball, "status": lead.status},
        )
        participants = tuple(value for value in (lead.name, lead.org, lead.contact) if value)
        return LineObservation(
            line_id=lead.line_id,
            domain=domain,
            channel=self.channel,
            source=self.source,
            title=lead.name,
            state=state,
            ball=ledger_ball,
            priority=priority,
            events=(event,),
            participants=participants,
            counterpart=lead.org or lead.contact,
            last_event_at=timestamp,
            last_event_ref=ref,
            last_event_direction="internal",
            evidence=lead.notes,
            reason_codes=(f"manual_lead_{lead.status}",),
            confidence=1.0,
            adapter_meta=meta,
        )

    def _event_id(self, lead: "ManualLead") -> str:
        """Event id for this write.

        A ``seed`` is a reconcile primitive, so its event id is a deterministic
        hash of the lead's content (ignoring the volatile ``created_at``). Re-
        seeding identical content collapses onto the same event via the
        ``(line_id, event_id)`` upsert instead of appending a duplicate. Every
        other action (add/bump/done/edit) is a distinct human act and keeps a
        unique random id so the activity log preserves each one."""
        if self.action == "seed":
            content = {k: v for k, v in lead.to_payload().items() if k != "created_at"}
            digest = hashlib.sha256(
                json.dumps(content, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()[:24]
            return f"manual:seed:{digest}"
        return f"manual:{self.action}:{uuid4().hex}"


def lead_from_line(row: dict[str, Any]) -> ManualLead:
    meta = row.get("adapter_meta") or {}
    if row.get("channel") != "lead" or not isinstance(meta, dict):
        raise ValueError(f"Line is not a manual lead: {row.get('line_id', '')}")
    return ManualLead.from_payload({**meta, "line_id": row.get("line_id")})


def lead_field_errors(row: dict[str, Any]) -> list[str]:
    """Return the names of the fields that make ``row`` an invalid lead.

    Value-free by construction: it reports which fields are malformed, never
    their contents, so a warning built from it cannot leak lead data. Used by
    the queue's per-row isolation to name why a row was skipped."""
    meta = row.get("adapter_meta")
    if row.get("channel") != "lead":
        return ["channel"]
    if not isinstance(meta, dict):
        return ["adapter_meta"]
    payload = {**meta, "line_id": row.get("line_id")}
    bad: list[str] = []
    if not _text(payload.get("name")):
        bad.append("name")
    channel = _text(payload.get("channel") or payload.get("contact_channel")) or "email"
    if channel not in LEAD_CHANNELS:
        bad.append("channel")
    status = _text(payload.get("status")) or "open"
    if status not in LEAD_STATUSES:
        bad.append("status")
    ball = _text(payload.get("ball")) or "us"
    if ball not in LEAD_BALLS:
        bad.append("ball")
    due = _text(payload.get("due"))
    if due:
        try:
            date.fromisoformat(due)
        except ValueError:
            bad.append("due")
    line_id = _text(payload.get("line_id") or payload.get("id"))
    if line_id and not line_id.startswith("lead:"):
        bad.append("id")
    return bad or ["unknown"]


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()
