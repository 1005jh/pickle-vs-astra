"""Mutant: never sweeps holds, so a lapsed hold stays usable until someone looks."""

from solutions.pickle.engine import Engine as BaseEngine
from seatlock import DEFAULT_OFFER_TTL_MS


class Engine(BaseEngine):
    def _sweep(self) -> bool:
        # BUG: expired holds are ignored; only the offer path is handled.
        now = self._now()
        changed = False
        for record in self._tickets.values():
            if record.status.value == "offered" and record.expires_at is not None and now >= record.expires_at:
                record.status = type(record.status).EXPIRED
                self._give_back(record.seat_ids, record.ticket_id)
                changed = True
        return changed


def create_engine(seat_ids, *, clock=None, offer_ttl_ms=DEFAULT_OFFER_TTL_MS):
    return Engine(seat_ids, clock=clock, offer_ttl_ms=offer_ttl_ms)
