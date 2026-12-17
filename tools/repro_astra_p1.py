"""Astra's Round 1 review reproducer (P1), kept as a runnable artefact.

    python3 tools/repro_astra_p1.py solutions.pickle.engine
    python3 tools/repro_astra_p1.py tools.baseline.round1_engine

The script is the one published in ``reviews/astra.md`` (origin/astra/round-1) with
one change: the engine module comes from ``argv`` and ``seatlock`` is imported from
the repository root, so it runs here unchanged. Its clock answers with a scripted
sequence of observations, which is legal: every value is monotonically
non-decreasing.

Two holds share the deadline 10. ``older`` wants both seats, ``younger`` wants one.
``confirm(first)`` starts at 9 while a second reading inside the same call lands on
10. Either linearization is legitimate; what is not legitimate is the third state --
only A freed, ``older`` skipped, ``younger`` served -- because it reorders the queue
around a simultaneous deadline.

Round 1: ``expired expired expired waiting offered``   (queue reordered -- P1)
Round 2: ``confirmed confirmed expired waiting waiting`` (legal: confirmed at 9)
"""

from __future__ import annotations

import sys
from collections import deque
from importlib import import_module

from seatlock import HoldExpired, HoldStatus, ManualClock, TicketStatus


class BoundaryClock(ManualClock):
    def __init__(self):
        super().__init__()
        self.reads = deque()

    def now_ms(self):
        if self.reads:
            self.set(self.reads.popleft())
        return super().now_ms()


def main(module_name: str) -> int:
    clock = BoundaryClock()
    engine = import_module(module_name).create_engine(["A", "B"], clock=clock)
    a = engine.hold(["A"], "owner-a", 10)
    b = engine.hold(["B"], "owner-b", 10)
    assert a.expires_at == b.expires_at == 10, (a.expires_at, b.expires_at)
    older = engine.wait(["A", "B"], "older")
    younger = engine.wait(["A"], "younger")
    assert older.status == younger.status == TicketStatus.WAITING, (older, younger)

    clock.reads.extend([9, 9, 10])
    try:
        reservation = engine.confirm(a.hold_id)
    except HoldExpired:
        result = "expired"
    else:
        result = "confirmed"
        assert reservation.confirmed_at < 10, reservation.confirmed_at

    clock.reads.clear()
    clock.set(10)
    hold_a, hold_b = engine.get_hold(a.hold_id), engine.get_hold(b.hold_id)
    ticket_older, ticket_younger = engine.get_ticket(older.ticket_id), engine.get_ticket(younger.ticket_id)
    print(result, hold_a.status.value, hold_b.status.value, ticket_older.status.value, ticket_younger.status.value)

    if result == "expired":
        assert hold_a.status == hold_b.status == HoldStatus.EXPIRED
        assert (ticket_older.status, ticket_younger.status) == (TicketStatus.OFFERED, TicketStatus.WAITING)
    else:
        assert hold_a.status == HoldStatus.CONFIRMED and hold_b.status == HoldStatus.EXPIRED
        assert ticket_older.status == ticket_younger.status == TicketStatus.WAITING
    print("OK - no queue reorder around the simultaneous deadline")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "solutions.pickle.engine"))
