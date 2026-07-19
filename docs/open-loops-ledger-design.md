# waiting-on → Open-Loops Ledger - design doc & phased plan

> Written 2026-07-07 as a clean design session sign-off artifact. **No implementation begins until this is agreed.**

## 0. Decisions locked from the interview

| Question | Decision | Rationale |
|---|---|---|
| First non-email channel | **Agent threads** (Claude Code + Codex sessions) | Novel value + sharpest test of the "ball" abstraction; forces the proceed/abandon call fast. |
| Daily human surface | **CLI/JSON canonical; cmux pane as primary renderer** | One source of truth; every surface (pane, digest, HTML) is a thin renderer over `waiting-on loops --json`. Ship CLI now, cmux pane next. |
| Tenant walls | **Separate SQLite DB per domain** | Application-enforced allow-list; a session's profile names the domains it may open, and the `Ledger` facade refuses any domain outside it. Cross-domain view = explicit permissioned join. |
| Ambition | **Commit to the platform's bones; keep adapters minimal** | Schema + adapter contract + tenant walls now (Fable, anti-debt). Only email + agent-threads adapters. Abandon option lives at the adapter level, not the platform. |

## 1. Thesis (what we are and are not building)

**Building:** a channel-agnostic, local-first **open-loops ledger** - durable, queryable
memory of every unresolved line of communication and who holds the ball, scoped by
domain. waiting-on's kernel ("who has the ball") is already channel-agnostic; only
ingestion is Gmail-shaped. We generalize `thread → line` and add source adapters.

**Not building:** a live-activity feed (cmux owns that), a prioritization engine
(ea-triage owns that), a search tool (claude-grep owns that), or Gmail auth/sending
(gmail-multi owns that). **Adapters observe; the ledger remembers; existing tools act.**

**The wedge that keeps it distinct from cmux:** cmux shows *live* sessions;
waiting-on surfaces *stale, blocked, and forgotten* loops. Complementary, not duplicative.

## 2. Core schema (the stable bones)

Each domain DB carries the same schema. `schema_version` bumps 1 → 2.

```
lines(                          -- generalizes thread_states; the universal unit
  line_id       TEXT PRIMARY KEY,  -- namespaced stable id, see §2.1
  domain        TEXT NOT NULL,     -- acme|clients|work|personal (redundant w/ DB, explicit for export/merge)
  channel       TEXT NOT NULL,     -- email|agent|imessage|gchat|...
  source        TEXT NOT NULL,     -- finer: gmail:clients@…, codex, claude, claude-acme
  title         TEXT,              -- subject / session label / chat name
  participants_json TEXT DEFAULT '[]',
  topic_tags_json   TEXT DEFAULT '[]',
  repo          TEXT,              -- nullable; agent/code lines
  state         TEXT NOT NULL,     -- waiting_on_me|waiting_on_them|resolved|ignored|no_action
  ball          TEXT NOT NULL,     -- me|them|none
  priority      TEXT NOT NULL,
  last_event_at TEXT,
  last_event_ref TEXT,             -- stable pointer, see §2.1
  last_event_direction TEXT,
  counterpart   TEXT DEFAULT '',
  next_action   TEXT,              -- nullable; filled by baseline rules or optional enrichment
  evidence      TEXT DEFAULT '',
  reason_codes_json TEXT DEFAULT '[]',
  confidence    REAL DEFAULT 0,
  adapter_meta_json TEXT DEFAULT '{}',  -- EXTENSIBILITY SEAM: channel-specific extras live here, never in core columns
  updated_at    TEXT NOT NULL
);

line_events(                    -- generalizes messages; append-only observation log
  line_id   TEXT NOT NULL,
  event_id  TEXT NOT NULL,      -- stable per-line
  ts        TEXT NOT NULL,
  direction TEXT,               -- inbound|outbound|internal
  actor     TEXT,               -- normalized identity or agent/tool name
  ref       TEXT,               -- stable pointer (msg/turn id)
  summary   TEXT DEFAULT '',
  raw_meta_json TEXT DEFAULT '{}',
  PRIMARY KEY (line_id, event_id)
);
```

**Anti-debt rule:** the core `lines` columns are channel-agnostic and frozen; anything
channel-specific goes in `adapter_meta_json`. Adding a channel never alters core schema.

Email keeps its existing `messages`/`attachments` tables as **adapter-private raw storage**;
`thread_states` is folded into `lines` (migration). Existing email judge logic is reused,
now writing a `line` projection instead of a `thread_state` row.

### 2.1 Stable ID / ref convention (adopt ACME's `msg:...` style ledger-wide)

- `line_id`: email keeps `<account>:<gmail_thread_id>` for continuity (collision-free,
  contains `@`, preserves the old thread_key and existing tests); other channels
  namespace with a channel prefix - `agent:codex:<session_id>` ·
  `agent:claude:<session_id>` · `imsg:<thread_guid>` · `gchat:<space_id>`.
  `channel`/`domain`/`source` are always explicit columns regardless.
- `last_event_ref` / event `ref`: `msg:gmail:<id>` · `msg:imessage:th_…/m_…` ·
  `turn:codex:<session>/<n>` · `turn:claude:<session>/<n>`

  IMPLEMENTED NOTE: `account` and `gmail_thread_id` are kept as nullable identity
  columns on `lines` (non-email adapters leave them empty). Genuinely
  channel-specific data lives in `adapter_meta_json`.

## 3. Adapter contract (independently runnable, fail-soft)

```
class Adapter(Protocol):
    name: str          # e.g. "email", "agent-threads"
    channel: str       # e.g. "email", "agent"
    def collect(self, *, domain, since, config) -> Iterable[LineObservation]
```

- `LineObservation` = a normalized line + its new events. **Adapters never touch the DB.**
- The ledger core takes observations → upserts events → recomputes state via a
  **per-channel judge** (rules registry keyed by `channel`). Email reuses today's
  `judge_thread`; agent-threads gets its own deterministic judge (§5).
- **Determinism first:** baseline judges are pure rules (zero-LLM). Any LLM enrichment
  is a separate, explicitly-invoked batch pass - never in the refresh hot path
  (MODEL_ROUTING pattern: shell to Codex headless, artifact files, never scrollback).
- **Fail-soft, with one exception:** the deterministic file-based adapters
  (agent-threads, voice, manual leads) degrade to empty results when their source is
  absent - they yield nothing rather than raising. The email path is the exception: it
  shells out to an external Gmail MCP server, and a failure of that subprocess surfaces
  as a `GmailMcpError` rather than being swallowed. `refresh` returns per-adapter status
  so a degraded channel is visible.

## 4. Tenant walls (separate DB per domain)

- Path: `~/.local/state/waiting-on/domains/<domain>.sqlite`, each `chmod 0600`.
- **Config declares domains and a per-profile allow-list** of which domains a session may
  open. Resolution order: `WAITING_ON_PROFILE` env → config default. A `~/.claude-acme`
  session resolves to a profile allowing `{acme, personal}`; a Clients-ops context to
  `{clients}`. Unknown/unmapped → **fail closed** (no access).
- The unified "across everything" view is an **explicit permissioned join**: the reader
  opens each *allowed* domain DB read-only and merges. A domain not in the allow-list
  contributes nothing - the wall is enforced in application code by the allow-list, not by an OS-level sandbox.
- Adapters are configured per domain: which email accounts, which agent-session roots and
  repo paths map to which domain (e.g. `~/.claude-acme/projects` → acme; a Clients repo
  cwd → clients).
- **Guarantee:** an ACME session is refused when it reaches for `clients.sqlite` - satisfies the
  first-class requirement that Clients client threads never surface in ACME sessions.

## 5. Agent-threads adapter (the make-or-break test)

**Sources:** `~/.claude/projects/**/*.jsonl`, `~/.claude-acme/projects/**/*.jsonl`,
`~/.codex*/sessions/**`. **Domain mapping** by root + project/repo path (config table).

**Deterministic ball heuristic (zero-LLM):** parse the tail of the transcript.
- Last turn is an assistant message ending in a question / awaiting user input / awaiting
  tool-permission, with no later user turn, **and** session idle > threshold (default 2h)
  → `waiting_on_me` (agent blocked on you, and you've moved on).
- Last turn is a user message or an unconsumed pending tool result → `waiting_on_them`
  (agent's move; if very recent, filtered to `no_action` - that's a *live* session, cmux's job).
- Session-end / `/clear` / explicit close marker → `resolved` / `ignored`.

**High-signal filter (the wedge):** surface only `waiting_on_me` lines that are *stale and
not the currently-active session*. This is the smaller, higher-value set - "blocked and
forgotten," not "every unfinished session."

**Optional enrichment (deferred, LLM, batch):** upgrade `next_action` and disambiguate
paused-vs-abandoned via Codex headless. Never in the hot path.

**Abandon instrumentation:** Phase 2 exit gate measures, over surfaced agent `waiting_on_me`
lines, the fraction that were *genuinely forgotten* vs noise. Noise-dominated → cut the
adapter (isolated deletion), keep the platform for email, defer other channels.

## 6. Human surfaces (all thin renderers over one JSON)

Canonical: `waiting-on loops [--ball me] [--domain …] [--json]` → ranked cross-(allowed-)domain
open loops + JSON export. Then:
- **cmux pane (primary, Phase 3):** a small command cmux runs on an interval that
  pretty-prints `waiting-on loops --json`. Thin.
- **Digest section (later):** the sweep reads the same JSON.
- **Local HTML (later):** renders the same JSON.

## 7. Failure modes (explicit)

| Failure | Behavior |
|---|---|
| Adapter raises | Caught; `degraded` status in refresh result; other adapters proceed. |
| Source schema drift (Gmail scopes, iMessage DB, Codex format) | Isolated to one adapter; core schema untouched via `adapter_meta_json`. |
| Stale/expired token | Adapter reports `degraded`, ledger keeps last-known lines. |
| iMessage FDA gate | Adapter reports `unavailable`; not an error. |
| Domain misconfig / unknown profile | **Fail closed** - no DB access, empty result, logged. |
| Two sessions writing same domain DB | WAL mode (already on); adapters are collect-only, writes serialized by core. |

## 8. Phased plan (every phase ships a usable "waiting on me")

- **Phase 0 - this doc. Sign-off. No code.** ✅ DONE.
- **Phase 1 - Ledger generalization + email on new schema.** ✅ SHIPPED (commit bcbab95).
  `lines`/`line_events`; email projects into `lines` via the existing judge;
  per-domain DBs + fail-closed profile walls; `waiting-on loops` + `--json`; config for
  domains/profiles/account mapping. 19 tests incl. wall isolation.
- **Phase 2 - Agent-threads adapter (the test).** ✅ SHIPPED (commit 988d9df).
  Deterministic Claude + Codex collector, stale-blocked heuristic, automation/headless
  filter, domain mapping via `agent_roots`. **Exit gate → KEEP, tuned** (see §9).
- **Phase 3 - cmux pane renderer.** ✅ SHIPPED (commit 84e0e0b). `waiting-on pane`
  renders the merged loops view; email + agent in one walled surface.
- **Phase 4 (deferred, contract-proven) - iMessage adapter** (reuse ACME sync), then
  GChat / workspace when API access exists; optional LLM enrichment pass. Mechanical now
  that the contract is proven by the agent adapter.

## 9. Abandon check + Phase 2 exit-gate result (empirical)

We did **not** abandon. The platform bones were cheap to get right and the gap (durable
cross-channel open-loops memory) is real and served by nothing else.

**Exit-gate signal (representative sweep over a large session corpus):** the raw heuristic
surfaced a mid-teens percentage of sessions as `waiting_on_me`, but skewed by tool: the
Claude transcripts over-fired badly (rhetorical "want me to X?" and, especially,
**automated/headless pipeline sessions**), while the Codex transcripts were conservative. On
a smaller focused profile the raw pass surfaced roughly one line in five, most of them
automated pipeline runs rather than real loops.

**Verdict: KEEP, tuned.** We added an automation/headless-preamble filter, which dropped that
focused profile to a single survivor: a genuine forgotten loop (an unanswered "set up my
email" thread). The adapter is isolated and fail-soft, so this remains a per-adapter decision: if future signal
audits show it degrading, one module is deleted without touching the platform. Further
tuning levers if noise returns: require the ask to be the last sentence, exclude soft-offers
("should I…"), raise `idle_hours`, or add the optional LLM enrichment pass (Phase 4).
