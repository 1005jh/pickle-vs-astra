"""R15: every public call linearizes at one instant (a single clock observation).

Round 1's worst bug class was a *split* timestamp: settle at t, then act at t+1.
On a coarse wall clock the two instants usually coincide and the bug hides; on a
clock sitting exactly on a deadline boundary the same code produces a hold that
expires one millisecond late, or reaps a hold in a pass that started before its
deadline. ``BoundaryClock`` (tests/support.py) advances 1 ms per observation, so a
second read inside one call is not a race -- it is a wrong number, every time.
"""

from __future__ import annotations

import unittest

from seatlock import HoldExpired, HoldStatus, InvalidRequest, TicketStatus
from tests.support import BoundaryClock, EngineTestCase, ScriptedClock, make_engine


def engine_on_boundary(count=4, *, start=0, offer_ttl_ms=None):
    return make_engine(count, clock=BoundaryClock(start), offer_ttl_ms=offer_ttl_ms)


class OneObservationPerCallTests(EngineTestCase):
    """No public entry point may read the injected clock more than once (R15)."""

    def check(self, clock, fn, label):
        before = clock.observations
        result = fn()
        self.assertLessEqual(
            clock.observations - before,
            1,
            f"{label}() read the clock more than once; a call must pick one instant",
        )
        return result

    def test_reads_are_hold_confirm_release(self):
        engine, clock = engine_on_boundary(3)
        hold = self.check(clock, lambda: engine.hold(["S01"], "c1", 1_000), "hold")
        self.check(clock, lambda: engine.get_hold(hold.hold_id), "get_hold")
        self.check(clock, lambda: engine.snapshot(), "snapshot")
        self.check(clock, lambda: engine.confirm(hold.hold_id), "confirm")
        pending = self.check(clock, lambda: engine.hold(["S02"], "c2", 1_000), "hold")
        self.check(clock, lambda: engine.release(pending.hold_id), "release")
        self.check(clock, lambda: engine.release(pending.hold_id), "release(repeat)")

    def test_reads_are_wait_accept_decline(self):
        engine, clock = engine_on_boundary(3, offer_ttl_ms=500)
        blocker = self.check(clock, lambda: engine.hold(["S01"], "c1", 10_000), "hold")
        waiting = self.check(clock, lambda: engine.wait(["S01"], "c2"), "wait(waiting)")
        self.check(clock, lambda: engine.get_ticket(waiting.ticket_id), "get_ticket")
        self.check(clock, lambda: engine.decline(waiting.ticket_id), "decline(waiting)")
        offered = self.check(clock, lambda: engine.wait(["S03"], "c3"), "wait(offered)")
        self.check(clock, lambda: engine.accept(offered.ticket_id), "accept")
        self.check(clock, lambda: engine.release(blocker.hold_id), "release")

    def test_reads_are_idempotent_replays(self):
        engine, clock = engine_on_boundary(2)
        hold = self.check(clock, lambda: engine.hold(["S01"], "c1", 1_000, idempotency_key="k"), "hold")
        self.check(
            clock,
            lambda: engine.hold(["S01"], "c1", 9_000, idempotency_key="k"),
            "hold(idempotent replay)",
        )
        self.assertEqual(engine.get_hold(hold.hold_id).expires_at, hold.expires_at)


class DeadlineStampTests(EngineTestCase):
    """A deadline a call records must be that call's one instant + ttl."""

    def test_hold_deadline_is_one_instant_plus_ttl(self):
        engine, clock = engine_on_boundary(4, start=1_000)
        hold = engine.hold(["S01"], "c1", 250)
        self.assertEqual(hold.expires_at, 1_250, "the hold's deadline drifted by a second clock read")

    def test_second_hold_on_the_same_instant_still_uses_one_stamp(self):
        engine, clock = engine_on_boundary(4, start=1_000)
        first = engine.hold(["S01"], "c1", 250)
        clock.set(1_000)  # same instant, second call
        second = engine.hold(["S02"], "c2", 250)
        self.assertEqual((first.expires_at, second.expires_at), (1_250, 1_250))

    def test_snapshot_exactly_before_a_deadline_keeps_the_hold(self):
        engine, clock = engine_on_boundary(3, start=0)
        hold = engine.hold(["S01"], "c1", 1_000)
        self.assertEqual(hold.expires_at, 1_000)
        clock.set(999)  # one millisecond before the deadline
        snap = engine.snapshot()
        self.assertEqual((snap.free, snap.held, snap.active_holds), (2, 1, 1),
                         "snapshot() settled a hold whose deadline had not been reached")
        clock.set(999)  # the same instant again: this call must still see it alive
        self.assertEqual(engine.get_hold(hold.hold_id).status, HoldStatus.ACTIVE)

    def test_call_on_the_boundary_settles_everything_that_is_due(self):
        engine, clock = engine_on_boundary(4, start=0)
        first = engine.hold(["S01"], "c1", 1_000)
        clock.set(0)
        second = engine.hold(["S02"], "c1", 1_000)
        self.assertEqual((first.expires_at, second.expires_at), (1_000, 1_000))

        clock.set(1_000)  # both deadlines land on this exact instant
        snap = engine.snapshot()
        self.assertEqual((snap.free, snap.held, snap.active_holds), (4, 0, 0),
                         "simultaneous deadlines were settled at two different instants")

        clock.set(1_000)
        fresh = engine.hold(["S01", "S02"], "c2", 500)
        self.assertEqual(fresh.expires_at, 1_500)

    def test_confirm_timestamp_is_the_calls_one_instant(self):
        engine, clock = engine_on_boundary(2, start=0)
        hold = engine.hold(["S01"], "c1", 10_000)
        clock.set(4_000)
        reservation = engine.confirm(hold.hold_id)
        self.assertEqual(reservation.confirmed_at, 4_000)
        self.assertEqual(engine.snapshot().sold, 1)

    def test_accept_timestamp_is_the_calls_one_instant(self):
        engine, clock = engine_on_boundary(2, start=0, offer_ttl_ms=500)
        ticket = engine.wait(["S01"], "c1")
        self.assertEqual(ticket.expires_at, 500)
        clock.set(100)
        reservation = engine.accept(ticket.ticket_id)
        self.assertEqual(reservation.confirmed_at, 100)

    def test_confirm_one_millisecond_before_the_deadline_succeeds(self):
        # Round 1's P1 in one line: settle reads t, the confirm branch reads t+1,
        # finds `now >= expires_at` and refuses a hold that was still valid.
        engine, clock = engine_on_boundary(2, start=0)
        hold = engine.hold(["S01"], "c1", 1_000)
        clock.set(999)
        reservation = engine.confirm(hold.hold_id)
        self.assertEqual(reservation.source_id, hold.hold_id)
        self.assertEqual(reservation.confirmed_at, 999)

    def test_accept_one_millisecond_before_the_offer_deadline_succeeds(self):
        engine, clock = engine_on_boundary(2, start=0, offer_ttl_ms=500)
        ticket = engine.wait(["S01"], "c1")
        clock.set(499)
        reservation = engine.accept(ticket.ticket_id)
        self.assertEqual(reservation.confirmed_at, 499)

    def test_promotion_from_release_uses_the_releasing_calls_instant(self):
        engine, clock = engine_on_boundary(2, start=0, offer_ttl_ms=500)
        hold = engine.hold(["S01"], "c1", 10_000)
        ticket = engine.wait(["S01"], "c2")
        self.assertEqual(ticket.status, TicketStatus.WAITING)
        clock.set(2_000)
        engine.release(hold.hold_id)
        offered = engine.get_ticket(ticket.ticket_id)
        self.assertEqual(offered.status, TicketStatus.OFFERED)
        self.assertEqual(offered.expires_at, 2_500,
                         "the offer deadline drifted past the releasing call's instant")

    def test_promotion_from_expiry_uses_the_observing_calls_instant(self):
        engine, clock = engine_on_boundary(2, start=0, offer_ttl_ms=400)
        hold = engine.hold(["S01"], "c1", 1_000)
        self.assertEqual(hold.expires_at, 1_000)
        clock.set(1_000)  # the hold dies on this instant, the waiter is promoted by it
        ticket = engine.wait(["S01"], "c2")
        self.assertEqual(ticket.status, TicketStatus.OFFERED)
        self.assertEqual(ticket.expires_at, 1_400)

class SplitSettlementRegressionTests(EngineTestCase):
    """Round 1's P1 shape: a call that settles at one instant and acts at the next."""

    def test_a_hold_is_not_reaped_in_a_pass_that_started_before_its_deadline(self):
        engine, clock = engine_on_boundary(3, start=0)
        hold = engine.hold(["S01"], "c1", 1_000)
        clock.set(999)
        # The call starts 1 ms early. Nothing inside it may notice the deadline:
        # under a split timestamp the settle pass reads 999 and the next read 1000
        # reaps the hold, making the seat free inside one "atomic" call.
        snap_before = engine.snapshot()
        self.assertEqual(snap_before.held, 1)
        clock.set(999)
        self.assertEqual(engine.get_hold(hold.hold_id).status, HoldStatus.ACTIVE)
        clock.set(1_000)
        self.assertEqual(engine.get_hold(hold.hold_id).status, HoldStatus.EXPIRED)

    def test_the_new_hold_does_not_outlive_its_own_call_by_a_stolen_millisecond(self):
        engine, clock = engine_on_boundary(3, start=0)
        blocker = engine.hold(["S01"], "c1", 1_000)
        clock.set(999)
        # A second read inside this call would both free S01 (deadline 1000) and
        # start the new hold at 1000 -- the caller would get a 1001 ms seat while
        # asking for 1000, and S01 would be handed out twice in one step.
        hold = engine.hold(["S02"], "c2", 1_000)
        self.assertEqual(hold.expires_at, 1_999)
        clock.set(999)
        self.assertEqual(engine.get_hold(blocker.hold_id).status, HoldStatus.ACTIVE)

    def test_expiring_hold_and_its_waiter_settle_at_the_same_instant(self):
        engine, clock = engine_on_boundary(2, start=0, offer_ttl_ms=300)
        hold = engine.hold(["S01"], "c1", 100)
        ticket = engine.wait(["S01"], "c2")
        self.assertEqual(ticket.status, TicketStatus.WAITING)
        clock.set(100)
        # One call must reap the hold (deadline 100) and offer (deadline 100 + 300).
        offered = engine.get_ticket(ticket.ticket_id)
        self.assertEqual(offered.status, TicketStatus.OFFERED)
        self.assertEqual(offered.expires_at, 400)
        self.assertEqual(engine.get_hold(hold.hold_id).status, HoldStatus.EXPIRED)

    def test_expired_offer_cannot_be_accepted_at_its_boundary(self):
        engine, clock = engine_on_boundary(2, start=0, offer_ttl_ms=250)
        ticket = engine.wait(["S01"], "c1")
        self.assertEqual(ticket.expires_at, 250)
        clock.set(250)
        with self.assertRaises(HoldExpired):
            engine.accept(ticket.ticket_id)
        self.assertEqual(engine.get_ticket(ticket.ticket_id).status, TicketStatus.EXPIRED)
        self.assertEqual(engine.snapshot().free, 2)


class SimultaneousDeadlineFifoTest(EngineTestCase):
    """The exact scenario Astra's Round 1 review reported as P1.

    Two holds share the deadline 10. ``older`` wants both seats, ``younger`` wants one.
    ``confirm(a)`` starts at 9 while the third observation of the same call lands on 10.
    Either linearization is legal (confirm at 9 -> the hold is confirmed; confirm at 10
    -> both holds are expired and ``older`` is offered both seats). What is *not* legal
    is the third state the split timestamp produced: only A freed, so ``older`` is
    skipped and ``younger`` takes A -- a queue reorder caused by settling half of a
    simultaneous deadline.
    """

    def setUp(self):
        self.clock = ScriptedClock(0)
        self.engine, _ = make_engine(2, clock=self.clock)

    def test_confirm_on_a_shared_deadline_cannot_reorder_the_queue(self):
        engine = self.engine
        first = engine.hold(["S01"], "owner-a", 10)
        second = engine.hold(["S02"], "owner-b", 10)
        self.assertEqual((first.expires_at, second.expires_at), (10, 10))
        older = engine.wait(["S01", "S02"], "older")
        younger = engine.wait(["S01"], "younger")
        self.assertEqual((older.status, younger.status), (TicketStatus.WAITING, TicketStatus.WAITING))

        self.clock.reads.extend([9, 9, 10])
        before = self.clock.observations
        try:
            reservation = engine.confirm(first.hold_id)
        except HoldExpired:
            confirmed = False
        else:
            confirmed = True
            self.assertEqual(reservation.confirmed_at, 9)
        confirm_reads = self.clock.observations - before

        self.clock.reads.clear()
        self.clock.set(10)
        holds = (engine.get_hold(first.hold_id).status, engine.get_hold(second.hold_id).status)
        tickets = (engine.get_ticket(older.ticket_id).status, engine.get_ticket(younger.ticket_id).status)

        if confirmed:
            self.assertEqual(holds, (HoldStatus.CONFIRMED, HoldStatus.EXPIRED))
            self.assertEqual(tickets, (TicketStatus.WAITING, TicketStatus.WAITING))
        else:
            self.assertEqual(holds, (HoldStatus.EXPIRED, HoldStatus.EXPIRED))
            self.assertEqual(tickets, (TicketStatus.OFFERED, TicketStatus.WAITING))
        self.assertLessEqual(confirm_reads, 1, "confirm() read the clock more than once")

    def test_settling_a_shared_deadline_is_all_or_nothing(self):
        engine = self.engine
        first = engine.hold(["S01"], "owner-a", 10)
        second = engine.hold(["S02"], "owner-b", 10)
        self.clock.reads.extend([10, 11])
        snapshot = engine.snapshot()   # one call, two observations scripted
        self.assertEqual((snapshot.free, snapshot.held, snapshot.active_holds), (2, 0, 0))
        self.assertEqual(engine.get_hold(first.hold_id).status, HoldStatus.EXPIRED)
        self.assertEqual(engine.get_hold(second.hold_id).status, HoldStatus.EXPIRED)


class BoundaryValidationTests(EngineTestCase):
    def test_rejected_calls_leave_the_engine_untouched_on_a_stepping_clock(self):
        engine, clock = engine_on_boundary(2, start=500)
        with self.assertRaises(InvalidRequest):
            engine.hold(["S99"], "c1", 1_000)
        with self.assertRaises(InvalidRequest):
            engine.wait([], "c1")
        snap = engine.snapshot()
        self.assertEqual((snap.free, snap.held, snap.sold, snap.waiting), (2, 0, 0, 0))


if __name__ == "__main__":
    unittest.main()
