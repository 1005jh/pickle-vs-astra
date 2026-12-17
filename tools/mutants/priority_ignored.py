"""Mutant: accepts ``priority``, validates it, then queues everyone FIFO anyway."""

from seatlock import DEFAULT_OFFER_TTL_MS
from solutions.pickle.engine import Engine as BaseEngine


class Engine(BaseEngine):
    def wait(self, seat_ids, customer_id, offer_ttl_ms=None, priority=0):
        # BUG: the priority never reaches the queue order (and never reaches the
        # ticket either), so a 100 lands behind a 0 that arrived first.
        return BaseEngine.wait(self, seat_ids, customer_id, offer_ttl_ms, 0)


def create_engine(seat_ids, *, clock=None, offer_ttl_ms=DEFAULT_OFFER_TTL_MS):
    return Engine(seat_ids, clock=clock, offer_ttl_ms=offer_ttl_ms)
