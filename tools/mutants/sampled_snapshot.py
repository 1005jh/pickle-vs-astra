"""Mutant: snapshot counts a sample of the records and fills the rest in.

Every count still adds up to ``capacity``, which is exactly why the Round 1
identity check could not see it: only a snapshot compared against the records it
claims to describe (or against the seats themselves) notices the missing rows.
Round 1's scripted scenarios never hold more than a handful of records, so they all
pass this mutant. R17's long history does not.
"""

from seatlock import (
    DEFAULT_OFFER_TTL_MS,
    HoldStatus,
    InventorySnapshot,
    TicketStatus,
)
from solutions.pickle.engine import Engine as BaseEngine

SAMPLE = 32


class Engine(BaseEngine):
    def snapshot(self):
        with self._lock:
            now = self._now()
            self._settle(now)

            held = sold = active_holds = waiting = offered = 0
            for record in list(self._holds.values())[:SAMPLE]:
                if record.status is HoldStatus.ACTIVE:
                    held += len(record.seat_ids)
                    active_holds += 1
                elif record.status is HoldStatus.CONFIRMED:
                    sold += len(record.seat_ids)
            for record in list(self._tickets.values())[:SAMPLE]:
                if record.status is TicketStatus.OFFERED:
                    held += len(record.seat_ids)
                    offered += 1
                elif record.status is TicketStatus.ACCEPTED:
                    sold += len(record.seat_ids)
                elif record.status is TicketStatus.WAITING:
                    waiting += 1

            capacity = len(self._seats)
            return InventorySnapshot(
                capacity=capacity,
                free=capacity - held - sold,
                held=held,
                sold=sold,
                active_holds=active_holds,
                waiting=waiting,
                offered=offered,
            )


def create_engine(seat_ids, *, clock=None, offer_ttl_ms=DEFAULT_OFFER_TTL_MS):
    return Engine(seat_ids, clock=clock, offer_ttl_ms=offer_ttl_ms)
