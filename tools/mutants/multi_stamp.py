"""Mutant: the call settles at one instant and stamps its own work at another.

This is Round 1's P1 shape: ``_settle()`` read the clock for itself and the caller
read it again, so on a clock sitting on a deadline boundary a single "atomic" call
could reap a hold whose deadline it had not yet reached and then hand the seat out.
"""

from seatlock import DEFAULT_OFFER_TTL_MS
from solutions.pickle.engine import Engine as BaseEngine


class Engine(BaseEngine):
    def _settle(self, now):
        # BUG: ignores the caller's instant and takes a fresh reading.
        return BaseEngine._settle(self, int(self._clock.now_ms()))


def create_engine(seat_ids, *, clock=None, offer_ttl_ms=DEFAULT_OFFER_TTL_MS):
    return Engine(seat_ids, clock=clock, offer_ttl_ms=offer_ttl_ms)
