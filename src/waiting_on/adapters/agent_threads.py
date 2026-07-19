"""Agent-threads adapter for the open-loops ledger.

Deterministic, zero-LLM, zero-network collector over local agent-session
transcripts (Claude Code and Codex). It surfaces the smaller, higher-value set
of *stale, blocked, forgotten* sessions -- the ones where the agent stopped
waiting on the human and the human moved on -- as ``waiting_on_me`` lines. Live
and recently-active sessions are cmux's job and stay ``no_action``.

The judgment is a tail heuristic over the last events of each transcript. The
clock is injected (``now``) so the idle math is deterministic under test; this
module never calls ``datetime.now()``.

Depends only on ``adapters/base.py`` and the standard library.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .base import LineEventObs, LineObservation

# Non-turn Claude event types we never treat as conversation turns.
_CLAUDE_TURN_TYPES = {"user", "assistant"}

# Claude tools that represent an explicit request for the human's approval.
_APPROVAL_TOOLS = {"exitplanmode", "exit_plan_mode"}

# A trailing assistant utterance that closes the loop (task done / summary).
_CLOSER_RE = re.compile(
    r"\b(all done|all set|task complete(?:d)?|completed|finished|"
    r"i(?:'ve| have) (?:committed|finished|completed|implemented|shipped)|"
    r"here(?:'s| is) (?:a|the) summary|to summarize|summary:|"
    r"no further action|is there anything else|"
    r"let me know if you need anything(?: else)?)\b",
    re.IGNORECASE,
)

# An opening human turn that marks an automated/headless run (a pipeline sub-step,
# a review step, a scripted digest) rather than an interactive session a human is
# waiting on. Conservative on purpose: it only fires on explicit automation
# preambles, never on a normal "Hey, can you ..." prompt.
_AUTOMATION_PREAMBLE_RE = re.compile(
    r"^\s*you are (?:the|a|an)\b.{0,120}?\b("
    r"automated|transcript review step|review step|"
    r"pipeline|headless|sub-?step|scheduled|digest|"
    r"summariz(?:e|ation) step|classification step)\b",
    re.IGNORECASE | re.DOTALL,
)

# A trailing assistant utterance that awaits the human's input.
_ASK_RE = re.compile(
    r"(\?|"
    r"let me know (?:which|whether|how|what|if you)|"
    r"which (?:option|one|approach|do you|would you)|"
    r"would you like|do you want|should i\b|shall i\b|want me to|"
    r"please (?:confirm|clarify|choose|decide|let me know|review|approve)|"
    r"waiting for your|awaiting your|your call|"
    r"which do you (?:want|prefer))",
    re.IGNORECASE,
)


def _clean(text: str, *, limit: int = 500) -> str:
    """Collapse whitespace and truncate; no source content leaks unbounded."""
    collapsed = re.sub(r"\s+", " ", text or "").strip()
    if len(collapsed) > limit:
        return collapsed[: limit - 1].rstrip() + "…"
    return collapsed


def _parse_ts(value: Any) -> datetime | None:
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
class _Turn:
    """One normalized conversation turn extracted from a transcript."""

    idx: int
    role: str            # "user" | "assistant"
    ts: datetime | None
    text: str = ""
    kind: str = "text"   # "text" | "tool_use" | "tool_result" | "thinking"
    tool_name: str = ""


@dataclass
class _Session:
    """A parsed transcript ready for classification."""

    session_id: str
    source_tool: str
    repo: str | None
    title: str
    turns: list[_Turn]
    last_event_at: datetime | None
    branch: str = ""
    model: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class AgentThreadsAdapter:
    """Collect open loops from local agent-session transcripts.

    ``roots`` are the session directories authorized for a domain (the ledger
    resolves them via the domain's ``agent_roots`` config). The adapter reads
    only under these roots -- the tenant boundary is enforced here.
    """

    name = "agent-threads"
    channel = "agent"

    def __init__(
        self,
        roots: list[Path],
        *,
        now: datetime,
        idle_hours: float = 2.0,
        max_age_days: float = 14.0,
    ) -> None:
        self.roots = [Path(root) for root in roots]
        self.now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        self.idle_hours = float(idle_hours)
        # A forgotten loop must be recent enough to still be actionable. Sessions
        # idle longer than this are abandoned, not waiting -- they never surface
        # as waiting_on_me. 0 disables the ceiling.
        self.max_age_days = float(max_age_days)

    # -- public contract ---------------------------------------------------

    def collect(
        self,
        *,
        domain: str,
        since: datetime | None = None,
        config: Any = None,
    ) -> Iterable[LineObservation]:
        since = self._as_aware(since)
        sessions: list[_Session] = []
        for root, source_tool in self._resolved_roots():
            for path in self._session_files(root):
                parsed = self._parse_file(path, source_tool)
                if parsed is not None and parsed.turns:
                    sessions.append(parsed)

        live_ids = self._live_session_ids(sessions)

        for session in sessions:
            observation = self._judge(
                session,
                domain=domain,
                since=since,
                is_live=session.session_id in live_ids,
            )
            if observation is not None:
                yield observation

    # -- root / file discovery --------------------------------------------

    def _resolved_roots(self) -> list[tuple[Path, str]]:
        return [(root, self._source_for_root(root)) for root in self.roots]

    @staticmethod
    def _source_for_root(root: Path) -> str:
        text = str(root).lower()
        if "codex" in text:
            return "codex"
        # An alternate Claude config profile lives under ``~/.claude-<label>/``
        # (a second CLAUDE_CONFIG_DIR). Derive the label from the path so any
        # profile name is supported without a hardcoded special case.
        marker = ".claude-"
        idx = text.find(marker)
        if idx != -1:
            label = text[idx + len(marker):].split("/", 1)[0].split(".", 1)[0]
            if label:
                return f"claude-{label}"
        return "claude"

    @staticmethod
    def _session_files(root: Path) -> list[Path]:
        if not root.exists() or not root.is_dir():
            return []
        try:
            return sorted(root.glob("**/*.jsonl"))
        except OSError:
            return []

    # -- parsing (fail soft per file) -------------------------------------

    def _parse_file(self, path: Path, source_tool: str) -> _Session | None:
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        events: list[dict[str, Any]] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except (ValueError, TypeError):
                continue  # one bad line never kills the file
            if isinstance(obj, dict):
                events.append(obj)
        if not events:
            return None
        try:
            if source_tool == "codex":
                return self._parse_codex(path, events, source_tool)
            return self._parse_claude(path, events, source_tool)
        except Exception:  # noqa: BLE001  -- fail soft: skip a pathological file
            return None

    def _parse_claude(
        self, path: Path, events: list[dict[str, Any]], source_tool: str
    ) -> _Session | None:
        turns: list[_Turn] = []
        last_ts: datetime | None = None
        repo: str | None = None
        branch = ""
        model = ""
        session_id = path.stem
        for event in events:
            if event.get("type") not in _CLAUDE_TURN_TYPES:
                continue
            if event.get("isSidechain"):
                continue  # subagent side-conversation, not the human loop
            session_id = event.get("sessionId") or session_id
            repo = event.get("cwd") or repo
            branch = event.get("gitBranch") or branch
            ts = _parse_ts(event.get("timestamp"))
            if ts is not None and (last_ts is None or ts > last_ts):
                last_ts = ts
            message = event.get("message")
            if not isinstance(message, dict):
                continue
            role = message.get("role") or event.get("type")
            model = message.get("model") or model
            for turn in self._claude_turns(role, message.get("content"), ts, len(turns)):
                turn.idx = len(turns)
                turns.append(turn)
        if not turns:
            return None
        return _Session(
            session_id=session_id,
            source_tool=source_tool,
            repo=repo,
            title=self._title(turns, repo, session_id),
            turns=turns,
            last_event_at=last_ts,
            branch=branch,
            model=model,
            extra={"transcript": path.name},
        )

    @staticmethod
    def _claude_turns(
        role: str, content: Any, ts: datetime | None, base_idx: int
    ) -> list[_Turn]:
        # A plain string body is always a real human utterance.
        if isinstance(content, str):
            text = content.strip()
            if not text:
                return []
            return [_Turn(idx=base_idx, role=role, ts=ts, text=text, kind="text")]
        if not isinstance(content, list):
            return []
        out: list[_Turn] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text = (block.get("text") or "").strip()
                if text:
                    out.append(_Turn(idx=base_idx, role=role, ts=ts, text=text, kind="text"))
            elif btype == "thinking":
                out.append(_Turn(idx=base_idx, role=role, ts=ts, kind="thinking"))
            elif btype == "tool_use":
                out.append(
                    _Turn(
                        idx=base_idx,
                        role=role,
                        ts=ts,
                        kind="tool_use",
                        tool_name=str(block.get("name") or ""),
                        text=_clean(str(block.get("name") or ""), limit=80),
                    )
                )
            elif btype == "tool_result":
                # Synthetic user event carrying the agent's own tool output.
                out.append(_Turn(idx=base_idx, role="user", ts=ts, kind="tool_result"))
        return out

    def _parse_codex(
        self, path: Path, events: list[dict[str, Any]], source_tool: str
    ) -> _Session | None:
        session_id = path.stem
        repo: str | None = None
        branch = ""
        model = ""
        last_ts: datetime | None = None
        turns: list[_Turn] = []
        trailing_call = False
        for event in events:
            etype = event.get("type")
            payload = event.get("payload")
            if not isinstance(payload, dict):
                continue
            ts = _parse_ts(event.get("timestamp"))
            if ts is not None and (last_ts is None or ts > last_ts):
                last_ts = ts
            if etype == "session_meta":
                session_id = payload.get("id") or session_id
                repo = payload.get("cwd") or repo
                git = payload.get("git")
                if isinstance(git, dict):
                    branch = git.get("branch") or branch
                model = payload.get("model") or model
                continue
            if etype == "event_msg":
                ptype = payload.get("type")
                if ptype == "user_message":
                    text = _clean(str(payload.get("message") or ""), limit=2000)
                    if text and not self._codex_is_injected(text):
                        turns.append(_Turn(idx=len(turns), role="user", ts=ts, text=text))
                        trailing_call = False
                elif ptype == "agent_message":
                    text = _clean(str(payload.get("message") or ""), limit=2000)
                    if text:
                        turns.append(
                            _Turn(idx=len(turns), role="assistant", ts=ts, text=text)
                        )
                        trailing_call = False
            elif etype == "response_item":
                ptype = payload.get("type")
                if ptype == "function_call":
                    trailing_call = True
                elif ptype == "function_call_output":
                    trailing_call = False
        if not turns:
            return None
        # A transcript that ends mid-tool-call is the agent's unfinished move.
        if trailing_call:
            turns.append(
                _Turn(idx=len(turns), role="assistant", ts=last_ts, kind="tool_use")
            )
        return _Session(
            session_id=session_id,
            source_tool=source_tool,
            repo=repo,
            title=self._title(turns, repo, session_id),
            turns=turns,
            last_event_at=last_ts,
            branch=branch,
            model=model,
            extra={"transcript": path.name},
        )

    @staticmethod
    def _codex_is_injected(text: str) -> bool:
        head = text[:400].lower()
        return (
            head.startswith("# agents.md")
            or "<environment_context>" in head
            or "<instructions>" in head
            or "<user_instructions>" in head
        )

    @staticmethod
    def _title(turns: list[_Turn], repo: str | None, session_id: str) -> str:
        for turn in turns:
            if turn.role == "user" and turn.kind == "text" and turn.text:
                # Skip harness-injected wrappers (<local-command-caveat>,
                # <command-name>, ...) - they are not the human's ask.
                if turn.text.lstrip().startswith("<"):
                    continue
                return _clean(turn.text, limit=120)
        if repo:
            return Path(repo).name
        return session_id

    # -- classification ----------------------------------------------------

    def _judge(
        self,
        session: _Session,
        *,
        domain: str,
        since: datetime | None,
        is_live: bool,
    ) -> LineObservation | None:
        meaningful = [t for t in session.turns if t.kind != "thinking"]
        if not meaningful:
            return None
        if self._is_automated(meaningful):
            return None  # headless/pipeline run, not a human loop
        tail_kind, ref = self._tail(meaningful)
        if tail_kind == "empty" or ref is None:
            return None

        idle_seconds = None
        stale = False
        too_old = False
        if session.last_event_at is not None:
            idle_seconds = (self.now - session.last_event_at).total_seconds()
            stale = idle_seconds >= self.idle_hours * 3600.0
            if self.max_age_days > 0:
                too_old = idle_seconds > self.max_age_days * 86400.0

        state, ball, priority, confidence, reason_codes = self._classify(
            tail_kind, stale=stale, is_live=is_live, too_old=too_old
        )

        source_tool = session.source_tool
        line_id = f"agent:{source_tool}:{session.session_id}"
        last_ref = f"turn:{source_tool}:{session.session_id}/{ref.idx}"
        last_direction = "inbound" if ref.role == "assistant" else "outbound"

        events = self._events(session, since)
        adapter_meta: dict[str, Any] = {
            "source_tool": source_tool,
            "transcript": session.extra.get("transcript", ""),
            "tail_kind": tail_kind,
            "idle_hours": round(idle_seconds / 3600.0, 3) if idle_seconds is not None else None,
            "is_live": is_live,
            "git_branch": session.branch,
            "model": session.model,
        }

        return LineObservation(
            line_id=line_id,
            domain=domain,
            channel=self.channel,
            source=source_tool,
            title=session.title,
            state=state,
            ball=ball,
            priority=priority,
            events=events,
            participants=("me", source_tool),
            topic_tags=(),
            repo=session.repo,
            counterpart=source_tool,
            last_event_at=session.last_event_at,
            last_event_ref=last_ref,
            last_event_direction=last_direction,
            next_action=None,
            evidence=_clean(ref.text, limit=280),
            reason_codes=reason_codes,
            confidence=confidence,
            adapter_meta=adapter_meta,
        )

    @staticmethod
    def _is_automated(meaningful: list[_Turn]) -> bool:
        """True when the opening human turn is an automation/headless preamble."""
        for turn in meaningful:
            if turn.role == "user" and turn.kind == "text" and turn.text:
                return bool(_AUTOMATION_PREAMBLE_RE.match(turn.text))
        return False

    def _tail(self, meaningful: list[_Turn]) -> tuple[str, _Turn | None]:
        """Classify the tail of the transcript into an actor state."""
        last = meaningful[-1]
        if last.role == "user":
            if last.kind == "tool_result":
                # Agent received tool output and has not spoken since.
                return ("agent_pending", last)
            return ("user_last", last)
        # last.role == "assistant"
        if last.kind == "tool_use":
            if last.tool_name.lower() in _APPROVAL_TOOLS:
                return ("plan_pending", last)
            return ("agent_pending", last)
        text = last.text
        if _CLOSER_RE.search(text):
            return ("resolved", last)
        if _ASK_RE.search(text):
            return ("assistant_awaiting", last)
        return ("assistant_statement", last)

    def _classify(
        self, tail_kind: str, *, stale: bool, is_live: bool, too_old: bool = False
    ) -> tuple[str, str, str, float, tuple[str, ...]]:
        # Single source of truth lives in tuning.classify_agent_flags so the
        # collect-time bake and the view-time reclassifier can never diverge.
        from ..tuning import classify_agent_flags

        return classify_agent_flags(tail_kind, stale=stale, is_live=is_live, too_old=too_old)

    def _events(self, session: _Session, since: datetime | None) -> tuple[LineEventObs, ...]:
        tail = [t for t in session.turns if t.kind != "thinking"][-6:]
        out: list[LineEventObs] = []
        for turn in tail:
            if since is not None and turn.ts is not None and turn.ts < since:
                continue
            ref = f"turn:{session.source_tool}:{session.session_id}/{turn.idx}"
            if turn.kind == "tool_use":
                summary = f"[tool_use: {turn.tool_name or 'unknown'}]"
            elif turn.kind == "tool_result":
                summary = "[tool_result]"
            else:
                summary = _clean(turn.text, limit=280)
            out.append(
                LineEventObs(
                    event_id=str(turn.idx),
                    ts=turn.ts,
                    direction="inbound" if turn.role == "assistant" else "outbound",
                    actor=turn.role,
                    ref=ref,
                    summary=summary,
                    raw_meta={"kind": turn.kind},
                )
            )
        return tuple(out)

    # -- live-session detection -------------------------------------------

    def _live_session_ids(self, sessions: list[_Session]) -> set[str]:
        """Best-effort: the most-recently-active session per source that is still
        inside the idle window is the currently-live one -- never surfaced."""
        newest: dict[str, _Session] = {}
        for session in sessions:
            if session.last_event_at is None:
                continue
            current = newest.get(session.source_tool)
            if current is None or (
                current.last_event_at is not None
                and session.last_event_at > current.last_event_at
            ):
                newest[session.source_tool] = session
        live: set[str] = set()
        for session in newest.values():
            idle = (self.now - session.last_event_at).total_seconds()
            if idle < self.idle_hours * 3600.0:
                live.add(session.session_id)
        return live

    # -- helpers -----------------------------------------------------------

    def _as_aware(self, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
