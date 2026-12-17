"""Mutant: multi-seat hold grabs seats one at a time and leaks the ones it got."""

from seatlock import DEFAULT_OFFER_TTL_MS, Hold, HoldStatus, SeatsUnavailable
from solutions.pickle.engine import Engine as BaseEngine


class Engine(BaseEngine):
    def hold(self, seat_ids, customer_id, ttl_ms, idempotency_key=None):
        seats = self._requested_seats(seat_ids)
        made = []
        # BUG: no rollback when a later seat is busy.
        for seat in seats:
            made.append(BaseEngine.hold(self, [seat], customer_id, ttl_ms))
        first = made[0]
        return Hold(
            hold_id=first.hold_id,
            seat_ids=tuple(seats),
            customer_id=customer_id,
            expires_at=first.expires_at,
            status=HoldStatus.ACTIVE,
        )


def create_engine(seat_ids, *, clock=None, offer_ttl_ms=DEFAULT_OFFER_TTL_MS):
    return Engine(seat_ids, clock=clock, offer_ttl_ms=offer_ttl_ms)
