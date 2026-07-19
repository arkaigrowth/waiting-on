from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from waiting_on.adapters.agent_threads import AgentThreadsAdapter
from waiting_on.adapters.base import LineObservation

ROOT = Path(__file__).resolve().parent
CLAUDE_ROOT = ROOT / "fixtures" / "agent_sessions"
CODEX_ROOT = ROOT / "fixtures" / "codex_sessions"

# Fixed clock so the idle math is deterministic. The fixtures place their last
# event relative to this instant (waiting_stale is 5h back, live_recent 3min).
NOW = datetime(2026, 7, 7, 12, 0, 0, tzinfo=timezone.utc)


def _by_session(observations: list[LineObservation]) -> dict[str, LineObservation]:
    out: dict[str, LineObservation] = {}
    for obs in observations:
        out[obs.line_id.rsplit(":", 1)[-1]] = obs
    return out


class ClaudeClassificationTest(unittest.TestCase):
    def collect(self, *, idle_hours: float = 2.0) -> dict[str, LineObservation]:
        adapter = AgentThreadsAdapter([CLAUDE_ROOT], now=NOW, idle_hours=idle_hours)
        observations = list(adapter.collect(domain="personal", since=None, config=None))
        return _by_session(observations)

    def test_waiting_stale_is_waiting_on_me(self) -> None:
        obs = self.collect()["sess-waiting-stale"]
        self.assertEqual(obs.state, "waiting_on_me")
        self.assertEqual(obs.ball, "me")
        self.assertEqual(obs.priority, "P2")

    def test_live_recent_is_no_action(self) -> None:
        obs = self.collect()["sess-live-recent"]
        self.assertEqual(obs.state, "no_action")
        self.assertEqual(obs.ball, "none")

    def test_resolved_session_is_resolved(self) -> None:
        obs = self.collect()["sess-resolved"]
        self.assertEqual(obs.state, "resolved")
        self.assertEqual(obs.ball, "none")

    def test_user_last_is_no_action(self) -> None:
        obs = self.collect()["sess-user-last"]
        self.assertEqual(obs.state, "no_action")
        self.assertIn("user_spoke_last", obs.reason_codes)

    def test_automated_headless_session_is_filtered_out(self) -> None:
        # A pipeline/review-step session ends with a question but is not a human
        # loop; it must never surface (not even as no_action).
        self.assertNotIn("sess-automated", self.collect())

    def test_stale_beyond_max_age_is_not_waiting(self) -> None:
        # waiting_stale is 5h idle; with a ~2.4h age ceiling it is abandoned,
        # not a forgotten loop, so it must not surface as waiting_on_me.
        adapter = AgentThreadsAdapter([CLAUDE_ROOT], now=NOW, idle_hours=2.0, max_age_days=0.1)
        obs = _by_session(list(adapter.collect(domain="personal", since=None, config=None)))
        self.assertEqual(obs["sess-waiting-stale"].state, "no_action")
        self.assertIn("stale_beyond_window", obs["sess-waiting-stale"].reason_codes)

    def test_waiting_on_me_identity_and_refs(self) -> None:
        obs = self.collect()["sess-waiting-stale"]
        self.assertEqual(obs.line_id, "agent:claude:sess-waiting-stale")
        self.assertEqual(obs.channel, "agent")
        self.assertEqual(obs.source, "claude")
        self.assertEqual(obs.domain, "personal")
        self.assertTrue(obs.last_event_ref.startswith("turn:claude:sess-waiting-stale/"))
        self.assertEqual(obs.repo, "/Users/example/AI/demo-repo")
        self.assertEqual(obs.last_event_direction, "inbound")
        self.assertTrue(obs.evidence)
        self.assertAlmostEqual(obs.confidence, 0.6, places=3)
        self.assertIn("assistant_awaiting_input", obs.reason_codes)
        self.assertIn("idle_beyond_threshold", obs.reason_codes)

    def test_plan_approval_pending_is_waiting_on_me(self) -> None:
        # malformed.jsonl ends on a trailing ExitPlanMode tool call (idle > 2h).
        obs = self.collect()["sess-malformed"]
        self.assertEqual(obs.state, "waiting_on_me")
        self.assertIn("plan_approval_pending", obs.reason_codes)

    def test_high_idle_threshold_demotes_waiting(self) -> None:
        # With a 24h idle threshold, the 5h-stale session is not yet stale.
        obs = self.collect(idle_hours=24.0)["sess-waiting-stale"]
        self.assertEqual(obs.state, "no_action")
        self.assertIn("within_idle_window", obs.reason_codes)


class FailSoftTest(unittest.TestCase):
    def test_collect_does_not_raise_and_skips_garbage(self) -> None:
        adapter = AgentThreadsAdapter([CLAUDE_ROOT], now=NOW, idle_hours=2.0)
        observations = list(adapter.collect(domain="personal", since=None, config=None))
        sessions = _by_session(observations)
        # garbage.jsonl has no parseable turns -> no observation emitted.
        self.assertNotIn("garbage", sessions)
        # malformed.jsonl has broken lines interleaved with valid turns; the
        # valid turns still classify (line-level fail soft).
        self.assertIn("sess-malformed", sessions)

    def test_missing_root_yields_nothing(self) -> None:
        adapter = AgentThreadsAdapter(
            [CLAUDE_ROOT / "does-not-exist"], now=NOW, idle_hours=2.0
        )
        self.assertEqual(
            list(adapter.collect(domain="personal", since=None, config=None)), []
        )

    def test_naive_now_is_accepted(self) -> None:
        naive_now = datetime(2026, 7, 7, 12, 0, 0)
        adapter = AgentThreadsAdapter([CLAUDE_ROOT], now=naive_now, idle_hours=2.0)
        sessions = _by_session(
            list(adapter.collect(domain="personal", since=None, config=None))
        )
        self.assertEqual(sessions["sess-waiting-stale"].state, "waiting_on_me")


class CodexClassificationTest(unittest.TestCase):
    def test_codex_waiting_on_me(self) -> None:
        adapter = AgentThreadsAdapter([CODEX_ROOT], now=NOW, idle_hours=2.0)
        sessions = _by_session(
            list(adapter.collect(domain="personal", since=None, config=None))
        )
        obs = sessions["codex-sess-demo"]
        self.assertEqual(obs.source, "codex")
        self.assertEqual(obs.line_id, "agent:codex:codex-sess-demo")
        self.assertEqual(obs.state, "waiting_on_me")
        self.assertEqual(obs.repo, "/Users/example/AI/codex-repo")


if __name__ == "__main__":
    unittest.main()
