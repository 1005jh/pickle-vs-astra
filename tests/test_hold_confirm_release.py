"""R2/R4/R5/R7/R12: hold, confirm, release, lookup, value semantics."""

from __future__ import annotations

import unittest

from seatlock import (
    HoldNotFound,
    HoldNotActive,
    HoldStatus,
    InvalidRequest,
    SeatsUnavailable,
)
from tests.support import EngineTestCase, make_engine


class HoldTests(EngineTestCase):
    def setUp(self):
        self.engine, self.clock = make_engine(4)

    def test_hold_shape(self):
        hold = self.engine.hold(["S02", "S01"], "c1", 1_500)
        self.assertTrue(isinstance(hold.hold_id, str) and hold.hold_id)
        self.assertEqual(tuple(hold.seat_ids), ("S01", "S02"))
        self.assertEqual(hold.customer_id, "c1")
        self.assertEqual(hold.status, HoldStatus.ACTIVE)
        self.assertEqual(hold.expires_at, self.clock.now_ms() + 1_500)
        self.assertState(self.engine, free=2, held=2, sold=0, active_holds=1)

    def test_hold_ids_are_unique(self):
        ids = set()
        for seat in ("S01", "S02", "S03"):
            hold = self.engine.hold([seat], "c1", 1_000)
            self.assertNotIn(hold.hold_id, ids)
            ids.add(hold.hold_id)
        self.assertEqual(len(ids), 3)

    def test_conflicting_hold_raises_and_touches_nothing(self):
        self.engine.hold(["S02"], "c1", 1_000)
        with self.assertRaises(SeatsUnavailable):
            self.engine.hold(["S01", "S02"], "c2", 1_000)
        # S01 must still be free: the failed request was atomic.
        self.assertState(self.engine, free=3, held=1, active_holds=1)
        self.engine.hold(["S01"], "c2", 1_000)
        self.assertState(self.engine, free=2, held=2, active_holds=2)

    def test_conflict_with_own_prior_hold(self):
        self.engine.hold(["S01"], "c1", 1_000)
        with self.assertRaises(SeatsUnavailable):
            self.engine.hold(["S01"], "c1", 1_000)

    def test_all_seats_of_inventory(self):
        hold = self.engine.hold(["S01", "S02", "S03", "S04"], "c1", 1_000)
        self.assertEqual(len(hold.seat_ids), 4)
        self.assertState(self.engine, free=0, held=4, active_holds=1)


class ConfirmTests(EngineTestCase):
    def setUp(self):
        self.engine, self.clock = make_engine(4)

    def test_confirm_returns_reservation(self):
        self.clock.set(5_000)
        hold = self.engine.hold(["S01", "S03"], "c1", 10_000)
        self.clock.set(6_000)
        reservation = self.engine.confirm(hold.hold_id)
        self.assertTrue(isinstance(reservation.reservation_id, str) and reservation.reservation_id)
        self.assertEqual(reservation.source_kind, "hold")
        self.assertEqual(reservation.source_id, hold.hold_id)
        self.assertEqual(tuple(reservation.seat_ids), ("S01", "S03"))
        self.assertEqual(reservation.customer_id, "c1")
        self.assertEqual(reservation.confirmed_at, 6_000)
        self.assertState(self.engine, free=2, held=0, sold=2, active_holds=0)
        self.assertEqual(self.engine.get_hold(hold.hold_id).status, HoldStatus.CONFIRMED)

    def test_confirm_is_idempotent(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        first = self.engine.confirm(hold.hold_id)
        second = self.engine.confirm(hold.hold_id)
        self.assertEqual(first.reservation_id, second.reservation_id)
        self.assertEqual(first, second)
        self.assertState(self.engine, sold=1, held=0)

    def test_confirm_unknown_hold(self):
        with self.assertRaises(HoldNotFound):
            self.engine.confirm("no-such-hold")

    def test_confirm_released_hold_is_not_active(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        self.engine.release(hold.hold_id)
        with self.assertRaises(HoldNotActive):
            self.engine.confirm(hold.hold_id)

    def test_sold_seat_cannot_be_held_or_confirmed_twice(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        self.engine.confirm(hold.hold_id)
        with self.assertRaises(SeatsUnavailable):
            self.engine.hold(["S01"], "c2", 10_000)
        self.assertState(self.engine, free=3, sold=1)


class ReleaseTests(EngineTestCase):
    def setUp(self):
        self.engine, self.clock = make_engine(4)

    def test_release_frees_seats(self):
        hold = self.engine.hold(["S01", "S02"], "c1", 10_000)
        self.assertIsNone(self.engine.release(hold.hold_id))
        self.assertState(self.engine, free=4, held=0, active_holds=0)
        self.assertEqual(self.engine.get_hold(hold.hold_id).status, HoldStatus.RELEASED)
        # the seats are usable again
        self.engine.hold(["S02"], "c2", 10_000)
        self.assertState(self.engine, free=3, held=1, active_holds=1)

    def test_release_is_idempotent(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        self.assertIsNone(self.engine.release(hold.hold_id))
        self.assertIsNone(self.engine.release(hold.hold_id))
        self.assertState(self.engine, free=4, held=0)

    def test_release_unknown_hold(self):
        with self.assertRaises(HoldNotFound):
            self.engine.release("no-such-hold")

    def test_release_confirmed_hold_is_invalid(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        self.engine.confirm(hold.hold_id)
        with self.assertRaises(InvalidRequest):
            self.engine.release(hold.hold_id)
        self.assertState(self.engine, sold=1, free=3)

    def test_release_does_not_touch_sold_seats(self):
        confirmed = self.engine.hold(["S01"], "c1", 10_000)
        self.engine.confirm(confirmed.hold_id)
        pending = self.engine.hold(["S02"], "c2", 10_000)
        self.engine.release(pending.hold_id)
        self.assertState(self.engine, sold=1, held=0, free=3)
        self.assertEqual(self.engine.get_hold(confirmed.hold_id).status, HoldStatus.CONFIRMED)


class LookupAndValueSemanticsTests(EngineTestCase):
    def setUp(self):
        self.engine, self.clock = make_engine(4)

    def test_lookup_unknown_returns_none(self):
        self.assertIsNone(self.engine.get_hold("nope"))
        self.assertIsNone(self.engine.get_ticket("nope"))

    def test_returned_value_object_is_a_snapshot(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        self.engine.release(hold.hold_id)
        # The object we already hold must not have changed underneath us.
        self.assertEqual(hold.status, HoldStatus.ACTIVE)
        self.assertEqual(self.engine.get_hold(hold.hold_id).status, HoldStatus.RELEASED)

    def test_hold_expires_at_is_immutable_after_replay(self):
        hold = self.engine.hold(["S01"], "c1", 1_000, idempotency_key="k1")
        self.clock.advance(500)
        replay = self.engine.hold(["S01"], "c1", 99_000, idempotency_key="k1")
        self.assertEqual(replay.hold_id, hold.hold_id)
        self.assertEqual(replay.expires_at, hold.expires_at)


if __name__ == "__main__":
    unittest.main()
