from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from waiting_on.adapters.base import LineObservation
from waiting_on.adapters.voice import VoiceAdapter

ROOT = Path(__file__).resolve().parent
QUEUE = ROOT / "fixtures" / "voice_queue" / "basic.jsonl"

# Fixed clock so any date math (backlog age) is deterministic.
NOW = datetime(2026, 7, 7, 12, 0, 0, tzinfo=timezone.utc)

# File names / paths of the two PRIVATE fixtures. None of these strings may
# appear anywhere in the emitted observations.
PRIVATE_SECRETS = (
    "secret-therapy-session.m4a",       # private awaiting item d4e5f6a7b8c9
    "private-medical-note.m4a",         # private failed item c9d0e1f2a3b4
    "/Users/example/private-medical-note.m4a",  # leaks via the failed error string
)


def _collect(since: datetime | None = None) -> list[LineObservation]:
    adapter = VoiceAdapter(QUEUE, now=NOW)
    return list(adapter.collect(domain="personal", since=since, config=None))


def _by_id(observations: list[LineObservation]) -> dict[str, LineObservation]:
    return {obs.line_id: obs for obs in observations}


class AwaitingBacklogTest(unittest.TestCase):
    def test_awaiting_items_collapse_into_one_aggregate_line(self) -> None:
        by_id = _by_id(_collect())
        # Six awaiting items (4 plain enqueued + 1 reset_for_retry + 1 with a
        # trailing unknown event) must NOT produce six lines.
        awaiting_lines = [
            oid for oid in by_id if oid == "voice:awaiting-backlog"
        ]
        self.assertEqual(len(awaiting_lines), 1)
        agg = by_id["voice:awaiting-backlog"]
        self.assertEqual(agg.state, "waiting_on_me")
        self.assertEqual(agg.ball, "me")
        self.assertEqual(agg.priority, "P2")
        self.assertEqual(agg.adapter_meta["count"], 6)
        self.assertEqual(agg.adapter_meta["oldest_date"], "2026-06-30")
        self.assertIn("6 recordings awaiting approval", agg.title)
        self.assertIn("oldest 2026-06-30", agg.title)

    def test_aggregate_meta_carries_count_oldest_and_samples(self) -> None:
        agg = _by_id(_collect())["voice:awaiting-backlog"]
        self.assertEqual(agg.adapter_meta["kind"], "awaiting_backlog")
        self.assertEqual(agg.adapter_meta["oldest"], "2026-06-30T08:15:00+00:00")
        self.assertAlmostEqual(agg.adapter_meta["oldest_age_days"], 7.16, places=2)
        samples = agg.adapter_meta["sample_item_ids"]
        self.assertLessEqual(len(samples), 5)
        # Oldest item id must lead the samples (sorted by age).
        self.assertEqual(samples[0], "a1b2c3d4e5f6")
        self.assertEqual(agg.last_event_ref, "voice:awaiting-backlog")

    def test_reset_for_retry_returns_item_to_awaiting(self) -> None:
        # d0e1f2a3b4c5: enqueued -> approved -> failed -> reset_for_retry.
        # Its last state event is reset_for_retry, so it is awaiting again and
        # folds into the aggregate rather than emitting a failed line.
        by_id = _by_id(_collect())
        self.assertNotIn("voice:d0e1f2a3b4c5", by_id)  # not a failed line anymore
        self.assertEqual(by_id["voice:awaiting-backlog"].adapter_meta["count"], 6)


class FailedItemsTest(unittest.TestCase):
    def test_failed_item_emits_its_own_waiting_on_me_line(self) -> None:
        obs = _by_id(_collect())["voice:b8c9d0e1f2a3"]
        self.assertEqual(obs.state, "waiting_on_me")
        self.assertEqual(obs.ball, "me")
        self.assertEqual(obs.priority, "P2")
        self.assertIn("voice_failed_quarantined", obs.reason_codes)
        self.assertEqual(obs.channel, "voice")
        self.assertEqual(obs.source, "voice-queue")
        self.assertEqual(obs.domain, "personal")
        self.assertEqual(obs.last_event_ref, "voice:b8c9d0e1f2a3")
        # Non-private failure surfaces its (non-transcript) error as evidence.
        self.assertIn("retry cap", obs.evidence)


class ProcessingAndResolvedTest(unittest.TestCase):
    def test_processing_item_is_waiting_on_them(self) -> None:
        obs = _by_id(_collect())["voice:e5f6a7b8c9d0"]
        self.assertEqual(obs.state, "waiting_on_them")
        self.assertEqual(obs.ball, "them")

    def test_done_item_is_resolved(self) -> None:
        obs = _by_id(_collect())["voice:f6a7b8c9d0e1"]
        self.assertEqual(obs.state, "resolved")
        self.assertEqual(obs.ball, "none")

    def test_skipped_item_is_resolved(self) -> None:
        obs = _by_id(_collect())["voice:a7b8c9d0e1f2"]
        self.assertEqual(obs.state, "resolved")
        self.assertEqual(obs.ball, "none")

    def test_since_filter_omits_old_resolved_lines(self) -> None:
        # done/skipped both resolved on 2026-07-05/06; a since after them drops
        # the resolved lines but keeps the aggregate and the active failures.
        since = datetime(2026, 7, 7, 0, 0, 0, tzinfo=timezone.utc)
        by_id = _by_id(_collect(since=since))
        self.assertNotIn("voice:f6a7b8c9d0e1", by_id)  # done, before since
        self.assertNotIn("voice:a7b8c9d0e1f2", by_id)  # skipped, before since
        self.assertIn("voice:awaiting-backlog", by_id)
        self.assertIn("voice:b8c9d0e1f2a3", by_id)     # failed, always surfaces


class PrivacyTest(unittest.TestCase):
    def test_private_awaiting_item_contributes_to_aggregate_without_leaking(self) -> None:
        agg = _by_id(_collect())["voice:awaiting-backlog"]
        # The private awaiting item's id is a legitimate carry; its file_name is not.
        self.assertIn("d4e5f6a7b8c9", agg.adapter_meta["sample_item_ids"])

    def test_private_failed_item_title_and_meta_are_scrubbed(self) -> None:
        obs = _by_id(_collect())["voice:c9d0e1f2a3b4"]
        self.assertEqual(obs.title, "private recording c9d0e1f2")
        self.assertEqual(obs.evidence, "")  # no error string for private items
        self.assertEqual(
            set(obs.adapter_meta.keys()), {"item_id", "state", "private"}
        )
        self.assertTrue(obs.adapter_meta["private"])
        self.assertNotIn("file_name", obs.adapter_meta)

    def test_no_private_file_name_leaks_anywhere_in_output(self) -> None:
        blob = json.dumps(
            [_dump(obs) for obs in _collect()], default=str
        )
        for secret in PRIVATE_SECRETS:
            self.assertNotIn(secret, blob)


class FailSoftTest(unittest.TestCase):
    def test_missing_queue_file_yields_nothing(self) -> None:
        adapter = VoiceAdapter(QUEUE.parent / "does-not-exist.jsonl", now=NOW)
        self.assertEqual(
            list(adapter.collect(domain="personal", since=None, config=None)), []
        )

    def test_malformed_line_does_not_crash_parse(self) -> None:
        # basic.jsonl contains a non-JSON line; the parse must survive it and
        # still produce the expected lines.
        obs = _collect()
        self.assertTrue(obs)  # did not raise, produced lines

    def test_unknown_event_type_is_tolerated(self) -> None:
        # e1f2a3b4c5d6 ends on an unknown 'quantum_reticulated' event; its last
        # known state event is 'enqueued', so it stays awaiting (in the aggregate)
        # and never crashes or emits a stray line.
        by_id = _by_id(_collect())
        self.assertNotIn("voice:e1f2a3b4c5d6", by_id)
        self.assertEqual(by_id["voice:awaiting-backlog"].adapter_meta["count"], 6)

    def test_naive_now_is_accepted(self) -> None:
        adapter = VoiceAdapter(QUEUE, now=datetime(2026, 7, 7, 12, 0, 0))
        obs = list(adapter.collect(domain="personal", since=None, config=None))
        self.assertTrue(any(o.line_id == "voice:awaiting-backlog" for o in obs))


class ObserveOnlyTest(unittest.TestCase):
    def test_adapter_source_reads_only_the_queue_file(self) -> None:
        # Guard against accidental shelling: the adapter exposes only the queue
        # path and a clock; there is no approve/skip/retry surface on it.
        adapter = VoiceAdapter(QUEUE, now=NOW)
        self.assertEqual(adapter.name, "voice")
        self.assertEqual(adapter.channel, "voice")
        for verb in ("approve", "skip", "retry"):
            self.assertFalse(hasattr(adapter, verb))


def _dump(obs: LineObservation) -> dict:
    return {
        "line_id": obs.line_id,
        "title": obs.title,
        "state": obs.state,
        "evidence": obs.evidence,
        "adapter_meta": obs.adapter_meta,
        "events": [
            {"summary": e.summary, "ref": e.ref, "raw_meta": e.raw_meta}
            for e in obs.events
        ],
    }


if __name__ == "__main__":
    unittest.main()
