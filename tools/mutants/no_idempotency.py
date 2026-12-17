"""Mutant: accepts idempotency keys but never honours them."""

from seatlock import DEFAULT_OFFER_TTL_MS
from solutions.pickle.engine import Engine as BaseEngine


class Engine(BaseEngine):
    def hold(self, seat_ids, customer_id, ttl_ms, idempotency_key=None):
        return BaseEngine.hold(self, seat_ids, customer_id, ttl_ms, idempotency_key=None)


def create_engine(seat_ids, *, clock=None, offer_ttl_ms=DEFAULT_OFFER_TTL_MS):
    return Engine(seat_ids, clock=clock, offer_ttl_ms=offer_ttl_ms)
