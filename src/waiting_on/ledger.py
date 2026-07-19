from __future__ import annotations

import json
import sys
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .adapters.base import LineObservation
from .config import WaitingOnConfig
from .models import Message, parse_date
from .paths import DEFAULT_DOMAIN
from .rules_engine import RuleSet
from .storage import LeadWriteConflict, WaitingOnStore
from .tuning import TuningConfig, reclassify_agent

PRIORITY_ORDER = {"P1": 0, "P2": 1, "P3": 2}

# Stored JSON columns on a lines row. Used only to NAME a corrupt column in a
# skip warning (value-free); the values themselves are never surfaced.
_JSON_COLUMNS = (
    "adapter_meta_json",
    "participants_json",
    "topic_tags_json",
    "reason_codes_json",
)


def _lead_content(lead: "ManualLead") -> dict[str, Any]:
    """A lead's content for seed-idempotence comparison, ignoring created_at.

    created_at is excluded because the stored value always wins on reconcile, so
    it must not count as a content difference that forces a rewrite."""
    payload = lead.to_payload()
    payload.pop("created_at", None)
    return payload


def _is_bad_json(raw: Any, column: str) -> bool:
    try:
        value = raw[column]
    except (IndexError, KeyError):
        return False
    if value in (None, ""):
        return False
    try:
        json.loads(value)
        return False
    except (ValueError, TypeError):
        return True


class TenantWallError(PermissionError):
    """Raised when a session tries to touch a domain outside its allow-list."""


class AmbiguousDomainError(ValueError):
    """Raised when a line_id exists in more than one allowed domain and no
    explicit domain was given, so a write cannot pick a target unambiguously."""

    def __init__(self, line_id: str, domains: list[str]):
        self.line_id = line_id
        self.domains = domains
        super().__init__(
            f"line_id '{line_id}' exists in multiple allowed domains "
            f"({', '.join(domains)}); pass --domain to choose one."
        )


class Ledger:
    """Cross-domain facade. Enforces the tenant walls (separate DB per domain),
    routes email refresh per account, and merges the open-loops view across the
    domains the current profile is allowed to open."""

    def __init__(self, config: WaitingOnConfig, *, profile: str | None = None):
        self.config = config
        self.profile = profile
        self._allowed = tuple(config.resolve_allowed_domains(profile))
        self._stores: dict[str, WaitingOnStore] = {}

    @property
    def allowed_domains(self) -> tuple[str, ...]:
        return self._allowed

    def is_allowed(self, domain: str) -> bool:
        return domain in self._allowed

    def store_for(self, domain: str) -> WaitingOnStore:
        if not self.is_allowed(domain):
            raise TenantWallError(
                f"Domain '{domain}' is not in the allowed set {self._allowed} for this profile"
            )
        store = self._stores.get(domain)
        if store is None:
            store = WaitingOnStore(
                self.config,
                domain=domain,
                db_path=self.config.paths.domain_db_path(domain),
            )
            self._stores[domain] = store
        return store

    # ------------------------------------------------------------ email intake
    def refresh_email(self, messages: Iterable[Message], *, source: str = "unknown") -> dict[str, Any]:
        """Route messages to their account's domain and upsert per domain.

        Messages whose domain is outside the allow-list are skipped (reported),
        never written."""
        by_domain: dict[str, list[Message]] = {}
        for message in messages:
            domain = self.config.domain_for_account(message.account)
            by_domain.setdefault(domain, []).append(message)

        results: dict[str, Any] = {"source": source, "domains": {}, "skipped_domains": []}
        total_messages = 0
        total_threads = 0
        for domain, domain_messages in sorted(by_domain.items()):
            if not self.is_allowed(domain):
                results["skipped_domains"].append(domain)
                continue
            outcome = self.store_for(domain).upsert_messages(domain_messages, source=source)
            results["domains"][domain] = outcome
            total_messages += outcome["messages"]
            total_threads += outcome["threads"]
        results["messages"] = total_messages
        results["threads"] = total_threads
        return results

    # -------------------------------------------------------- generic intake
    def ingest(self, domain: str, observations: Iterable[LineObservation]) -> dict[str, Any]:
        store = self.store_for(domain)
        outcome = store.ingest_observations(observations)
        store.write_reports()
        return {"domain": domain, **outcome}

    # -------------------------------------------------------- agent threads
    def refresh_agents(
        self,
        *,
        now: datetime | None = None,
        idle_hours: float = 2.0,
        max_age_days: float = 14.0,
    ) -> dict[str, Any]:
        """Run the agent-threads adapter for every allowed domain that configures
        ``agent_roots``. Each domain reads only its own roots (tenant boundary)."""
        from .adapters.agent_threads import AgentThreadsAdapter

        now = now or datetime.now(timezone.utc)
        results: dict[str, Any] = {"domains": {}, "waiting_on_me": 0, "lines": 0}
        for domain in self._allowed:
            domain_config = self.config.domain(domain)
            roots = self._expand_roots(domain_config.agent_roots if domain_config else ())
            if not roots:
                continue
            adapter = AgentThreadsAdapter(
                roots, now=now, idle_hours=idle_hours, max_age_days=max_age_days
            )
            observations = list(adapter.collect(domain=domain, since=None, config=self.config))
            store = self.store_for(domain)
            store.ingest_observations(observations)
            store.write_reports()
            waiting = sum(1 for obs in observations if obs.ball == "me")
            results["domains"][domain] = {"lines": len(observations), "waiting_on_me": waiting}
            results["lines"] += len(observations)
            results["waiting_on_me"] += waiting
        return results

    @staticmethod
    def _expand_roots(roots: Iterable[str]) -> list[Path]:
        return [Path(root).expanduser() for root in roots if root]

    # ------------------------------------------------------------- voice spine
    def refresh_voice(self, *, now: datetime | None = None, since: datetime | None = None) -> dict[str, Any]:
        """Run the voice adapter for every allowed domain that configures a
        ``voice_queue``. Observe-only; fails soft if the queue file is absent."""
        from .adapters.voice import VoiceAdapter

        now = now or datetime.now(timezone.utc)
        results: dict[str, Any] = {"domains": {}, "waiting_on_me": 0, "lines": 0}
        for domain in self._allowed:
            domain_config = self.config.domain(domain)
            queue = domain_config.voice_queue if domain_config else ""
            if not queue:
                continue
            adapter = VoiceAdapter(Path(queue).expanduser(), now=now)
            observations = list(adapter.collect(domain=domain, since=since, config=self.config))
            store = self.store_for(domain)
            store.ingest_observations(observations)
            store.write_reports()
            waiting = sum(1 for obs in observations if obs.ball == "me")
            results["domains"][domain] = {"lines": len(observations), "waiting_on_me": waiting}
            results["lines"] += len(observations)
            results["waiting_on_me"] += waiting
        return results

    # ------------------------------------------------------------ manual leads
    def add_leads(
        self,
        domain: str,
        leads: Iterable["ManualLead"],
        *,
        now: datetime | None = None,
        action: str = "add",
    ) -> list[dict[str, Any]]:
        """Normalize and persist explicit leads inside one allowed domain."""
        from .adapters.manual_leads import ManualLeadAdapter

        store = self.store_for(domain)
        leads = [self._preserve_created_at(store, lead) for lead in leads]
        adapter = ManualLeadAdapter(leads, now=now, action=action)
        observations = list(adapter.collect(domain=domain, config=self.config))
        self.ingest(domain, observations)
        return [self.lead_show(obs.line_id, domain=domain)["lead"] for obs in observations]

    def _preserve_created_at(self, store: WaitingOnStore, lead: "ManualLead") -> "ManualLead":
        """Carry a lead's original created_at forward on re-write.

        A fixture lead carries no created_at, so a naive re-seed would restamp
        it to the current run time. When an explicit-id lead already exists, we
        reuse its stored created_at so re-seeding is idempotent instead of
        rewriting history."""
        if not lead.line_id or lead.created_at:
            return lead
        existing = self._stored_created_at(store, lead.line_id)
        return replace(lead, created_at=existing) if existing else lead

    @staticmethod
    def _stored_created_at(store: WaitingOnStore, line_id: str) -> str:
        store.init()
        with store.connection() as conn:
            row = conn.execute(
                "SELECT adapter_meta_json FROM lines WHERE line_id = ?", (line_id,)
            ).fetchone()
        if row is None:
            return ""
        try:
            meta = json.loads(row["adapter_meta_json"] or "{}")
        except (ValueError, TypeError):
            return ""
        created = meta.get("created_at") if isinstance(meta, dict) else ""
        return str(created or "")

    def seed_leads(
        self,
        domain: str,
        leads: Iterable["ManualLead"],
        *,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Reconcile fixture leads into one domain, transactionally and idempotently.

        Each row is written under the same compare-and-swap as a manual edit, so
        a seed racing a manual edit LOSES per-row (reported as a conflict) instead
        of silently reverting the edit. Reconcile rules:

        - An existing row's stored ``created_at`` always wins, even if the
          fixture supplies one, so seed never rewrites creation history.
        - If the canonical fixture content already matches the stored row, the
          row is skipped entirely (no line, event, or audit write).
        - Otherwise a CAS write applies the change and records one seed event."""
        from .adapters.manual_leads import ManualLeadAdapter, lead_from_line

        store = self.store_for(domain)
        results: list[dict[str, Any]] = []
        for lead in leads:
            snapshot = store.read_line_with_version(lead.line_id) if lead.line_id else None
            if snapshot is not None:
                stored_dict, expected_version = snapshot
                stored_lead = lead_from_line(stored_dict)
                target = replace(lead, created_at=stored_lead.created_at or lead.created_at)
                if _lead_content(target) == _lead_content(stored_lead):
                    results.append({**self._lead_payload(target, domain), "seed": "unchanged"})
                    continue
            else:
                target, expected_version = lead, None
            observation = list(
                ManualLeadAdapter([target], now=now, action="seed").collect(domain=domain)
            )[0]
            try:
                store.apply_lead_update(observation, expected_version=expected_version)
            except LeadWriteConflict as exc:
                results.append({"error": "conflict", "line_id": exc.line_id, "seed": "conflict"})
                continue
            # adapter_meta is exactly the committed payload (generated line_id +
            # resolved created_at), so it reflects what the transaction wrote.
            committed = {**observation.adapter_meta, "domain": domain, "entity": "lead"}
            results.append({**committed, "seed": "written"})
        self._safe_write_reports(store)
        return results

    def lead_list(
        self,
        *,
        status: str = "open",
        domain: str | None = None,
        limit: int = 200,
        skipped: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """List lead entities, with active leads as the default queue.

        A single malformed lead row is skipped with a value-free warning to
        stderr (naming only the offending field names, never their contents)
        instead of raising. One bad row must never brick the whole queue, since
        the exporter, HTML board, and digests all read through this path. Both
        the raw-JSON decode and the field validation happen inside the per-row
        isolation boundary, so a corrupt stored column is a skipped row, not a
        crash. When ``skipped`` is provided, each skip is recorded there (domain
        + value-free field names) so a machine consumer can fail closed instead
        of trusting a partial or falsely-empty snapshot.

        A genuine database error (not a per-row decode/validation failure) still
        propagates: those are surfaced by ``iter_lead_rows`` outside the try."""
        from .adapters.manual_leads import lead_from_line

        rows: list[dict[str, Any]] = []
        for name in self._target_domains(domain):
            store = self.store_for(name)
            for raw in store.iter_lead_rows():
                try:
                    line = store._line_row_to_dict(raw)  # JSON decode inside isolation
                    lead = lead_from_line(line).to_payload()
                except (ValueError, TypeError):
                    fields = self._skip_fields(store, raw)
                    self._warn_skip(name, fields, skipped)
                    continue
                if status == "open" and lead["status"] == "done":
                    continue
                if status not in ("open", "all") and lead["status"] != status:
                    continue
                lead["domain"] = name
                lead["entity"] = "lead"
                rows.append(lead)
        rows.sort(
            key=lambda lead: (
                0 if lead["ball"] == "us" else 1,
                lead["due"] is None,
                lead["due"] or "",
                lead["name"].lower(),
            )
        )
        return rows[:limit]

    @staticmethod
    def _skip_fields(store: WaitingOnStore, raw: Any) -> list[str]:
        """Value-free names of the fields that make ``raw`` unusable.

        Tries the stored JSON columns first (a corrupt column is named without
        its contents), then falls back to lead-field validation on the decoded
        row. Never returns any field value."""
        from .adapters.manual_leads import lead_field_errors

        bad_json = [col for col in _JSON_COLUMNS if _is_bad_json(raw, col)]
        if bad_json:
            return bad_json
        try:
            line = store._line_row_to_dict(raw)
        except (ValueError, TypeError):
            # A *_json column outside the known set is corrupt; name it generically.
            return ["stored_json"]
        return lead_field_errors(line)

    @staticmethod
    def _warn_skip(domain: str, fields: list[str], skipped: list[dict[str, Any]] | None) -> None:
        joined = ", ".join(fields)
        print(
            f"waiting-on: warning: skipping malformed lead in domain "
            f"'{domain}' (invalid field(s): {joined})",
            file=sys.stderr,
        )
        if skipped is not None:
            skipped.append({"domain": domain, "fields": list(fields)})

    def lead_show(self, line_id: str, *, domain: str | None = None) -> dict[str, Any]:
        from .adapters.manual_leads import lead_from_line

        name, store = self.find_line(line_id, domain=domain)
        shown = store.show_thread(line_id)
        lead = lead_from_line(shown["line"]).to_payload()
        lead["domain"] = name
        lead["entity"] = "lead"
        return {"lead": lead, "events": shown["events"]}

    def update_lead(
        self,
        line_id: str,
        *,
        domain: str | None = None,
        ball: str | None = None,
        status: str | None = None,
        notes: str | None = None,
        due: str | None = None,
        org: str | None = None,
        contact: str | None = None,
        now: datetime | None = None,
        action: str = "bump",
    ) -> dict[str, Any]:
        """Transactionally update one lead and record an event for the change.

        The read of the current lead and the write of the new one are guarded by
        a compare-and-swap on the row's version: if a concurrent writer commits
        in between, this raises ``LeadWriteConflict`` rather than silently
        clobbering their change (reopening a completed lead, dropping a note).

        Only non-None fields are applied, so callers set exactly what they mean
        to change. An ``edit`` that would change nothing is refused as a no-op."""
        from .adapters.manual_leads import ManualLeadAdapter, lead_from_line

        name, store = self.find_line(line_id, domain=domain)
        # Payload AND version come from ONE snapshot of the same row, so the CAS
        # cannot pass against a version that belongs to a newer payload than the
        # one we built from (which would silently revert the newer write).
        snapshot = store.read_line_with_version(line_id)
        if snapshot is None:
            raise ValueError(f"Lead not found: {line_id}")
        line_dict, expected_version = snapshot
        current = lead_from_line(line_dict)
        updated = replace(
            current,
            ball=ball if ball is not None else current.ball,
            status=status if status is not None else current.status,
            notes=notes if notes is not None else current.notes,
            due=due if due is not None else current.due,
            org=org if org is not None else current.org,
            contact=contact if contact is not None else current.contact,
        ).validated()
        if action == "edit" and updated.to_payload() == current.to_payload():
            raise ValueError(
                "lead edit is a no-op: the supplied values already match the lead"
            )
        observation = list(
            ManualLeadAdapter([updated], now=now, action=action).collect(domain=name)
        )[0]
        store.apply_lead_update(observation, expected_version=expected_version)
        self._safe_write_reports(store)
        # Return the payload THIS transaction committed, not a fresh post-commit
        # read that a concurrent writer may already have changed (which would let
        # a `done` return a row a racing writer just reopened).
        return self._lead_payload(updated, name)

    @staticmethod
    def _lead_payload(lead: "ManualLead", domain: str) -> dict[str, Any]:
        payload = lead.to_payload()
        payload["domain"] = domain
        payload["entity"] = "lead"
        return payload

    def _safe_write_reports(self, store: WaitingOnStore) -> None:
        """Refresh the markdown/health reports, but never let a report failure
        turn an already-committed lead write into an error the caller retries
        (which would append a second event). Report drift self-heals next run."""
        try:
            store.write_reports()
        except Exception as exc:  # noqa: BLE001 - report refresh is best-effort
            print(
                f"waiting-on: warning: lead write committed but report refresh "
                f"failed ({type(exc).__name__}); reports will refresh next run.",
                file=sys.stderr,
            )

    # ------------------------------------------------------------------ views
    def loops(
        self,
        *,
        ball: str | None = None,
        state: str | None = None,
        channel: str | None = None,
        domain: str | None = None,
        limit: int = 200,
        tuning: "TuningConfig | None" = None,
        now: datetime | None = None,
        rules: "RuleSet | None" = None,
        waiting: bool = False,
    ) -> list[dict[str, Any]]:
        """Merged open-loops view across allowed domains (read-only join).

        When ``tuning`` is supplied, agent lines are reclassified from their stored
        facts at view time (staleness is a view-time decision, not baked), so a
        threshold change reflows the view with no transcript re-scan. Email lines
        keep their judged state. When ``tuning`` is None, stored state is used."""
        domains = self._target_domains(domain)
        merged: list[dict[str, Any]] = []
        for name in domains:
            store = self.store_for(name)
            if tuning is None:
                merged.extend(store.list_threads(ball=ball, state=state, channel=channel, limit=limit))
            else:
                # Fetch without ball/state SQL filter, reclassify agent lines, then
                # filter in Python so the filter reflects the tuned state.
                rows = store.list_threads(channel=channel, limit=100000)
                now_value = now or datetime.now(timezone.utc)
                for row in rows:
                    if row.get("channel") == "agent":
                        _apply_agent_tuning(row, tuning, now_value)
                merged.extend(
                    row for row in rows
                    if (ball is None or row.get("ball") == ball)
                    and (state is None or row.get("state") == state)
                )
        if waiting:
            # Only open loops (both balls) - the TUI's default view. Hides the
            # resolved/no-action long tail without forcing a one-ball filter.
            merged = [row for row in merged if row.get("ball") in ("me", "them")]
        # Stable two-pass sort: newest first within each priority band.
        merged.sort(key=lambda row: (row.get("last_event_at") or ""), reverse=True)
        merged.sort(key=lambda row: PRIORITY_ORDER.get(row.get("priority", "P3"), 3))
        # View-time filter rules (hide/show/pin), hot-read so edits apply on the
        # next look. Applied after sorting so pinned rows float to the top.
        if rules is None:
            rules = RuleSet.load()
        merged = rules.apply(merged, now=now or datetime.now(timezone.utc))
        return merged[:limit]

    def find_line(self, line_id: str, *, domain: str | None = None) -> tuple[str, WaitingOnStore]:
        targets = self._target_domains(domain)
        # Scan ALL target domains, not just the first hit: the same explicit
        # line_id can exist in two allowed domains, and picking whichever comes
        # first in the profile silently writes to the wrong tenant. When domain
        # is given, targets is a single domain, so this can never be ambiguous.
        matches = [name for name in targets if self._line_in(name, "lines", "line_id", line_id)]
        if len(matches) > 1:
            raise AmbiguousDomainError(line_id, matches)
        if len(matches) == 1:
            return matches[0], self.store_for(matches[0])
        # fall back to email message lookup (line may not be computed yet)
        email_matches = [name for name in targets if self._line_in(name, "messages", "thread_key", line_id)]
        if len(email_matches) > 1:
            raise AmbiguousDomainError(line_id, email_matches)
        if len(email_matches) == 1:
            return email_matches[0], self.store_for(email_matches[0])
        raise ValueError(f"Line not found in allowed domains {self._allowed}: {line_id}")

    def _line_in(self, domain: str, table: str, column: str, line_id: str) -> bool:
        store = self.store_for(domain)
        store.init()
        with store.connection() as conn:
            row = conn.execute(
                f"SELECT 1 FROM {table} WHERE {column} = ? LIMIT 1", (line_id,)
            ).fetchone()
        return row is not None

    def health(self) -> dict[str, Any]:
        per_domain = {}
        waiting_on_me = 0
        waiting_on_them = 0
        for name in self._allowed:
            info = self.store_for(name).health()
            per_domain[name] = info
            waiting_on_me += info["waiting_on_me"]
            waiting_on_them += info["waiting_on_them"]
        return {
            "status": "ok",
            "profile": self.profile,
            "allowed_domains": list(self._allowed),
            "waiting_on_me": waiting_on_me,
            "waiting_on_them": waiting_on_them,
            "domains": per_domain,
        }

    def _target_domains(self, domain: str | None) -> tuple[str, ...]:
        if domain is None:
            return self._allowed
        if not self.is_allowed(domain):
            raise TenantWallError(
                f"Domain '{domain}' is not in the allowed set {self._allowed} for this profile"
            )
        return (domain,)


def _apply_agent_tuning(row: dict[str, Any], tuning: TuningConfig, now: datetime) -> None:
    """Reclassify one agent line in place from its stored facts + hot thresholds."""
    meta = row.get("adapter_meta") or {}
    tail_kind = meta.get("tail_kind")
    if not tail_kind:
        return  # no stored fact to reclassify from; leave the baked state
    state, ball, priority, confidence, reasons = reclassify_agent(
        tail_kind=tail_kind,
        last_event_at=parse_date(row.get("last_event_at")),
        is_live=bool(meta.get("is_live")),
        now=now,
        tuning=tuning,
    )
    row["state"] = state
    row["ball"] = ball
    row["priority"] = priority
    row["confidence"] = confidence
    row["reason_codes"] = list(reasons)


def default_store(config: WaitingOnConfig) -> WaitingOnStore:
    """Convenience for single-domain callers (tests, legacy paths)."""
    return WaitingOnStore(config, domain=DEFAULT_DOMAIN, db_path=config.paths.domain_db_path(DEFAULT_DOMAIN))
