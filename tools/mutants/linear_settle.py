"""Mutant: correct, and pays for its history -- the Round 1 sweep, in the Round 2 engine.

Every call walks every hold and every ticket looking for deadlines. It is exactly
as correct as the reference submission (all functional tests pass); the only thing
wrong with it is that a long-lived inventory gets slower every minute, which is
what R17's scale gate is for.
"""

from typing import List

from seatlock import DEFAULT_OFFER_TTL_MS, HoldStatus, TicketStatus
from solutions.pickle.engine import Engine as BaseEngine


class Engine(BaseEngine):
    def _settle(self, now: int) -> List[str]:
        # BUG: O(H + T) on every public call, including the ones that read only.
        freed: List[str] = []
        for record in list(self._holds.values()):
            if record.status is HoldStatus.ACTIVE and now >= record.expires_at:
                self._free_seats(record.seat_ids, record.hold_id, freed)
                record.status = HoldStatus.EXPIRED
                self._active_holds -= 1
        for record in list(self._tickets.values()):
            if (
                record.status is TicketStatus.OFFERED
                and record.expires_at is not None
                and now >= record.expires_at
            ):
                self._free_seats(record.seat_ids, record.ticket_id, freed)
                record.status = TicketStatus.EXPIRED
                self._offered -= 1
        if freed:
            self._promote(now, freed)
        return freed


def create_engine(seat_ids, *, clock=None, offer_ttl_ms=DEFAULT_OFFER_TTL_MS):
    return Engine(seat_ids, clock=clock, offer_ttl_ms=offer_ttl_ms)
