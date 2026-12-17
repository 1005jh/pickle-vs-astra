"""R7: snapshot counts and invariants across a scripted lifecycle."""

from __future__ import annotations

import unittest

from seatlock import InventorySnapshot
from tests.support import EngineTestCase, make_engine


class SnapshotTests(EngineTestCase):
    def setUp(self):
        self.engine, self.clock = make_engine(5, offer_ttl_ms=1_000)

    def test_empty_engine(self):
        snap = self.engine.snapshot()
        self.assertIsInstance(snap, InventorySnapshot)
        self.assertEqual((snap.capacity, snap.free, snap.held, snap.sold), (5, 5, 0, 0))
        self.assertEqual((snap.active_holds, snap.waiting, snap.offered), (0, 0, 0))

    def test_lifecycle_counts(self):
        hold_a = self.engine.hold(["S01", "S02"], "c1", 10_000)
        self.assertState(self.engine, free=3, held=2, sold=0, active_holds=1)
        hold_b = self.engine.hold(["S03"], "c2", 10_000)
        self.assertState(self.engine, free=2, held=3, active_holds=2)
        self.engine.confirm(hold_a.hold_id)
        self.assertState(self.engine, free=2, held=1, sold=2, active_holds=1)
        self.engine.release(hold_b.hold_id)
        self.assertState(self.engine, free=3, held=0, sold=2, active_holds=0)

    def test_offers_count_as_held(self):
        self.engine.hold(["S01"], "c1", 100)
        self.engine.wait(["S01"], "c2")
        self.assertState(self.engine, held=1, free=4, waiting=1, offered=0)
        self.clock.set(100)
        self.assertState(self.engine, held=1, free=4, waiting=0, offered=1)
        # invariant survives every transition
        for _ in range(5):
            self.assertInvariant(self.engine)

    def test_snapshot_is_consistent_mid_flight(self):
        self.engine.hold(["S01", "S02"], "c1", 10_000)
        self.engine.wait(["S03"], "c2")
        self.engine.wait(["S01", "S03"], "c3")
        snap = self.engine.snapshot()
        self.assertEqual(snap.free + snap.held + snap.sold, 5)
        self.assertEqual(snap.held, 3)  # 2 held + 1 offered
        self.assertEqual(snap.offered, 1)
        self.assertEqual(snap.waiting, 1)

    def test_snapshot_object_is_frozen(self):
        snap = self.engine.snapshot()
        with self.assertRaises(Exception):
            snap.free = 99  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
