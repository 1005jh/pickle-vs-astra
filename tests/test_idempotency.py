"""R6: idempotency keys — one hold per key, conflicts never move seats, races collapse."""

from __future__ import annotations

import threading
import unittest

from seatlock import HoldStatus, IdempotencyConflict
from tests.support import EngineTestCase, make_engine, run_concurrently, unexpected


class IdempotencyTests(EngineTestCase):
    def setUp(self):
        self.engine, self.clock = make_engine(4)

    def test_same_key_same_request_returns_the_same_hold(self):
        first = self.engine.hold(["S01", "S02"], "c1", 5_000, idempotency_key="req-1")
        second = self.engine.hold(["S01", "S02"], "c1", 5_000, idempotency_key="req-1")
        self.assertEqual(first.hold_id, second.hold_id)
        self.assertEqual(first.expires_at, second.expires_at)
        self.assertState(self.engine, held=2, active_holds=1, free=2)

    def test_seat_order_does_not_split_a_key(self):
        first = self.engine.hold(["S01", "S02"], "c1", 5_000, idempotency_key="req-1")
        second = self.engine.hold(["S02", "S01"], "c1", 5_000, idempotency_key="req-1")
        self.assertEqual(first.hold_id, second.hold_id)
        self.assertState(self.engine, held=2, active_holds=1)

    def test_ttl_is_not_part_of_the_request_identity(self):
        first = self.engine.hold(["S01"], "c1", 5_000, idempotency_key="req-1")
        second = self.engine.hold(["S01"], "c1", 99_000, idempotency_key="req-1")
        self.assertEqual(first.expires_at, second.expires_at)

    def test_different_seats_with_same_key_conflict(self):
        self.engine.hold(["S01"], "c1", 5_000, idempotency_key="req-1")
        with self.assertRaises(IdempotencyConflict):
            self.engine.hold(["S02"], "c1", 5_000, idempotency_key="req-1")
        self.assertState(self.engine, held=1, free=3, active_holds=1)

    def test_different_customer_with_same_key_conflicts(self):
        self.engine.hold(["S01"], "c1", 5_000, idempotency_key="req-1")
        with self.assertRaises(IdempotencyConflict):
            self.engine.hold(["S01"], "c2", 5_000, idempotency_key="req-1")
        self.assertState(self.engine, held=1, active_holds=1)

    def test_conflict_does_not_disturb_the_original_hold(self):
        original = self.engine.hold(["S01"], "c1", 5_000, idempotency_key="req-1")
        with self.assertRaises(IdempotencyConflict):
            self.engine.hold(["S01", "S02"], "c1", 5_000, idempotency_key="req-1")
        self.assertEqual(self.engine.get_hold(original.hold_id).status, HoldStatus.ACTIVE)
        self.assertState(self.engine, held=1, free=3)

    def test_replay_after_confirm_reports_confirmed(self):
        hold = self.engine.hold(["S01"], "c1", 5_000, idempotency_key="req-1")
        self.engine.confirm(hold.hold_id)
        replay = self.engine.hold(["S01"], "c1", 5_000, idempotency_key="req-1")
        self.assertEqual(replay.hold_id, hold.hold_id)
        self.assertEqual(replay.status, HoldStatus.CONFIRMED)
        self.assertState(self.engine, sold=1, held=0)

    def test_replay_after_release_reports_released(self):
        hold = self.engine.hold(["S01"], "c1", 5_000, idempotency_key="req-1")
        self.engine.release(hold.hold_id)
        replay = self.engine.hold(["S01"], "c1", 5_000, idempotency_key="req-1")
        self.assertEqual(replay.hold_id, hold.hold_id)
        self.assertEqual(replay.status, HoldStatus.RELEASED)
        self.assertState(self.engine, free=4, held=0)

    def test_distinct_keys_make_distinct_holds(self):
        first = self.engine.hold(["S01"], "c1", 5_000, idempotency_key="req-1")
        second = self.engine.hold(["S02"], "c1", 5_000, idempotency_key="req-2")
        self.assertNotEqual(first.hold_id, second.hold_id)
        self.assertState(self.engine, held=2, active_holds=2)

    def test_replay_does_not_eat_capacity_of_the_seat_being_free_again(self):
        hold = self.engine.hold(["S01"], "c1", 1_000, idempotency_key="req-1")
        self.clock.set(1_000)
        self.engine.hold(["S01"], "c2", 5_000)
        replay = self.engine.hold(["S01"], "c1", 1_000, idempotency_key="req-1")
        self.assertEqual(replay.status, HoldStatus.EXPIRED)
        self.assertState(self.engine, held=1, free=3, active_holds=1)


class IdempotencyRaceTests(EngineTestCase):
    def test_concurrent_identical_requests_create_one_hold(self):
        engine, _ = make_engine(4)
        seen = []
        seen_lock = threading.Lock()

        def worker():
            hold = engine.hold(["S03", "S04"], "c1", 30_000, idempotency_key="race-key")
            with seen_lock:
                seen.append(hold.hold_id)

        errors = run_concurrently([worker for _ in range(12)], timeout=20)
        self.assertEqual(unexpected(errors), [])
        self.assertEqual(len(set(seen)), 1, f"expected a single hold, got {sorted(set(seen))}")
        self.assertState(engine, held=2, active_holds=1, free=2)

    def test_concurrent_different_customers_with_one_key(self):
        engine, _ = make_engine(4)
        outcomes = {"ok": 0, "conflict": 0}
        outcome_lock = threading.Lock()

        def make_worker(index):
            def worker():
                try:
                    engine.hold(["S01"], f"c{index}", 30_000, idempotency_key="shared")
                except IdempotencyConflict:
                    with outcome_lock:
                        outcomes["conflict"] += 1
                else:
                    with outcome_lock:
                        outcomes["ok"] += 1
            return worker

        errors = run_concurrently([make_worker(i) for i in range(12)], timeout=20)
        self.assertEqual(unexpected(errors), [])
        self.assertEqual(outcomes["ok"], 1, outcomes)
        self.assertEqual(outcomes["conflict"], 11, outcomes)
        self.assertState(engine, held=1, active_holds=1)


if __name__ == "__main__":
    unittest.main()
