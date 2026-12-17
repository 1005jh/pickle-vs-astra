"""R3/R6/R10: TTL boundary semantics, lazy expiry, and idempotent replay of dead holds."""

from __future__ import annotations

import unittest

from seatlock import HoldExpired, HoldStatus
from tests.support import EngineTestCase, make_engine


class ExpiryBoundaryTests(EngineTestCase):
    def setUp(self):
        self.engine, self.clock = make_engine(4)

    def test_one_ms_before_deadline_is_still_valid(self):
        hold = self.engine.hold(["S01"], "c1", 1_000)
        self.clock.set(999)
        self.assertEqual(self.engine.get_hold(hold.hold_id).status, HoldStatus.ACTIVE)
        reservation = self.engine.confirm(hold.hold_id)
        self.assertEqual(reservation.source_id, hold.hold_id)
        self.assertState(self.engine, sold=1, held=0)

    def test_deadline_instant_is_already_expired(self):
        hold = self.engine.hold(["S01"], "c1", 1_000)
        self.clock.set(1_000)
        self.assertEqual(self.engine.get_hold(hold.hold_id).status, HoldStatus.EXPIRED)
        with self.assertRaises(HoldExpired):
            self.engine.confirm(hold.hold_id)

    def test_seats_are_reusable_at_the_deadline_without_any_sweep(self):
        hold = self.engine.hold(["S01"], "c1", 1_000)
        self.clock.set(1_000)
        # No get_hold/snapshot call in between: the engine must notice by itself.
        replacement = self.engine.hold(["S01"], "c2", 5_000)
        self.assertNotEqual(replacement.hold_id, hold.hold_id)
        self.assertState(self.engine, free=3, held=1, active_holds=1)
        self.assertEqual(self.engine.get_hold(hold.hold_id).status, HoldStatus.EXPIRED)

    def test_snapshot_drops_expired_holds(self):
        self.engine.hold(["S01", "S02"], "c1", 1_000)
        self.clock.set(1_000)
        self.assertState(self.engine, free=4, held=0, active_holds=0)

    def test_expiry_is_per_hold(self):
        short = self.engine.hold(["S01"], "c1", 1_000)
        long = self.engine.hold(["S02"], "c2", 5_000)
        self.clock.set(2_000)
        self.assertEqual(self.engine.get_hold(short.hold_id).status, HoldStatus.EXPIRED)
        self.assertEqual(self.engine.get_hold(long.hold_id).status, HoldStatus.ACTIVE)
        self.assertState(self.engine, free=3, held=1, active_holds=1)
        self.engine.confirm(long.hold_id)
        self.assertState(self.engine, free=3, sold=1, held=0)

    def test_release_after_expiry_is_a_noop(self):
        hold = self.engine.hold(["S01"], "c1", 1_000)
        self.clock.set(2_000)
        self.assertEqual(self.engine.release(hold.hold_id), None)
        self.assertEqual(self.engine.get_hold(hold.hold_id).status, HoldStatus.EXPIRED)
        self.assertState(self.engine, free=4, held=0)

    def test_replay_after_expiry_returns_dead_hold_without_holding_seats(self):
        hold = self.engine.hold(["S01"], "c1", 1_000, idempotency_key="retry-1")
        self.clock.set(1_000)
        replay = self.engine.hold(["S01"], "c1", 10_000, idempotency_key="retry-1")
        self.assertEqual(replay.hold_id, hold.hold_id)
        self.assertEqual(replay.status, HoldStatus.EXPIRED)
        self.assertState(self.engine, free=4, held=0)
        # The seat really is available to someone else.
        self.engine.hold(["S01"], "c2", 1_000)
        self.assertState(self.engine, free=3, held=1)

    def test_confirm_after_expiry_cannot_revive(self):
        hold = self.engine.hold(["S01"], "c1", 1_000)
        self.clock.set(5_000)
        with self.assertRaises(HoldExpired):
            self.engine.confirm(hold.hold_id)
        self.assertState(self.engine, sold=0, free=4)


class OfferExpiryTests(EngineTestCase):
    def setUp(self):
        self.engine, self.clock = make_engine(2, offer_ttl_ms=400)

    def test_offer_expires_on_the_deadline(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        ticket = self.engine.wait(["S01"], "c2")
        self.clock.set(50)
        self.engine.release(hold.hold_id)
        offered = self.engine.get_ticket(ticket.ticket_id)
        self.assertEqual(offered.expires_at, 50 + 400)
        self.clock.set(449)
        self.engine.accept(ticket.ticket_id)
        self.assertState(self.engine, sold=1, held=0)

    def test_expired_offer_releases_seats(self):
        hold = self.engine.hold(["S01"], "c1", 100)
        ticket = self.engine.wait(["S01"], "c2")
        self.clock.set(100)  # hold expired; ticket should be offered now
        self.assertEqual(self.engine.get_ticket(ticket.ticket_id).status.value, "offered")
        self.clock.set(500)  # 100 + 400 offer deadline
        self.assertEqual(self.engine.get_ticket(ticket.ticket_id).status.value, "expired")
        self.assertState(self.engine, free=2, held=0, offered=0)
        self.engine.hold(["S01"], "c3", 1_000)
        self.assertState(self.engine, free=1, held=1)


if __name__ == "__main__":
    unittest.main()
