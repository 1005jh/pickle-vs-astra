"""Mutant: expired holds are never reaped -- only offers are."""

import heapq
from typing import List

from seatlock import DEFAULT_OFFER_TTL_MS, TicketStatus
from solutions.pickle.engine import Engine as BaseEngine


class Engine(BaseEngine):
    def _settle(self, now: int) -> List[str]:
        # BUG: the hold deadline heap is left alone, so a lapsed hold keeps its
        # seats until somebody asks about that specific hold.
        freed: List[str] = []
        offers = self._offer_deadlines
        while offers and offers[0][0] <= now:
            deadline, _seq, ticket_id = heapq.heappop(offers)
            record = self._tickets.get(ticket_id)
            if (
                record is None
                or record.status is not TicketStatus.OFFERED
                or record.expires_at != deadline
            ):
                continue
            self._free_seats(record.seat_ids, record.ticket_id, freed)
            record.status = TicketStatus.EXPIRED
            self._offered -= 1
        if freed:
            self._promote(now, freed)
        return freed


def create_engine(seat_ids, *, clock=None, offer_ttl_ms=DEFAULT_OFFER_TTL_MS):
    return Engine(seat_ids, clock=clock, offer_ttl_ms=offer_ttl_ms)
