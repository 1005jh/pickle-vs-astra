"""R16: priority waitlist -- higher priority first, strict FIFO inside a priority.

Round 1's queue was a bare ``deque``: one order, no way to say "this one matters
more". R16 adds ``wait(..., priority=0)`` and keeps the old contract intact -- the
default is 0, so every Round 1 call means exactly what it meant before.
"""

from __future__ import annotations

import unittest

from seatlock import (
    HoldNotActive,
    InvalidRequest,
    TicketStatus,
)
from tests.support import EngineTestCase, make_engine


class PriorityValidationTests(EngineTestCase):
    def setUp(self):
        self.engine, self.clock = make_engine(3, offer_ttl_ms=500)

    def test_priority_must_be_an_int(self):
        for bad in (True, False, 1.0, 2.5, "1", None, [1], object()):
            with self.subTest(priority=bad):
                with self.assertRaises(InvalidRequest):
                    self.engine.wait(["S01"], "c1", priority=bad)
        self.assertState(self.engine, waiting=0, offered=0, held=0)

    def test_default_priority_is_zero(self):
        ticket = self.engine.wait(["S01"], "c1")
        self.assertEqual(ticket.priority, 0)

    def test_priority_is_recorded_on_the_ticket(self):
        self.engine.hold(["S01"], "c1", 10_000)
        waiting = self.engine.wait(["S01"], "c2", priority=7)
        self.assertEqual(waiting.priority, 7)
        self.assertEqual(self.engine.get_ticket(waiting.ticket_id).priority, 7)

    def test_any_int_is_accepted_including_negative(self):
        self.engine.hold(["S01"], "c1", 10_000)
        self.engine.hold(["S02"], "c1", 10_000)
        low = self.engine.wait(["S01"], "c2", priority=-5)
        high = self.engine.wait(["S02"], "c3", priority=10 ** 9)
        self.assertEqual((low.priority, high.priority), (-5, 10 ** 9))
        self.assertState(self.engine, waiting=2)

    def test_rejected_priority_leaves_no_ticket_behind(self):
        with self.assertRaises(InvalidRequest):
            self.engine.wait(["S01"], "c1", priority=1.5)
        self.assertState(self.engine, waiting=0, offered=0)
        ticket = self.engine.wait(["S01"], "c1")
        self.assertEqual(ticket.status, TicketStatus.OFFERED)


class PriorityOrderTests(EngineTestCase):
    def setUp(self):
        self.engine, self.clock = make_engine(3, offer_ttl_ms=500)

    def test_higher_priority_jumps_ahead_of_an_earlier_waiter(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        early = self.engine.wait(["S01"], "c2")
        late = self.engine.wait(["S01"], "c3", priority=5)
        self.engine.release(hold.hold_id)
        self.assertEqual(self.engine.get_ticket(late.ticket_id).status, TicketStatus.OFFERED)
        self.assertEqual(self.engine.get_ticket(early.ticket_id).status, TicketStatus.WAITING)
        self.assertState(self.engine, offered=1, waiting=1, held=1)

    def test_equal_priority_is_strict_fifo(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        first = self.engine.wait(["S01"], "c2", priority=3)
        second = self.engine.wait(["S01"], "c3", priority=3)
        third = self.engine.wait(["S01"], "c4", priority=3)
        self.engine.release(hold.hold_id)
        self.assertEqual(self.engine.get_ticket(first.ticket_id).status, TicketStatus.OFFERED)
        self.assertEqual(self.engine.get_ticket(second.ticket_id).status, TicketStatus.WAITING)
        self.assertEqual(self.engine.get_ticket(third.ticket_id).status, TicketStatus.WAITING)
        # and the queue keeps draining in that order as offers lapse
        self.clock.advance(500)
        self.assertEqual(self.engine.get_ticket(second.ticket_id).status, TicketStatus.OFFERED)
        self.assertEqual(self.engine.get_ticket(third.ticket_id).status, TicketStatus.WAITING)

    def test_default_priority_served_before_a_negative_priority(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        negative = self.engine.wait(["S01"], "c2", priority=-1)
        default = self.engine.wait(["S01"], "c3")
        self.engine.release(hold.hold_id)
        self.assertEqual(self.engine.get_ticket(default.ticket_id).status, TicketStatus.OFFERED)
        self.assertEqual(self.engine.get_ticket(negative.ticket_id).status, TicketStatus.WAITING)

    def test_priority_only_orders_tickets_that_want_the_same_seat(self):
        first = self.engine.hold(["S01"], "c1", 10_000)
        second = self.engine.hold(["S02"], "c1", 10_000)
        for_s1 = self.engine.wait(["S01"], "c2")
        for_s2 = self.engine.wait(["S02"], "c3", priority=9)
        self.engine.release(first.hold_id)
        self.assertEqual(self.engine.get_ticket(for_s1.ticket_id).status, TicketStatus.OFFERED)
        self.assertEqual(self.engine.get_ticket(for_s2.ticket_id).status, TicketStatus.WAITING)
        self.engine.release(second.hold_id)
        self.assertEqual(self.engine.get_ticket(for_s2.ticket_id).status, TicketStatus.OFFERED)

    def test_a_high_priority_ticket_that_does_not_fit_is_still_skipped(self):
        blocker = self.engine.hold(["S02"], "c1", 10_000)
        wide = self.engine.wait(["S01", "S02"], "c2", priority=100)
        narrow = self.engine.wait(["S01"], "c3")
        # S01 is free and the high-priority ticket needs S02 as well: R9's skip rule
        # still applies, so the low-priority ticket gets the seat it fits in.
        self.assertEqual(self.engine.get_ticket(wide.ticket_id).status, TicketStatus.WAITING)
        self.assertEqual(self.engine.get_ticket(narrow.ticket_id).status, TicketStatus.OFFERED)
        self.engine.release(blocker.hold_id)
        # Still no room: S01 is held by narrow's offer.
        self.assertEqual(self.engine.get_ticket(wide.ticket_id).status, TicketStatus.WAITING)
        self.engine.decline(narrow.ticket_id)
        self.assertEqual(self.engine.get_ticket(wide.ticket_id).status, TicketStatus.OFFERED)
        self.assertState(self.engine, held=2, offered=1, waiting=0)

    def test_one_event_can_still_offer_a_high_and_a_low_priority_ticket(self):
        hold = self.engine.hold(["S01", "S02"], "c1", 10_000)
        low = self.engine.wait(["S01"], "c2")
        high = self.engine.wait(["S02"], "c3", priority=4)
        self.engine.release(hold.hold_id)
        self.assertEqual(self.engine.get_ticket(high.ticket_id).status, TicketStatus.OFFERED)
        self.assertEqual(self.engine.get_ticket(low.ticket_id).status, TicketStatus.OFFERED)
        self.assertState(self.engine, offered=2, waiting=0, held=2)

    def test_priority_waiter_gets_the_seat_when_a_hold_expires(self):
        self.engine.hold(["S01"], "c1", 300)
        early = self.engine.wait(["S01"], "c2")
        late = self.engine.wait(["S01"], "c3", priority=2)
        self.clock.set(300)
        self.assertEqual(self.engine.get_ticket(late.ticket_id).status, TicketStatus.OFFERED)
        self.assertEqual(self.engine.get_ticket(early.ticket_id).status, TicketStatus.WAITING)

    def test_priority_waiter_is_served_after_a_decline(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        early = self.engine.wait(["S01"], "c2")
        late = self.engine.wait(["S01"], "c3", priority=1)
        self.engine.release(hold.hold_id)
        self.assertEqual(self.engine.get_ticket(late.ticket_id).status, TicketStatus.OFFERED)
        self.engine.decline(late.ticket_id)
        self.assertEqual(self.engine.get_ticket(early.ticket_id).status, TicketStatus.OFFERED)
        self.assertState(self.engine, offered=1, waiting=0, held=1)

    def test_priority_does_not_sell_or_skip_accept_rules(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        late = self.engine.wait(["S01"], "c3", priority=2)
        with self.assertRaises(HoldNotActive):
            self.engine.accept(late.ticket_id)
        self.engine.release(hold.hold_id)
        reservation = self.engine.accept(late.ticket_id)
        self.assertEqual(reservation.source_id, late.ticket_id)
        self.assertState(self.engine, sold=1, held=0, waiting=0, offered=0)


class WaitlistChurnTests(EngineTestCase):
    """The queue keeps its order under thousands of arrivals and departures."""

    def test_promotion_order_survives_a_long_queue_of_declines(self):
        engine, clock = make_engine(3, offer_ttl_ms=500)
        hold = engine.hold(["S01"], "c1", 10_000)
        tickets = [engine.wait(["S01"], f"w{index}") for index in range(1_500)]
        self.assertEqual(engine.snapshot().waiting, 1_500)

        for ticket in tickets[:1_400]:
            engine.decline(ticket.ticket_id)
        self.assertEqual(engine.snapshot().waiting, 100)

        engine.release(hold.hold_id)
        self.assertEqual(engine.get_ticket(tickets[1_400].ticket_id).status, TicketStatus.OFFERED)
        self.assertState(engine, offered=1, waiting=99, held=1)

        clock.advance(500)   # the offer lapses, the next survivor takes it
        self.assertEqual(engine.get_ticket(tickets[1_401].ticket_id).status, TicketStatus.OFFERED)

    def test_high_priority_survives_a_churned_queue(self):
        engine, clock = make_engine(2, offer_ttl_ms=500)
        hold = engine.hold(["S01"], "c1", 10_000)
        crowd = [engine.wait(["S01"], f"w{index}") for index in range(800)]
        for ticket in crowd[:700]:
            engine.decline(ticket.ticket_id)
        vip = engine.wait(["S01"], "vip", priority=50)
        engine.release(hold.hold_id)
        self.assertEqual(engine.get_ticket(vip.ticket_id).status, TicketStatus.OFFERED)
        self.assertState(engine, offered=1, waiting=100, held=1)


class PriorityBackwardCompatibilityTests(EngineTestCase):
    """Round 1 callers pass no priority; their queue order must not change."""

    def setUp(self):
        self.engine, self.clock = make_engine(4, offer_ttl_ms=500)

    def test_round_one_call_shape_still_ranks_by_arrival(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        tickets = [self.engine.wait(["S01"], f"c{i}") for i in range(2, 6)]
        self.engine.release(hold.hold_id)
        statuses = [self.engine.get_ticket(t.ticket_id).status for t in tickets]
        self.assertEqual(
            statuses,
            [TicketStatus.OFFERED, TicketStatus.WAITING, TicketStatus.WAITING, TicketStatus.WAITING],
        )

    def test_positional_offer_ttl_still_works_beside_priority(self):
        self.engine.hold(["S01"], "c1", 100)
        ticket = self.engine.wait(["S01"], "c2", 50, priority=3)
        self.clock.set(100)
        offered = self.engine.get_ticket(ticket.ticket_id)
        self.assertEqual((offered.status, offered.expires_at), (TicketStatus.OFFERED, 150))


if __name__ == "__main__":
    unittest.main()
