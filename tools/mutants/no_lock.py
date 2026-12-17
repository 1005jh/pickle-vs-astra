"""Mutant: strips the lock (classic "works on my machine" race)."""

import contextlib

from seatlock import DEFAULT_OFFER_TTL_MS
from solutions.pickle.engine import Engine as BaseEngine


class Engine(BaseEngine):
    def __init__(self, seat_ids, clock=None, offer_ttl_ms=DEFAULT_OFFER_TTL_MS):
        super().__init__(seat_ids, clock=clock, offer_ttl_ms=offer_ttl_ms)
        self._lock = contextlib.nullcontext()


def create_engine(seat_ids, *, clock=None, offer_ttl_ms=DEFAULT_OFFER_TTL_MS):
    return Engine(seat_ids, clock=clock, offer_ttl_ms=offer_ttl_ms)
