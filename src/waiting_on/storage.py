from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from collections import defaultdict
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .adapters.base import LineObservation
from .config import WaitingOnConfig
from .models import Message, ThreadJudgment, iso_now, isoformat, parse_date
from .rules import judge_thread


SCHEMA_VERSION = 2

DEFAULT_DOMAIN = "default"


class LeadWriteConflict(RuntimeError):
    """Raised when a compare-and-swap lead write loses a concurrent race.

    The row's version moved between the read and the write, so another writer
    committed in between. The caller must re-read the current lead and decide
    what to do rather than blindly overwriting it (which is how a completed
    lead silently reopens or a note gets dropped)."""

    def __init__(self, line_id: str):
        super().__init__(
            f"Lead '{line_id}' changed under a concurrent write; re-read and retry."
        )
        self.line_id = line_id


class LeadWriteBusy(LeadWriteConflict):
    """Raised when a lead write cannot acquire the write lock in time.

    A subclass of ``LeadWriteConflict`` so every ``except LeadWriteConflict``
    caller handles it identically (re-read and retry is the safe response to a
    busy database too), but with its own message so the two are distinguishable
    in logs."""

    def __init__(self, line_id: str):
        RuntimeError.__init__(
            self,
            f"Lead '{line_id}' write timed out waiting for the lock; retry shortly.",
        )
        self.line_id = line_id


class WaitingOnStore:
    """State store for a single domain's SQLite database.

    Holds the generalized ``lines``/``line_events`` ledger plus email-adapter raw
    tables (``messages``/``attachments``). A ``Ledger`` composes one store per
    domain and enforces the tenant walls; construct this directly for the
    single-domain (``default``) case.
    """

    def __init__(
        self,
        config: WaitingOnConfig,
        *,
        domain: str = DEFAULT_DOMAIN,
        db_path: Path | None = None,
    ):
        self.config = config
        self.paths = config.paths
        self.domain = domain
        self.db_path = db_path or config.paths.db_path

    # ------------------------------------------------------------------ paths
    @property
    def report_dir(self) -> Path:
        if self.domain == DEFAULT_DOMAIN:
            return self.paths.report_dir
        return self.paths.report_dir / "domains" / self.domain

    # ------------------------------------------------------------- connection
    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        # Concurrent lead writers serialize on an immediate write lock; without a
        # busy timeout the loser would get "database is locked" instead of
        # waiting its turn and then observing the compare-and-swap conflict.
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    @contextmanager
    def connection(self) -> Iterable[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    def init(self) -> None:
        self.paths.ensure_private_dirs()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                  key TEXT PRIMARY KEY,
                  value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                  account TEXT NOT NULL,
                  message_id TEXT NOT NULL,
                  gmail_thread_id TEXT NOT NULL,
                  thread_key TEXT NOT NULL,
                  subject TEXT NOT NULL DEFAULT '',
                  from_raw TEXT NOT NULL DEFAULT '',
                  from_email TEXT NOT NULL DEFAULT '',
                  to_raw TEXT NOT NULL DEFAULT '',
                  cc_raw TEXT NOT NULL DEFAULT '',
                  date_utc TEXT NOT NULL,
                  labels_json TEXT NOT NULL DEFAULT '[]',
                  snippet TEXT NOT NULL DEFAULT '',
                  body_snippet TEXT NOT NULL DEFAULT '',
                  has_attachments INTEGER NOT NULL DEFAULT 0,
                  inserted_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL,
                  PRIMARY KEY (account, message_id)
                );

                CREATE INDEX IF NOT EXISTS idx_messages_thread
                  ON messages (thread_key, date_utc);

                CREATE TABLE IF NOT EXISTS attachments (
                  account TEXT NOT NULL,
                  message_id TEXT NOT NULL,
                  attachment_id TEXT NOT NULL,
                  filename TEXT NOT NULL DEFAULT '',
                  mime_type TEXT NOT NULL DEFAULT '',
                  size INTEGER NOT NULL DEFAULT 0,
                  is_image INTEGER NOT NULL DEFAULT 0,
                  inserted_at TEXT NOT NULL,
                  PRIMARY KEY (account, message_id, attachment_id),
                  FOREIGN KEY (account, message_id)
                    REFERENCES messages (account, message_id)
                    ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS lines (
                  line_id TEXT PRIMARY KEY,
                  domain TEXT NOT NULL DEFAULT 'default',
                  channel TEXT NOT NULL DEFAULT 'email',
                  source TEXT NOT NULL DEFAULT '',
                  account TEXT NOT NULL DEFAULT '',
                  gmail_thread_id TEXT NOT NULL DEFAULT '',
                  title TEXT NOT NULL DEFAULT '',
                  participants_json TEXT NOT NULL DEFAULT '[]',
                  topic_tags_json TEXT NOT NULL DEFAULT '[]',
                  repo TEXT,
                  state TEXT NOT NULL,
                  ball TEXT NOT NULL,
                  priority TEXT NOT NULL,
                  last_event_at TEXT,
                  last_event_ref TEXT NOT NULL DEFAULT '',
                  last_event_direction TEXT NOT NULL DEFAULT '',
                  counterpart TEXT NOT NULL DEFAULT '',
                  next_action TEXT,
                  evidence TEXT NOT NULL DEFAULT '',
                  reason_codes_json TEXT NOT NULL DEFAULT '[]',
                  confidence REAL NOT NULL DEFAULT 0,
                  adapter_meta_json TEXT NOT NULL DEFAULT '{}',
                  updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_lines_ball
                  ON lines (ball, last_event_at DESC);
                CREATE INDEX IF NOT EXISTS idx_lines_channel
                  ON lines (channel, ball);

                CREATE TABLE IF NOT EXISTS line_events (
                  line_id TEXT NOT NULL,
                  event_id TEXT NOT NULL,
                  ts TEXT,
                  direction TEXT NOT NULL DEFAULT 'internal',
                  actor TEXT NOT NULL DEFAULT '',
                  ref TEXT NOT NULL DEFAULT '',
                  summary TEXT NOT NULL DEFAULT '',
                  raw_meta_json TEXT NOT NULL DEFAULT '{}',
                  PRIMARY KEY (line_id, event_id)
                );

                CREATE INDEX IF NOT EXISTS idx_line_events_line
                  ON line_events (line_id, ts);

                CREATE TABLE IF NOT EXISTS events (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  created_at TEXT NOT NULL,
                  kind TEXT NOT NULL,
                  thread_key TEXT,
                  payload_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS drafts (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  created_at TEXT NOT NULL,
                  thread_key TEXT NOT NULL,
                  account TEXT NOT NULL,
                  gmail_draft_id TEXT,
                  to_raw TEXT NOT NULL DEFAULT '',
                  subject TEXT NOT NULL DEFAULT '',
                  body_preview TEXT NOT NULL DEFAULT ''
                );
                """
            )
            self._migrate(conn)
            self._ensure_row_version(conn)
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
                ("schema_version", str(SCHEMA_VERSION)),
            )
            conn.commit()
        try:
            self.db_path.chmod(0o600)
        except PermissionError:
            pass

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Best-effort v1 -> v2: copy legacy thread_states rows into lines.

        The migration is defensive: if the legacy table is absent or shaped
        unexpectedly, we leave the freshly created tables in place and let the
        next refresh rebuild ``lines`` from ``messages``.
        """
        has_legacy = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='thread_states'"
        ).fetchone()
        if not has_legacy:
            return
        already = conn.execute("SELECT COUNT(*) AS c FROM lines").fetchone()["c"]
        if already:
            return
        try:
            legacy = conn.execute("SELECT * FROM thread_states").fetchall()
        except sqlite3.Error:
            return
        now = iso_now()
        for row in legacy:
            keys = row.keys()
            conn.execute(
                """
                INSERT OR IGNORE INTO lines (
                  line_id, domain, channel, source, account, gmail_thread_id,
                  title, state, ball, priority, last_event_at, last_event_ref,
                  last_event_direction, counterpart, evidence, reason_codes_json,
                  confidence, adapter_meta_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["thread_key"],
                    self.domain,
                    "email",
                    f"gmail:{row['account']}" if "account" in keys else "gmail",
                    row["account"] if "account" in keys else "",
                    row["gmail_thread_id"] if "gmail_thread_id" in keys else "",
                    row["subject"] if "subject" in keys else "",
                    row["state"],
                    row["ball"],
                    row["priority"] if "priority" in keys else "P3",
                    row["last_message_at"] if "last_message_at" in keys else None,
                    "",
                    row["last_message_direction"] if "last_message_direction" in keys else "",
                    row["counterpart"] if "counterpart" in keys else "",
                    row["evidence"] if "evidence" in keys else "",
                    row["reason_codes_json"] if "reason_codes_json" in keys else "[]",
                    row["confidence"] if "confidence" in keys else 0.0,
                    "{}",
                    now,
                ),
            )

    def _ensure_row_version(self, conn: sqlite3.Connection) -> None:
        """Idempotently add the ``row_version`` CAS counter to ``lines``.

        Additive and backward-compatible: existing databases get the column via
        ``ALTER TABLE`` with a default, freshly created ones already have it.
        The counter is internal (never projected into any command output) and
        exists solely so lead writes can compare-and-swap against concurrent
        writers."""
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(lines)")}
        if "row_version" not in columns:
            try:
                conn.execute(
                    "ALTER TABLE lines ADD COLUMN row_version INTEGER NOT NULL DEFAULT 0"
                )
            except sqlite3.OperationalError as exc:
                # Two first-time initializers can both see the column missing and
                # race the ALTER; the loser hits "duplicate column name". That is
                # the benign outcome (the column now exists), so tolerate only
                # that specific error and let anything else propagate.
                if "duplicate column" not in str(exc).lower():
                    raise

    # ----------------------------------------------------------- email intake
    def upsert_messages(self, messages: Iterable[Message], *, source: str = "unknown") -> dict[str, Any]:
        self.init()
        message_list = [message for message in messages if message.id and message.thread_id and message.account]
        now = iso_now()
        affected = sorted({message.thread_key for message in message_list})
        with self.connection() as conn:
            for message in message_list:
                labels_json = json.dumps(list(message.labels), ensure_ascii=False)
                conn.execute(
                    """
                    INSERT INTO messages (
                      account, message_id, gmail_thread_id, thread_key, subject,
                      from_raw, from_email, to_raw, cc_raw, date_utc, labels_json,
                      snippet, body_snippet, has_attachments, inserted_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account, message_id) DO UPDATE SET
                      gmail_thread_id=excluded.gmail_thread_id,
                      thread_key=excluded.thread_key,
                      subject=excluded.subject,
                      from_raw=excluded.from_raw,
                      from_email=excluded.from_email,
                      to_raw=excluded.to_raw,
                      cc_raw=excluded.cc_raw,
                      date_utc=excluded.date_utc,
                      labels_json=excluded.labels_json,
                      snippet=excluded.snippet,
                      body_snippet=excluded.body_snippet,
                      has_attachments=excluded.has_attachments,
                      updated_at=excluded.updated_at
                    """,
                    (
                        message.account,
                        message.id,
                        message.thread_id,
                        message.thread_key,
                        message.subject,
                        message.from_raw,
                        message.from_email,
                        message.to_raw,
                        message.cc_raw,
                        isoformat(message.date) or now,
                        labels_json,
                        message.snippet,
                        message.body_snippet,
                        1 if message.attachments else 0,
                        now,
                        now,
                    ),
                )
                for attachment in message.attachments:
                    if not attachment.attachment_id:
                        continue
                    conn.execute(
                        """
                        INSERT INTO attachments (
                          account, message_id, attachment_id, filename, mime_type,
                          size, is_image, inserted_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(account, message_id, attachment_id) DO UPDATE SET
                          filename=excluded.filename,
                          mime_type=excluded.mime_type,
                          size=excluded.size,
                          is_image=excluded.is_image
                        """,
                        (
                            message.account,
                            message.id,
                            attachment.attachment_id,
                            attachment.filename,
                            attachment.mime_type,
                            attachment.size,
                            1 if attachment.is_image else 0,
                            now,
                        ),
                    )
            conn.execute(
                "INSERT INTO events (created_at, kind, thread_key, payload_json) VALUES (?, ?, ?, ?)",
                (
                    now,
                    "refresh",
                    None,
                    json.dumps({"source": source, "message_count": len(message_list), "affected_threads": affected}),
                ),
            )
            conn.commit()

        for thread_key in affected:
            self.recompute_thread(thread_key, source=source)
        self.write_reports()
        return {"messages": len(message_list), "threads": len(affected)}

    def recompute_thread(self, thread_key: str, *, source: str | None = None) -> ThreadJudgment:
        """Rebuild the email line for ``thread_key`` from stored raw messages."""
        self.init()
        messages = self.messages_for_thread(thread_key)
        if not messages:
            raise ValueError(f"Thread not found: {thread_key}")
        identities = self.config.identities_for(messages[0].account)
        judgment = judge_thread(messages, identities)
        observation = self._email_observation(judgment, messages, source=source)
        self.ingest_observations([observation])
        return judgment

    def _email_observation(
        self,
        judgment: ThreadJudgment,
        messages: list[Message],
        *,
        source: str | None,
    ) -> LineObservation:
        from .adapters.base import LineEventObs

        events = tuple(
            LineEventObs(
                event_id=message.id,
                ts=message.date,
                direction=_direction_for(message, self.config.identities_for(message.account)),
                actor=message.from_email or message.from_raw,
                ref=f"msg:gmail:{message.id}",
                summary=message.snippet or message.body_snippet or message.subject,
            )
            for message in messages
        )
        participants = tuple(
            sorted({message.from_email for message in messages if message.from_email})
        )
        return LineObservation(
            line_id=judgment.thread_key,
            domain=self.domain,
            channel="email",
            source=source_label(source, judgment.account),
            account=judgment.account,
            title=judgment.subject,
            state=judgment.state,
            ball=judgment.ball,
            priority=judgment.priority,
            events=events,
            participants=participants,
            counterpart=judgment.counterpart,
            last_event_at=judgment.last_message_at,
            last_event_ref=f"msg:gmail:{messages[-1].id}" if messages else "",
            last_event_direction=judgment.last_message_direction,
            evidence=judgment.evidence,
            reason_codes=judgment.reason_codes,
            confidence=judgment.confidence,
            adapter_meta={"gmail_thread_id": judgment.gmail_thread_id},
        )

    # -------------------------------------------------------- generic ingest
    def ingest_observations(self, observations: Iterable[LineObservation]) -> dict[str, Any]:
        """Persist normalized lines + their events. Shared by every channel."""
        self.init()
        now = iso_now()
        count = 0
        with self.connection() as conn:
            for obs in observations:
                count += 1
                self._write_observation(conn, obs, now)
            conn.commit()
        return {"lines": count}

    def _write_observation(self, conn: sqlite3.Connection, obs: LineObservation, now: str) -> None:
        """Upsert one line, its events, and a judgment audit event on ``conn``.

        Does not commit; the caller owns the transaction. Every update bumps the
        internal ``row_version`` counter so lead writes can compare-and-swap
        against concurrent writers."""
        conn.execute(
            """
            INSERT INTO lines (
              line_id, domain, channel, source, account, gmail_thread_id,
              title, participants_json, topic_tags_json, repo, state, ball,
              priority, last_event_at, last_event_ref, last_event_direction,
              counterpart, next_action, evidence, reason_codes_json,
              confidence, adapter_meta_json, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(line_id) DO UPDATE SET
              domain=excluded.domain,
              channel=excluded.channel,
              source=excluded.source,
              account=excluded.account,
              gmail_thread_id=excluded.gmail_thread_id,
              title=excluded.title,
              participants_json=excluded.participants_json,
              topic_tags_json=excluded.topic_tags_json,
              repo=excluded.repo,
              state=excluded.state,
              ball=excluded.ball,
              priority=excluded.priority,
              last_event_at=excluded.last_event_at,
              last_event_ref=excluded.last_event_ref,
              last_event_direction=excluded.last_event_direction,
              counterpart=excluded.counterpart,
              next_action=excluded.next_action,
              evidence=excluded.evidence,
              reason_codes_json=excluded.reason_codes_json,
              confidence=excluded.confidence,
              adapter_meta_json=excluded.adapter_meta_json,
              updated_at=excluded.updated_at,
              row_version=lines.row_version + 1
            """,
            (
                obs.line_id,
                obs.domain,
                obs.channel,
                obs.source,
                obs.account,
                str(obs.adapter_meta.get("gmail_thread_id", "")),
                obs.title,
                json.dumps(list(obs.participants), ensure_ascii=False),
                json.dumps(list(obs.topic_tags), ensure_ascii=False),
                obs.repo,
                obs.state,
                obs.ball,
                obs.priority,
                isoformat(obs.last_event_at),
                obs.last_event_ref,
                obs.last_event_direction,
                obs.counterpart,
                obs.next_action,
                obs.evidence,
                json.dumps(list(obs.reason_codes), ensure_ascii=False),
                obs.confidence,
                json.dumps(obs.adapter_meta, ensure_ascii=False),
                now,
            ),
        )
        for event in obs.events:
            conn.execute(
                """
                INSERT INTO line_events (
                  line_id, event_id, ts, direction, actor, ref, summary, raw_meta_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(line_id, event_id) DO UPDATE SET
                  ts=excluded.ts,
                  direction=excluded.direction,
                  actor=excluded.actor,
                  ref=excluded.ref,
                  summary=excluded.summary,
                  raw_meta_json=excluded.raw_meta_json
                """,
                (
                    obs.line_id,
                    event.event_id,
                    isoformat(event.ts),
                    event.direction,
                    event.actor,
                    event.ref,
                    event.summary,
                    json.dumps(event.raw_meta, ensure_ascii=False),
                ),
            )
        conn.execute(
            "INSERT INTO events (created_at, kind, thread_key, payload_json) VALUES (?, ?, ?, ?)",
            (
                now,
                "judgment",
                obs.line_id,
                json.dumps(
                    {
                        "channel": obs.channel,
                        "state": obs.state,
                        "ball": obs.ball,
                        "reason_codes": list(obs.reason_codes),
                        "confidence": obs.confidence,
                    }
                ),
            ),
        )

    def current_row_version(self, line_id: str) -> int | None:
        """Return the internal CAS version for ``line_id``, or None if absent."""
        self.init()
        with self.connection() as conn:
            row = conn.execute(
                "SELECT row_version FROM lines WHERE line_id = ?", (line_id,)
            ).fetchone()
        return int(row["row_version"]) if row is not None else None

    def read_line_with_version(self, line_id: str) -> tuple[dict[str, Any], int] | None:
        """Read a line's projection and CAS version from ONE row snapshot.

        Pairing the payload and the version in a single SELECT is what makes the
        compare-and-swap sound: if they came from two separate reads, a writer
        committing between them could be silently reverted while the version
        check still 'passed'. Returns None if the line does not exist."""
        self.init()
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM lines WHERE line_id = ?", (line_id,)
            ).fetchone()
        if row is None:
            return None
        return self._line_row_to_dict(row), int(row["row_version"])

    def iter_lead_rows(self, *, limit: int = 100000) -> list[sqlite3.Row]:
        """Return RAW lead rows (channel='lead') without decoding JSON columns.

        The caller decodes each row inside its own isolation boundary so that a
        single corrupt JSON column counts as one skipped row instead of raising
        mid-iteration and bricking the whole queue. A genuine database error
        here still propagates."""
        self.init()
        with self.connection() as conn:
            return conn.execute(
                "SELECT * FROM lines WHERE channel = 'lead' LIMIT ?", (limit,)
            ).fetchall()

    def apply_lead_update(
        self,
        obs: LineObservation,
        *,
        expected_version: int | None,
        now: str | None = None,
    ) -> None:
        """Compare-and-swap write of one lead observation.

        Acquires an immediate write lock so concurrent writers serialize, then
        verifies the row's state still matches what the caller read:

        - ``expected_version`` is an int: the row must exist at that exact
          version (an update). A moved version or a vanished row is a conflict.
        - ``expected_version`` is None: the row must NOT exist (a fresh insert,
          used by seed reconcile). If it appeared, another writer created it
          first and this is a conflict.

        Either mismatch is refused with ``LeadWriteConflict`` rather than
        clobbering. A lock-acquisition timeout becomes ``LeadWriteBusy``."""
        self.init()
        now = now or iso_now()
        conn = self.connect()
        conn.isolation_level = None  # take manual control of the transaction
        try:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if _is_busy_error(exc):
                    raise LeadWriteBusy(obs.line_id) from exc
                raise
            row = conn.execute(
                "SELECT row_version FROM lines WHERE line_id = ?", (obs.line_id,)
            ).fetchone()
            if expected_version is None:
                if row is not None:
                    conn.execute("ROLLBACK")
                    raise LeadWriteConflict(obs.line_id)
            else:
                if row is None:
                    conn.execute("ROLLBACK")
                    raise LeadWriteConflict(obs.line_id)
                if int(row["row_version"]) != expected_version:
                    conn.execute("ROLLBACK")
                    raise LeadWriteConflict(obs.line_id)
            self._write_observation(conn, obs, now)
            conn.execute("COMMIT")
        finally:
            conn.close()

    def messages_for_thread(self, thread_key: str) -> list[Message]:
        self.init()
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE thread_key = ? ORDER BY date_utc, message_id",
                (thread_key,),
            ).fetchall()
            attachments_by_message = self._attachments_for_rows(conn, rows)
        messages: list[Message] = []
        for row in rows:
            messages.append(
                Message(
                    account=row["account"],
                    id=row["message_id"],
                    thread_id=row["gmail_thread_id"],
                    subject=row["subject"],
                    from_raw=row["from_raw"],
                    to_raw=row["to_raw"],
                    cc_raw=row["cc_raw"],
                    date=parse_date(row["date_utc"]),
                    labels=tuple(json.loads(row["labels_json"] or "[]")),
                    snippet=row["snippet"],
                    body_snippet=row["body_snippet"],
                    attachments=tuple(attachments_by_message[(row["account"], row["message_id"])]),
                )
            )
        return messages

    def list_threads(
        self,
        *,
        ball: str | None = None,
        state: str | None = None,
        channel: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        self.init()
        clauses: list[str] = []
        params: list[Any] = []
        if ball:
            clauses.append("ball = ?")
            params.append(ball)
        if state:
            clauses.append("state = ?")
            params.append(state)
        if channel:
            clauses.append("channel = ?")
            params.append(channel)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        query = f"""
            SELECT * FROM lines
            {where}
            ORDER BY
              CASE priority WHEN 'P1' THEN 0 WHEN 'P2' THEN 1 ELSE 2 END,
              COALESCE(last_event_at, '') DESC
            LIMIT ?
        """
        params.append(limit)
        with self.connection() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._line_row_to_dict(row) for row in rows]

    def show_thread(self, line_id: str) -> dict[str, Any]:
        self.init()
        with self.connection() as conn:
            state = conn.execute("SELECT * FROM lines WHERE line_id = ?", (line_id,)).fetchone()
        if state is None and self._has_email_messages(line_id):
            self.recompute_thread(line_id)
            with self.connection() as conn:
                state = conn.execute("SELECT * FROM lines WHERE line_id = ?", (line_id,)).fetchone()
        if state is None:
            raise ValueError(f"Line not found: {line_id}")
        line = self._line_row_to_dict(state)
        result: dict[str, Any] = {"thread": line, "line": line}
        if line["channel"] == "email":
            result["messages"] = self._email_messages_payload(line_id)
        result["events"] = self._line_events_payload(line_id)
        return result

    def _has_email_messages(self, thread_key: str) -> bool:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM messages WHERE thread_key = ? LIMIT 1", (thread_key,)
            ).fetchone()
        return row is not None

    def _email_messages_payload(self, thread_key: str) -> list[dict[str, Any]]:
        messages = self.messages_for_thread(thread_key)
        return [
            {
                "account": message.account,
                "message_id": message.id,
                "date": isoformat(message.date),
                "from": message.from_raw,
                "to": message.to_raw,
                "subject": message.subject,
                "snippet": message.snippet,
                "body_snippet": message.body_snippet,
                "attachments": [
                    {
                        "attachment_id": item.attachment_id,
                        "filename": item.filename,
                        "mime_type": item.mime_type,
                        "size": item.size,
                        "is_image": item.is_image,
                    }
                    for item in message.attachments
                ],
            }
            for message in messages
        ]

    def _line_events_payload(self, line_id: str) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM line_events WHERE line_id = ? ORDER BY COALESCE(ts, ''), event_id",
                (line_id,),
            ).fetchall()
        return [
            {
                "event_id": row["event_id"],
                "ts": row["ts"],
                "direction": row["direction"],
                "actor": row["actor"],
                "ref": row["ref"],
                "summary": row["summary"],
            }
            for row in rows
        ]

    def record_draft(
        self,
        *,
        thread_key: str,
        account: str,
        gmail_draft_id: str | None,
        to_raw: str,
        subject: str,
        body_preview: str,
    ) -> None:
        self.init()
        now = iso_now()
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO drafts (
                  created_at, thread_key, account, gmail_draft_id, to_raw, subject, body_preview
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (now, thread_key, account, gmail_draft_id, to_raw, subject, body_preview),
            )
            conn.execute(
                "INSERT INTO events (created_at, kind, thread_key, payload_json) VALUES (?, ?, ?, ?)",
                (
                    now,
                    "draft",
                    thread_key,
                    json.dumps({"gmail_draft_id": gmail_draft_id, "to": to_raw, "subject": subject}),
                ),
            )
            conn.commit()

    def health(self) -> dict[str, Any]:
        self.init()
        with self.connection() as conn:
            schema_version = conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            message_count = conn.execute("SELECT COUNT(*) AS count FROM messages").fetchone()["count"]
            line_count = conn.execute("SELECT COUNT(*) AS count FROM lines").fetchone()["count"]
            waiting_on_me = conn.execute(
                "SELECT COUNT(*) AS count FROM lines WHERE ball = 'me'"
            ).fetchone()["count"]
            waiting_on_them = conn.execute(
                "SELECT COUNT(*) AS count FROM lines WHERE ball = 'them'"
            ).fetchone()["count"]
            latest_message = conn.execute("SELECT MAX(last_event_at) AS latest FROM lines").fetchone()["latest"]
        return {
            "status": "ok",
            "domain": self.domain,
            "schema_version": int(schema_version["value"]) if schema_version else SCHEMA_VERSION,
            "db_path": str(self.db_path),
            "report_dir": str(self.report_dir),
            "message_count": message_count,
            "thread_count": line_count,
            "line_count": line_count,
            "waiting_on_me": waiting_on_me,
            "waiting_on_them": waiting_on_them,
            "latest_message_at": latest_message,
            "generated_at": iso_now(),
        }

    def write_reports(self) -> None:
        self.init()
        self.report_dir.mkdir(parents=True, exist_ok=True)
        me = self.list_threads(ball="me", limit=200)
        them = self.list_threads(ball="them", limit=200)
        health = self.health()
        _write_text(self.report_dir / "waiting-on-me.md", _markdown_report("Waiting On Me", me))
        _write_text(self.report_dir / "waiting-on-them.md", _markdown_report("Waiting On Them", them))
        _write_text(self.report_dir / "waiting-on-health.json", json.dumps(health, indent=2) + "\n")

    def export(self, *, format_name: str, output: Path | None = None) -> Path:
        self.init()
        self.paths.export_dir.mkdir(parents=True, exist_ok=True)
        fmt = format_name.lower()
        if fmt == "sqlite":
            destination = output or self.paths.export_dir / "waiting-on.sqlite"
            shutil.copy2(self.db_path, destination)
            return destination
        if fmt == "jsonl":
            destination = output or self.paths.export_dir / "waiting-on.jsonl"
            self._export_jsonl(destination)
            return destination
        if fmt == "parquet":
            return self._export_parquet(output)
        raise ValueError(f"Unsupported export format: {format_name}")

    def reset(self, *, include_reports: bool = True, include_exports: bool = False) -> dict[str, Any]:
        removed: list[str] = []
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self.db_path) + suffix)
            if path.exists():
                path.unlink()
                removed.append(str(path))
        if include_reports and self.report_dir.exists():
            for path in self.report_dir.glob("*"):
                if path.is_file():
                    path.unlink()
                    removed.append(str(path))
        if include_exports and self.paths.export_dir.exists():
            for path in self.paths.export_dir.glob("*"):
                if path.is_file():
                    path.unlink()
                    removed.append(str(path))
        return {"removed": removed, "database": str(self.db_path)}

    def _attachments_for_rows(self, conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> dict[tuple[str, str], list[Any]]:
        from .models import AttachmentMetadata

        lookup: dict[tuple[str, str], list[Any]] = defaultdict(list)
        for row in rows:
            attachment_rows = conn.execute(
                """
                SELECT * FROM attachments
                WHERE account = ? AND message_id = ?
                ORDER BY filename, attachment_id
                """,
                (row["account"], row["message_id"]),
            ).fetchall()
            for attachment in attachment_rows:
                lookup[(row["account"], row["message_id"])].append(
                    AttachmentMetadata(
                        attachment_id=attachment["attachment_id"],
                        filename=attachment["filename"],
                        mime_type=attachment["mime_type"],
                        size=attachment["size"],
                    )
                )
        return lookup

    def _line_row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "line_id": row["line_id"],
            "domain": row["domain"],
            "channel": row["channel"],
            "source": row["source"],
            "account": row["account"],
            "gmail_thread_id": row["gmail_thread_id"],
            "subject": row["title"],
            "title": row["title"],
            "participants": json.loads(row["participants_json"] or "[]"),
            "topic_tags": json.loads(row["topic_tags_json"] or "[]"),
            "repo": row["repo"],
            "state": row["state"],
            "ball": row["ball"],
            "priority": row["priority"],
            "last_event_at": row["last_event_at"],
            "last_message_at": row["last_event_at"],
            "last_event_ref": row["last_event_ref"],
            "last_event_direction": row["last_event_direction"],
            "last_message_direction": row["last_event_direction"],
            "counterpart": row["counterpart"],
            "next_action": row["next_action"],
            "evidence": row["evidence"],
            "reason_codes": json.loads(row["reason_codes_json"] or "[]"),
            "confidence": row["confidence"],
            "adapter_meta": json.loads(row["adapter_meta_json"] or "{}"),
            "updated_at": row["updated_at"],
        }

    def _export_jsonl(self, destination: Path) -> None:
        with self.connection() as conn, destination.open("w", encoding="utf-8") as handle:
            for table in ("lines", "line_events", "messages", "attachments", "drafts", "events"):
                try:
                    rows = conn.execute(f"SELECT * FROM {table}").fetchall()
                except sqlite3.Error:
                    continue
                for row in rows:
                    payload = dict(row)
                    payload["_table"] = table
                    handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
        try:
            destination.chmod(0o600)
        except PermissionError:
            pass

    def _export_parquet(self, output: Path | None) -> Path:
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError as exc:
            raise RuntimeError("Parquet export requires optional dependency: pip install 'waiting-on[parquet]'") from exc

        destination = output or self.paths.export_dir / "lines.parquet"
        with self.connection() as conn:
            rows = [dict(row) for row in conn.execute("SELECT * FROM lines").fetchall()]
        pq.write_table(pa.Table.from_pylist(rows), destination)
        return destination


def source_label(source: str | None, account: str) -> str:
    if source and source.startswith("fixture:"):
        return source
    return f"gmail:{account}" if account else "gmail"


def _direction_for(message: Message, identities: set[str]) -> str:
    sender = message.from_email
    if sender and sender in {item.lower() for item in identities}:
        return "outbound"
    return "inbound"


def _markdown_report(title: str, rows: list[dict[str, Any]]) -> str:
    lines = [f"# {title}", "", f"Generated: {iso_now()}", ""]
    if not rows:
        lines.append("_No threads._")
        lines.append("")
        return "\n".join(lines)
    for row in rows:
        lines.append(f"## {row['priority']} {row['title']}")
        lines.append("")
        lines.append(f"- Line: `{row['line_id']}` ({row['channel']})")
        lines.append(f"- Counterpart: {row['counterpart'] or 'unknown'}")
        lines.append(f"- Last event: {row['last_event_at'] or 'unknown'} ({row['last_event_direction']})")
        lines.append(f"- Evidence: {row['evidence']}")
        lines.append("")
    return "\n".join(lines)


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    message = str(exc).lower()
    return "locked" in message or "busy" in message


def _write_text(path: Path, content: str) -> None:
    # A unique temp file per writer (mkstemp), not a shared ``<name>.tmp`` path:
    # two concurrent report refreshes writing the same file must not stomp each
    # other's temp and leave a truncated or missing report behind.
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        tmp_path.replace(path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    try:
        path.chmod(0o600)
    except PermissionError:
        pass
