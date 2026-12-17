"""Mutant: snapshot derives `held` from active holds only, forgetting offer seats."""

from seatlock import DEFAULT_OFFER_TTL_MS, HoldStatus, InventorySnapshot
from solutions.pickle.engine import Engine as BaseEngine


class Engine(BaseEngine):
    def snapshot(self):
        snap = BaseEngine.snapshot(self)
        with self._lock:
            held = sum(len(r.seat_ids) for r in self._holds.values() if r.status is HoldStatus.ACTIVE)
        return InventorySnapshot(
            capacity=snap.capacity,
            free=snap.free,
            held=held,
            sold=snap.sold,
            active_holds=snap.active_holds,
            waiting=snap.waiting,
            offered=snap.offered,
        )


def create_engine(seat_ids, *, clock=None, offer_ttl_ms=DEFAULT_OFFER_TTL_MS):
    return Engine(seat_ids, clock=clock, offer_ttl_ms=offer_ttl_ms)
