"""R17 (part 1): ``snapshot()`` must describe the seats, not just balance a sum.

The Round 1 suite checked the identity ``free + held + sold == capacity``. A single
seat engine that always answers ``free=capacity, held=0, sold=0`` satisfies that
identity forever, so the check was tautological. Here the counts are recomputed
from the records the snapshot claims to describe (``get_hold``/``get_ticket``) and,
where a seat can be asked directly, from the seats themselves: a seat the snapshot
calls free must actually accept a hold, one it calls taken must refuse.
"""

from __future__ import annotations

import unittest

from seatlock import HoldStatus, SeatsUnavailable
from tests.support import (
    EngineTestCase,
    derived_counts,
    make_engine,
    probe_free_seats,
    seat_ids,
)


class SnapshotMatchesRecordsTests(EngineTestCase):
    def test_lifecycle_with_every_record_state(self):
        engine, clock = make_engine(8, offer_ttl_ms=500)
        holds = {}
        tickets = {}

        holds["active"] = engine.hold(["S01"], "c1", 10_000)
        holds["confirmed"] = engine.hold(["S02"], "c2", 10_000)
        engine.confirm(holds["confirmed"].hold_id)
        holds["released"] = engine.hold(["S03"], "c3", 10_000)
        engine.release(holds["released"].hold_id)
        holds["expiring"] = engine.hold(["S04"], "c4", 100)
        tickets["offered_by_expiry"] = engine.wait(["S04"], "c5")   # WAITING for now
        holds["blocking"] = engine.hold(["S06"], "c6", 10_000)
        tickets["waiting"] = engine.wait(["S06"], "c7")
        tickets["declined"] = engine.wait(["S06"], "c8")
        engine.decline(tickets["declined"].ticket_id)
        tickets["accepted"] = engine.wait(["S05"], "c9")            # OFFERED at once
        engine.accept(tickets["accepted"].ticket_id)

        clock.set(100)  # the "expiring" hold dies, its waiter is offered S04
        self.assertEqual(
            engine.get_ticket(tickets["offered_by_expiry"].ticket_id).status.value, "offered"
        )

        hold_ids = [hold.hold_id for hold in holds.values()]
        ticket_ids = [ticket.ticket_id for ticket in tickets.values()]
        expected = derived_counts(engine, 8, hold_ids, ticket_ids)
        snap = engine.snapshot()

        for field, value in expected.items():
            self.assertEqual(getattr(snap, field), value, f"snapshot.{field} != records: {snap}")
        self.assertEqual(
            (snap.free, snap.held, snap.sold, snap.active_holds, snap.waiting, snap.offered),
            (3, 3, 2, 2, 1, 1),
            snap,
        )
        self.assertInvariant(engine)

    def test_offers_count_their_seats_as_held_not_as_records(self):
        engine, clock = make_engine(6, offer_ttl_ms=500)
        hold = engine.hold(["S01", "S02"], "c1", 10_000)
        first = engine.wait(["S03", "S04"], "c2")   # offered at once, 2 seats
        second = engine.wait(["S01"], "c3")         # waiting behind the hold
        snap = engine.snapshot()
        expected = derived_counts(engine, 6, [hold.hold_id], [first.ticket_id, second.ticket_id])
        for field, value in expected.items():
            self.assertEqual(getattr(snap, field), value, f"snapshot.{field} != records: {snap}")
        self.assertEqual((snap.held, snap.offered, snap.waiting, snap.active_holds), (4, 1, 1, 1), snap)
        self.assertEqual(snap.free, 2)

    def test_hold_count_and_seat_count_are_different_numbers(self):
        engine, _ = make_engine(10)
        engine.hold(["S01", "S02", "S03"], "c1", 10_000)
        engine.hold(["S04", "S05"], "c2", 10_000)
        snap = engine.snapshot()
        self.assertEqual((snap.held, snap.active_holds), (5, 2), snap)
        self.assertEqual(snap.free, 5)

    def test_only_active_holds_are_counted(self):
        engine, clock = make_engine(6)
        confirmed = engine.hold(["S01"], "c1", 10_000)
        released = engine.hold(["S02"], "c1", 10_000)
        expired = engine.hold(["S03"], "c1", 100)
        engine.hold(["S04"], "c1", 10_000)
        engine.confirm(confirmed.hold_id)
        engine.release(released.hold_id)
        clock.set(100)
        snap = engine.snapshot()
        self.assertEqual((snap.active_holds, snap.held, snap.sold, snap.free), (1, 1, 1, 4), snap)
        self.assertEqual(engine.get_hold(expired.hold_id).status, HoldStatus.EXPIRED)

    def test_counts_survive_a_long_history(self):
        engine, clock = make_engine(200)
        seats = seat_ids(200)
        hold_ids = []
        for index in range(200):
            hold = engine.hold([seats[index]], "c1", 100)
            hold_ids.append(hold.hold_id)
            if index % 3 == 0:
                engine.confirm(hold.hold_id)
            elif index % 3 == 1:
                engine.release(hold.hold_id)
            else:
                clock.advance(200)   # this hold lapses on its own
        snap = engine.snapshot()
        expected = derived_counts(engine, 200, hold_ids, [])
        for field, value in expected.items():
            self.assertEqual(getattr(snap, field), value, f"snapshot.{field} != records: {snap}")
        self.assertEqual((snap.held, snap.sold, snap.free), (0, 67, 133), snap)
        self.assertEqual(snap.free + snap.held + snap.sold, 200)

        free_seats = [seats[i] for i in range(30) if i % 3 != 0][:10]
        live = engine.hold(free_seats, "c2", 10_000)
        hold_ids.append(live.hold_id)
        snap = engine.snapshot()
        expected = derived_counts(engine, 200, hold_ids, [])
        for field, value in expected.items():
            self.assertEqual(getattr(snap, field), value, f"snapshot.{field} != records: {snap}")
        self.assertEqual((snap.held, snap.active_holds, snap.free), (10, 1, 123), snap)
        del live


class SnapshotMatchesSeatsTests(EngineTestCase):
    """Ask the seats themselves, one hold attempt at a time."""

    def test_every_seat_called_free_can_be_held_and_no_other(self):
        engine, clock = make_engine(10)
        held = engine.hold(["S01", "S02", "S03"], "c1", 10_000)
        sold = engine.hold(["S04"], "c2", 10_000)
        engine.confirm(sold.hold_id)
        engine.hold(["S05", "S06"], "c3", 10_000)
        snap = engine.snapshot()

        free, taken = probe_free_seats(engine, seat_ids(10))
        self.assertEqual(free, snap.free, f"snapshot claims {snap.free} free, seats say {free}")
        self.assertEqual(taken, snap.held + snap.sold, f"snapshot={snap}, taken={taken}")
        self.assertEqual((snap.free, snap.held, snap.sold), (4, 5, 1), snap)

        after = engine.snapshot()
        self.assertEqual(
            (after.free, after.held, after.sold),
            (snap.free, snap.held, snap.sold),
            "probing left the inventory changed",
        )
        self.assertEqual(engine.get_hold(held.hold_id).status, HoldStatus.ACTIVE)

    def test_seats_freed_by_expiry_are_holdable_again(self):
        engine, clock = make_engine(4)
        engine.hold(["S01", "S02"], "c1", 100)
        engine.hold(["S03"], "c2", 10_000)
        clock.set(100)
        snap = engine.snapshot()
        self.assertEqual((snap.free, snap.held), (3, 1), snap)
        free, taken = probe_free_seats(engine, seat_ids(4))
        self.assertEqual((free, taken), (3, 1), f"snapshot={snap}")

    def test_empty_inventory_is_not_reported_as_a_full_one(self):
        engine, _ = make_engine(5)
        engine.hold(["S01"], "c1", 10_000)
        snap = engine.snapshot()
        self.assertNotEqual(
            (snap.free, snap.held, snap.sold),
            (snap.capacity, 0, 0),
            "snapshot looks like an engine with no records at all",
        )
        with self.assertRaises(SeatsUnavailable):
            engine.hold(["S01"], "c2", 1_000)


if __name__ == "__main__":
    unittest.main()
