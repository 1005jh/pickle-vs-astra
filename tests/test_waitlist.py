"""R8/R9/R10/R11: FIFO waitlist, deterministic promotion, offers, accept/decline."""

from __future__ import annotations

import unittest

from seatlock import (
    HoldExpired,
    HoldNotActive,
    SeatsUnavailable,
    TicketNotFound,
    TicketStatus,
)
from tests.support import EngineTestCase, make_engine


class WaitRegistrationTests(EngineTestCase):
    def setUp(self):
        self.engine, self.clock = make_engine(3, offer_ttl_ms=500)

    def test_waiting_ticket_shape_and_counts(self):
        self.engine.hold(["S01"], "c1", 10_000)
        ticket = self.engine.wait(["S01"], "c2")
        self.assertTrue(isinstance(ticket.ticket_id, str) and ticket.ticket_id)
        self.assertEqual(tuple(ticket.seat_ids), ("S01",))
        self.assertEqual(ticket.customer_id, "c2")
        self.assertEqual(ticket.status, TicketStatus.WAITING)
        self.assertIsNone(ticket.expires_at)
        self.assertState(self.engine, held=1, waiting=1, offered=0, sold=0)

    def test_wait_on_free_seats_offers_immediately(self):
        ticket = self.engine.wait(["S02"], "c1")
        self.assertEqual(ticket.status, TicketStatus.OFFERED)
        self.assertEqual(ticket.expires_at, self.clock.now_ms() + 500)
        self.assertState(self.engine, held=1, offered=1, waiting=0, sold=0)

    def test_wait_never_sells(self):
        self.engine.wait(["S01"], "c1")
        self.assertState(self.engine, sold=0, free=2, held=1, offered=1)

    def test_unknown_ticket_lookups(self):
        self.assertIsNone(self.engine.get_ticket("nope"))
        with self.assertRaises(TicketNotFound):
            self.engine.accept("nope")
        with self.assertRaises(TicketNotFound):
            self.engine.decline("nope")


class PromotionTests(EngineTestCase):
    def setUp(self):
        self.engine, self.clock = make_engine(3, offer_ttl_ms=500)

    def test_release_promotes_the_waiter(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        ticket = self.engine.wait(["S01"], "c2")
        self.engine.release(hold.hold_id)
        promoted = self.engine.get_ticket(ticket.ticket_id)
        self.assertEqual(promoted.status, TicketStatus.OFFERED)
        self.assertEqual(promoted.expires_at, self.clock.now_ms() + 500)
        self.assertState(self.engine, held=1, offered=1, waiting=0, free=2)

    def test_fifo_order_is_kept(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        first = self.engine.wait(["S01"], "c2")
        second = self.engine.wait(["S01"], "c3")
        self.engine.release(hold.hold_id)
        self.assertEqual(self.engine.get_ticket(first.ticket_id).status, TicketStatus.OFFERED)
        self.assertEqual(self.engine.get_ticket(second.ticket_id).status, TicketStatus.WAITING)
        self.assertState(self.engine, offered=1, waiting=1)

    def test_expired_offer_rolls_over_to_the_next_waiter(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        first = self.engine.wait(["S01"], "c2")
        second = self.engine.wait(["S01"], "c3")
        self.engine.release(hold.hold_id)
        self.clock.advance(500)  # first offer lapses exactly now
        self.assertEqual(self.engine.get_ticket(first.ticket_id).status, TicketStatus.EXPIRED)
        self.assertEqual(self.engine.get_ticket(second.ticket_id).status, TicketStatus.OFFERED)
        self.assertState(self.engine, held=1, offered=1, waiting=0, sold=0)

    def test_unsatisfiable_ticket_is_skipped_not_removed(self):
        blocking = self.engine.hold(["S02"], "c1", 10_000)
        wide = self.engine.wait(["S01", "S02"], "c2")
        narrow = self.engine.wait(["S01"], "c3")
        self.assertEqual(self.engine.get_ticket(wide.ticket_id).status, TicketStatus.WAITING)
        self.assertEqual(self.engine.get_ticket(narrow.ticket_id).status, TicketStatus.OFFERED)
        self.engine.release(blocking.hold_id)
        # S01 is held by narrow's offer, so wide still cannot go.
        self.assertEqual(self.engine.get_ticket(wide.ticket_id).status, TicketStatus.WAITING)
        self.engine.decline(narrow.ticket_id)
        self.assertEqual(self.engine.get_ticket(wide.ticket_id).status, TicketStatus.OFFERED)
        self.assertState(self.engine, held=2, offered=1, waiting=0)

    def test_one_event_can_offer_several_tickets(self):
        hold = self.engine.hold(["S01", "S02"], "c1", 10_000)
        first = self.engine.wait(["S01"], "c2")
        second = self.engine.wait(["S02"], "c3")
        self.engine.release(hold.hold_id)
        self.assertEqual(self.engine.get_ticket(first.ticket_id).status, TicketStatus.OFFERED)
        self.assertEqual(self.engine.get_ticket(second.ticket_id).status, TicketStatus.OFFERED)
        self.assertState(self.engine, held=2, offered=2, waiting=0)

    def test_offer_blocks_direct_holds(self):
        self.engine.wait(["S01"], "c1")
        with self.assertRaises(SeatsUnavailable):
            self.engine.hold(["S01"], "c2", 10_000)
        self.assertState(self.engine, held=1, offered=1)

    def test_hold_expiry_promotes_waiter_without_an_explicit_release(self):
        self.engine.hold(["S01"], "c1", 300)
        ticket = self.engine.wait(["S01"], "c2")
        self.clock.set(300)
        self.assertEqual(self.engine.get_ticket(ticket.ticket_id).status, TicketStatus.OFFERED)
        self.assertState(self.engine, held=1, offered=1, free=2)


class AcceptDeclineTests(EngineTestCase):
    def setUp(self):
        self.engine, self.clock = make_engine(3, offer_ttl_ms=500)

    def test_accept_turns_offer_into_reservation(self):
        self.clock.set(1_000)
        ticket = self.engine.wait(["S01", "S02"], "c1")
        self.clock.set(1_200)
        reservation = self.engine.accept(ticket.ticket_id)
        self.assertEqual(reservation.source_kind, "ticket")
        self.assertEqual(reservation.source_id, ticket.ticket_id)
        self.assertEqual(tuple(reservation.seat_ids), ("S01", "S02"))
        self.assertEqual(reservation.customer_id, "c1")
        self.assertEqual(reservation.confirmed_at, 1_200)
        self.assertEqual(self.engine.get_ticket(ticket.ticket_id).status, TicketStatus.ACCEPTED)
        self.assertState(self.engine, sold=2, held=0, offered=0, free=1)

    def test_accept_is_idempotent(self):
        ticket = self.engine.wait(["S01"], "c1")
        first = self.engine.accept(ticket.ticket_id)
        second = self.engine.accept(ticket.ticket_id)
        self.assertEqual(first.reservation_id, second.reservation_id)
        self.assertEqual(first, second)
        self.assertState(self.engine, sold=1)

    def test_accept_waiting_ticket_is_not_active(self):
        self.engine.hold(["S01"], "c1", 10_000)
        ticket = self.engine.wait(["S01"], "c2")
        with self.assertRaises(HoldNotActive):
            self.engine.accept(ticket.ticket_id)

    def test_accept_expired_offer(self):
        ticket = self.engine.wait(["S01"], "c1")
        self.clock.advance(500)
        with self.assertRaises(HoldExpired):
            self.engine.accept(ticket.ticket_id)
        self.assertState(self.engine, sold=0, free=3, held=0)

    def test_decline_offered_ticket_frees_seats_and_promotes_next(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        first = self.engine.wait(["S01"], "c2")
        second = self.engine.wait(["S01"], "c3")
        self.engine.release(hold.hold_id)
        self.assertIsNone(self.engine.decline(first.ticket_id))
        self.assertEqual(self.engine.get_ticket(first.ticket_id).status, TicketStatus.DECLINED)
        self.assertEqual(self.engine.get_ticket(second.ticket_id).status, TicketStatus.OFFERED)
        self.assertState(self.engine, held=1, offered=1, waiting=0)

    def test_decline_waiting_ticket_leaves_the_queue(self):
        hold = self.engine.hold(["S01"], "c1", 10_000)
        ticket = self.engine.wait(["S01"], "c2")
        self.assertIsNone(self.engine.decline(ticket.ticket_id))
        self.engine.release(hold.hold_id)
        self.assertEqual(self.engine.get_ticket(ticket.ticket_id).status, TicketStatus.DECLINED)
        self.assertState(self.engine, free=3, held=0, offered=0, waiting=0)

    def test_decline_is_idempotent(self):
        ticket = self.engine.wait(["S01"], "c1")
        self.engine.decline(ticket.ticket_id)
        self.assertIsNone(self.engine.decline(ticket.ticket_id))
        with self.assertRaises(HoldNotActive):
            self.engine.accept(ticket.ticket_id)
        self.assertState(self.engine, free=3, held=0)

    def test_per_ticket_offer_ttl_override(self):
        self.engine.hold(["S01"], "c1", 100)
        ticket = self.engine.wait(["S01"], "c2", offer_ttl_ms=50)
        self.clock.set(100)
        offered = self.engine.get_ticket(ticket.ticket_id)
        self.assertEqual(offered.status, TicketStatus.OFFERED)
        self.assertEqual(offered.expires_at, 150)
        self.clock.set(150)
        self.assertEqual(self.engine.get_ticket(ticket.ticket_id).status, TicketStatus.EXPIRED)

    def test_accepted_ticket_is_not_redeclinable(self):
        ticket = self.engine.wait(["S01"], "c1")
        reservation = self.engine.accept(ticket.ticket_id)
        self.assertIsNone(self.engine.decline(ticket.ticket_id))
        self.assertEqual(self.engine.accept(ticket.ticket_id).reservation_id, reservation.reservation_id)
        self.assertState(self.engine, sold=1)


if __name__ == "__main__":
    unittest.main()
