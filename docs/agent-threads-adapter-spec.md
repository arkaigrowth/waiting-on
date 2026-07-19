# Phase 2 spec - agent-threads adapter

Build `src/waiting-on/adapters/agent_threads.py` implementing the frozen contract
in `src/waiting-on/adapters/base.py`. This is a deterministic, zero-LLM collector.

## Purpose

Surface **stale, blocked, forgotten** agent sessions as open loops - NOT every
unfinished session. cmux already shows *live* sessions; this adapter's value is the
session where the agent stopped waiting on the human and the human moved on.

## Sources

- Claude Code transcripts: `<root>/**/*.jsonl` where roots come from the domain's
  `agent_roots` (e.g. `~/.claude/projects`, `~/.claude-acme/projects`).
- Codex sessions: `~/.codex*/sessions/**` (inspect the real format on disk to learn
  the shape; support it if feasible, else emit nothing and note it - fail soft).

Read ONLY under the provided roots. Never read outside them (tenant boundary).

## Interface

```python
class AgentThreadsAdapter:
    name = "agent-threads"
    channel = "agent"
    def __init__(self, roots: list[Path], *, now: datetime, idle_hours: float = 2.0): ...
    def collect(self, *, domain, since, config) -> Iterable[LineObservation]: ...
```

The ledger resolves `agent_roots` for the domain and constructs the adapter with them,
plus `now` (inject the clock - do NOT call datetime.now() inside; take it as a param so
tests are deterministic). Emit `LineObservation` with `channel="agent"`,
`source` in {`claude`,`claude-acme`,`codex`} (derive from the root),
`line_id = f"agent:{source_tool}:{session_id}"`, `repo` = the project cwd/repo if
derivable, `domain` = the passed domain.

## Deterministic ball heuristic (tail of transcript)

Parse the last few events of each session:

- Last turn is an **assistant** message that ends awaiting user input - a trailing
  question, an explicit "let me know / which do you want", or an unanswered
  tool-permission / plan-approval prompt - AND there is no later user turn AND the
  session is idle (now - last_event_at > idle_hours) →
  **state=`waiting_on_me`, ball=`me`**. This is the money case.
- Last turn is a **user** message, or a pending tool call the assistant has not yet
  resolved → the agent's move. If idle < idle_hours treat as **`no_action`** (live,
  cmux's job); if very idle, still `no_action` (agent crashed/abandoned, not a human
  loop) with a reason code so we can measure.
- Session shows an explicit end / `/clear` / summary-and-stop → **`resolved`** or
  **`ignored`**.
- Empty/unparseable → skip (fail soft), do not raise for one bad file.

Set `priority` P2 for `waiting_on_me`, else P3. Fill `evidence` with a short cleaned
snippet of the last assistant turn, `reason_codes` describing why, `confidence` ~0.6.
`last_event_ref = f"turn:{source_tool}:{session_id}/{n}"`.

## High-signal filter

Only emit `waiting_on_me` lines that are stale (idle > idle_hours) and NOT the
currently-active session (best-effort: the most-recently-modified transcript under a
root within the idle window is "live" - skip it). Emit resolved/ignored/no_action too
but the ledger/loops view will foreground `waiting_on_me`.

## Tests (required, against committed fixtures)

Create `tests/fixtures/agent_sessions/` with synthetic `.jsonl` transcripts modeled on
the real Claude Code format (peek at a real one to get field names right, then write
small synthetic ones - do NOT commit real transcripts, they may contain private data):
- `waiting_stale.jsonl` - assistant asked a question, idle 5h → waiting_on_me
- `live_recent.jsonl` - assistant asked a question, idle 3min → no_action (live)
- `resolved.jsonl` - ends with a done/summary → resolved
- `user_last.jsonl` - user spoke last → no_action

Write `tests/test_agent_threads.py` driving the adapter with an injected `now` so the
idle math is deterministic. Assert the four classifications. Keep zero network, zero LLM.

## Constraints

- Deterministic, zero-LLM, no network. Inject the clock.
- Fail soft per file: one malformed transcript must not kill the collection.
- Do not import the ledger/storage; depend only on `adapters/base.py` + stdlib.
- Match the repo style (from __future__ import annotations, dataclasses, type hints,
  no marketing comments).
- Report a short signal-quality note: of sessions scanned, how many classified
  waiting_on_me, so we can run the Phase 2 exit gate.
