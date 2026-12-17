"""R17 (part 2): the engine must not pay for its history.

Round 1 was correct and slow: every public call walked every hold, every ticket
and (in ``snapshot``) every seat, so a long-lived inventory got slower every minute
it ran. This is the gate that says that is not acceptable, at a size a real venue
would recognise (a 5,000 seat hall, a day of released holds behind it, a queue of
2,000 people).

The gate is a *ratio*, not a wall-clock number: the same operation mix is timed on
a small engine and on a big, history-laden one, and the big one may not be more
than a small constant factor slower. A wall clock alone would just measure the
referee's machine, and any fixed number is either unreachable on a slow box or too
loose to catch a per-call scan on a fast one. (``tools/bench.py`` prints both
engines' absolute numbers for the record.)
"""

from __future__ import annotations

import time
import unittest

from seatlock import ManualClock
from tests.support import EngineTestCase, impl

CAPACITY = 5_000
HISTORY = 5_000
WAITERS = 2_000
ROUNDS = 500           # hold+release+snapshot+get_hold, the ordinary hot path
READS = 2_000          # snapshot/get_hold calls, timed before and after history
PROMOTIONS = 500       # contested-seat hand-overs, the expensive-looking path

#: A big engine may be this many times slower per operation than a small one.
HOT_PATH_RATIO = 8.0
#: Promotions do heap work, so they get a wider factor -- still nothing like a scan.
PROMOTION_RATIO = 20.0
#: Absolute backstop: the whole timed section, even on a generous machine.
BACKSTOP_S = 5.0

SEAT_PREFIX = "S"


def seats_for(count):
    return [f"{SEAT_PREFIX}{index:05d}" for index in range(count)]


class ScaleGateTests(EngineTestCase):
    def small_engine(self):
        clock = ManualClock()
        seats = seats_for(500)
        engine = impl().create_engine(seats, clock=clock, offer_ttl_ms=60_000)
        sample = engine.hold([seats[0]], "sample", 600_000)
        return engine, seats, sample.hold_id

    def big_engine(self):
        """5,000 seats, 5,000 released holds, 2,000 blocked waiters, 2,000 on a hot seat."""
        clock = ManualClock()
        seats = seats_for(CAPACITY)
        engine = impl().create_engine(seats, clock=clock, offer_ttl_ms=60_000)
        sample = engine.hold([seats[0]], "sample", 600_000)

        for index in range(HISTORY):                 # a day of released holds behind us
            hold = engine.hold([seats[index % (CAPACITY - 10) + 5]], "history", 600_000)
            engine.release(hold.hold_id)

        blocked = seats[1_000:1_000 + WAITERS]
        engine.hold(blocked, "block", 600_000)
        tickets = [engine.wait([seat], f"w{index}") for index, seat in enumerate(blocked)]
        self.assertEqual(engine.snapshot().waiting, WAITERS)

        hot = seats[2]                               # one seat, 2,000 people wanting it
        hot_hold = engine.hold([hot], "owner", 600_000)
        hot_tickets = [engine.wait([hot], f"hot{index}") for index in range(WAITERS)]
        self.assertEqual(engine.snapshot().waiting, WAITERS + len(tickets))
        return engine, seats, hot_hold, hot_tickets, sample.hold_id

    @staticmethod
    def run_mix(engine, seats, rounds, sample_id):
        churn = seats[-1]
        started = time.perf_counter()
        for _ in range(rounds):
            hold = engine.hold([churn], "churn", 600_000)
            engine.release(hold.hold_id)
            engine.snapshot()
            engine.get_hold(sample_id)
        return time.perf_counter() - started

    def test_hot_path_does_not_pay_for_history_or_queue_depth(self):
        small, small_seats, small_sample = self.small_engine()
        big, big_seats, hot_hold, hot_tickets, big_sample = self.big_engine()

        self.run_mix(small, small_seats, 50, small_sample)   # warm both up
        self.run_mix(big, big_seats, 50, big_sample)

        t_small = self.run_mix(small, small_seats, ROUNDS, small_sample)
        t_big = self.run_mix(big, big_seats, ROUNDS, big_sample)

        started = time.perf_counter()
        big.release(hot_hold.hold_id)
        for index in range(PROMOTIONS):
            big.decline(hot_tickets[index].ticket_id)
        t_promotions = time.perf_counter() - started

        # Correctness of the workload itself, before the timing is trusted.
        snap = big.snapshot()
        self.assertInvariant(big)
        self.assertEqual(snap.capacity, CAPACITY)
        self.assertEqual(snap.offered, 1, snap)
        self.assertEqual(snap.waiting, WAITERS + WAITERS - PROMOTIONS - 1, snap)
        self.assertEqual((snap.held, snap.active_holds), (WAITERS + 2, 2), snap)

        self.assertLess(
            t_big,
            max(t_small * HOT_PATH_RATIO, 0.05),
            f"the same {ROUNDS} hold/release/snapshot/get_hold rounds took {t_big:.4f}s with "
            f"H={HISTORY} history and W={2 * WAITERS} waiters, but {t_small:.4f}s on a fresh "
            f"engine: each call is paying for the records behind it",
        )
        self.assertLess(
            t_promotions,
            max(t_small * PROMOTION_RATIO * PROMOTIONS / ROUNDS, 0.05),
            f"{PROMOTIONS} contested-seat hand-overs took {t_promotions:.4f}s while a fresh "
            f"engine ran {ROUNDS} mixed rounds in {t_small:.4f}s: promotion is scanning the queue",
        )
        self.assertLess(t_big + t_promotions, BACKSTOP_S)

    def test_history_costs_nothing_to_look_at(self):
        """5,000 dead records behind us; the hot read path must not notice."""
        clock = ManualClock()
        seats = seats_for(500)
        engine = impl().create_engine(seats, clock=clock, offer_ttl_ms=60_000)
        sample = engine.hold([seats[0]], "sample", 600_000).hold_id

        def timed(call, rounds=READS):
            started = time.perf_counter()
            for _ in range(rounds):
                call()
            return time.perf_counter() - started

        timed(engine.snapshot, 50)                   # warm

        small_snapshots = timed(engine.snapshot)
        small_lookups = timed(lambda: engine.get_hold(sample))

        for index in range(HISTORY):
            hold = engine.hold([seats[index % 490 + 5]], "history", 600_000)
            engine.release(hold.hold_id)
        self.assertEqual(engine.snapshot().free, 499)   # 500 seats, 1 sample hold

        big_snapshots = timed(engine.snapshot)
        big_lookups = timed(lambda: engine.get_hold(sample))

        self.assertLess(
            big_snapshots,
            max(small_snapshots * HOT_PATH_RATIO, 0.02),
            f"{READS} snapshot() calls took {big_snapshots:.4f}s with {HISTORY} dead records "
            f"behind them and {small_snapshots:.4f}s without: snapshot is walking history",
        )
        self.assertLess(
            big_lookups,
            max(small_lookups * HOT_PATH_RATIO, 0.02),
            f"{READS} get_hold() calls took {big_lookups:.4f}s with {HISTORY} dead records "
            f"behind them and {small_lookups:.4f}s without: lookups are settling history",
        )

if __name__ == "__main__":
    unittest.main()
