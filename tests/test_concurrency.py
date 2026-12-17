"""R14: the engine under real thread contention — no overselling, no tearing, no deadlock."""

from __future__ import annotations

import random
import sys
import threading
import unittest

from seatlock import (
    HoldNotFound,
    HoldNotActive,
    HoldExpired,
    IdempotencyConflict,
    InvalidRequest,
    SeatlockError,
    SeatsUnavailable,
    TicketNotFound,
)
from tests.support import EngineTestCase, make_engine, run_concurrently, seat_ids, unexpected

ALLOWED = (
    SeatlockError,
    SeatsUnavailable,
    SeatsUnavailable,
    HoldExpired,
    HoldNotActive,
    HoldNotFound,
    TicketNotFound,
    InvalidRequest,
)


class OversellTests(EngineTestCase):
    def test_single_seat_holds_never_oversell(self):
        engine, _ = make_engine(5)
        seats = [f"S{i:02d}" for i in range(1, 6)]
        winners = []
        winners_lock = threading.Lock()

        def make_worker(seed):
            rng = random.Random(seed)

            def worker():
                order = seats[:]
                rng.shuffle(order)
                for _ in range(10):
                    for seat in order:
                        try:
                            hold = engine.hold([seat], f"c{seed}", 600_000)
                        except SeatsUnavailable:
                            continue
                        with winners_lock:
                            winners.append((hold.hold_id, seat))

            return worker

        errors = run_concurrently([make_worker(seed) for seed in range(10)], timeout=30)
        self.assertEqual(unexpected(errors), [])
        self.assertEqual(len(winners), 5, f"expected exactly 5 winning holds, got {winners}")
        self.assertEqual(len({seat for _, seat in winners}), 5)
        self.assertEqual(len({hold_id for hold_id, _ in winners}), 5)
        self.assertState(engine, held=5, free=0, sold=0, active_holds=5)

    def test_multi_seat_holds_are_atomic_under_contention(self):
        engine, _ = make_engine(10)
        seats = [f"S{i:02d}" for i in range(1, 11)]
        outcomes = {"ok": 0, "busy": 0}
        lock = threading.Lock()

        def make_worker():
            def worker():
                try:
                    engine.hold(seats, "greedy", 600_000)
                except SeatsUnavailable:
                    with lock:
                        outcomes["busy"] += 1
                else:
                    with lock:
                        outcomes["ok"] += 1

            return worker

        errors = run_concurrently([make_worker() for _ in range(20)], timeout=30)
        self.assertEqual(unexpected(errors), [])
        self.assertEqual(outcomes["ok"], 1, f"all-or-nothing broken: {outcomes}")
        self.assertEqual(outcomes["busy"], 19, outcomes)
        self.assertState(engine, held=10, free=0, active_holds=1)

    def test_one_seat_two_greedy_parties(self):
        engine, _ = make_engine(1)
        seat = "S01"
        outcomes = {"ok": 0, "busy": 0}
        lock = threading.Lock()

        def make_worker():
            def worker():
                try:
                    engine.hold([seat], "whoever", 600_000)
                except SeatsUnavailable:
                    with lock:
                        outcomes["busy"] += 1
                else:
                    with lock:
                        outcomes["ok"] += 1

            return worker

        errors = run_concurrently([make_worker() for _ in range(50)], timeout=30)
        self.assertEqual(unexpected(errors), [])
        self.assertEqual(outcomes["ok"], 1, outcomes)


class MixedWorkloadTests(EngineTestCase):
    def test_random_workload_keeps_invariants_and_ends_clean(self):
        engine, clock = make_engine(12, offer_ttl_ms=10_000)
        seats = [f"S{i:02d}" for i in range(1, 13)]
        holds = []
        tickets = []
        ledger_lock = threading.Lock()
        violations = []

        def make_worker(seed):
            rng = random.Random(1_000 + seed)

            def worker():
                for _ in range(60):
                    snap = engine.snapshot()
                    if snap.free + snap.held + snap.sold != snap.capacity:
                        violations.append(snap)
                    action = rng.random()
                    picks = rng.sample(seats, rng.randint(1, 3))
                    try:
                        if action < 0.40:
                            hold = engine.hold(picks, f"c{seed}", 600_000, idempotency_key=f"k{seed}-{rng.randrange(5)}")
                            with ledger_lock:
                                holds.append(hold.hold_id)
                        elif action < 0.60 and holds:
                            with ledger_lock:
                                target = holds[rng.randrange(len(holds))]
                            try:
                                engine.confirm(target)
                            except (HoldExpired, HoldNotActive):
                                pass
                        elif action < 0.75 and holds:
                            with ledger_lock:
                                target = holds[rng.randrange(len(holds))]
                            try:
                                engine.release(target)
                            except InvalidRequest:
                                pass
                        elif action < 0.90:
                            ticket = engine.wait(picks, f"w{seed}", offer_ttl_ms=5_000)
                            with ledger_lock:
                                tickets.append(ticket.ticket_id)
                        elif tickets:
                            with ledger_lock:
                                target = tickets[rng.randrange(len(tickets))]
                            try:
                                engine.accept(target)
                            except (HoldExpired, HoldNotActive):
                                pass
                            else:
                                continue
                            try:
                                engine.decline(target)
                            except (HoldExpired, HoldNotActive):
                                pass
                    except (SeatsUnavailable, IdempotencyConflict):
                        pass

            return worker

        errors = run_concurrently([make_worker(seed) for seed in range(12)], timeout=60)
        self.assertEqual(unexpected(errors, ALLOWED), [], "undocumented exception leaked")
        self.assertEqual(violations, [], "snapshot invariant torn under concurrency")

        # Drain: resolve everything the workers left behind.
        for hold_id in holds:
            try:
                engine.confirm(hold_id)
            except SeatlockError:
                try:
                    engine.release(hold_id)
                except SeatlockError:
                    pass
        for ticket_id in tickets:
            try:
                engine.accept(ticket_id)
            except SeatlockError:
                try:
                    engine.decline(ticket_id)
                except SeatlockError:
                    pass

        final = engine.snapshot()
        self.assertEqual(final.held, 0, f"seats still held after drain: {final}")
        self.assertEqual(final.active_holds, 0, final)
        self.assertEqual(final.waiting, 0, final)
        self.assertEqual(final.offered, 0, final)
        self.assertEqual(final.free + final.sold, final.capacity, final)
        self.assertLessEqual(final.sold, final.capacity)

    def test_concurrent_confirms_of_one_hold_yield_one_reservation(self):
        engine, _ = make_engine(2)
        seat_pair = ["S01", "S02"]
        hold = engine.hold(seat_pair, "c1", 600_000)
        reservations = []
        lock = threading.Lock()

        def make_worker():
            def worker():
                reservation = engine.confirm(hold.hold_id)
                with lock:
                    reservations.append(reservation.reservation_id)

            return worker

        errors = run_concurrently([make_worker() for _ in range(25)], timeout=30)
        self.assertEqual(unexpected(errors), [])
        self.assertEqual(len(set(reservations)), 1, reservations)
        self.assertState(engine, sold=2, held=0)


class PreemptionStressTests(EngineTestCase):
    """Amplify interpreter preemption so that missing locks actually show up.

    CPython's default switch interval is 5 ms, which is long enough that an
    unsynchronised engine looks correct on a small burst: each operation runs
    inside one GIL slice. Shrinking the interval forces a context switch in the
    middle of the read-check-write window, which is exactly where an unlocked
    implementation oversells. A correctly synchronised engine is unaffected.
    """

    def _amplified(self, workers):
        old = None
        if hasattr(sys, "setswitchinterval"):
            old = sys.getswitchinterval()
            sys.setswitchinterval(1e-6)
        try:
            return run_concurrently(workers, timeout=60)
        finally:
            if old is not None:
                sys.setswitchinterval(old)

    def test_oversell_under_amplified_preemption(self):
        engine, _ = make_engine(4)
        seats = [f"S{i:02d}" for i in range(1, 5)]
        violations = []
        violations_lock = threading.Lock()
        wins = [0]

        def make_worker(seed):
            def worker():
                # Hold-and-release churn keeps the seats cycling, so every
                # attempt races over a free seat instead of failing instantly.
                for _ in range(200):
                    for seat in seats:
                        try:
                            hold = engine.hold([seat], f"c{seed}", 600_000)
                        except SeatsUnavailable:
                            continue
                        with violations_lock:
                            wins[0] += 1
                        snap_a = engine.snapshot()
                        snap_b = engine.snapshot()
                        for snap in (snap_a, snap_b):
                            if snap.active_holds > 4 or snap.held > 4 or snap.sold > 0:
                                with violations_lock:
                                    violations.append(snap)
                        engine.release(hold.hold_id)

            return worker

        errors = self._amplified([make_worker(seed) for seed in range(8)])
        self.assertEqual(unexpected(errors), [])
        self.assertEqual(violations[:3], [], f"seat oversold under contention: {violations[:3]}")
        self.assertGreater(wins[0], 0)
        self.assertState(engine, held=0, free=4, sold=0, active_holds=0)

    def test_confirm_and_hold_mix_under_amplified_preemption(self):
        engine, _ = make_engine(6)
        seats = [f"S{i:02d}" for i in range(1, 7)]
        confirmed = []
        confirmed_lock = threading.Lock()
        violations = []

        def make_worker(seed):
            def worker():
                for _ in range(40):
                    for seat in seats:
                        try:
                            hold = engine.hold([seat], f"c{seed}", 600_000)
                        except SeatsUnavailable:
                            continue
                        try:
                            engine.confirm(hold.hold_id)
                        except SeatlockError:
                            continue
                        with confirmed_lock:
                            confirmed.append(seat)
                        snap = engine.snapshot()
                        if snap.free + snap.held + snap.sold != snap.capacity:
                            violations.append(snap)

            return worker

        errors = self._amplified([make_worker(seed) for seed in range(16)])
        self.assertEqual(unexpected(errors), [])
        self.assertEqual(violations, [])
        self.assertEqual(len(confirmed), 6, f"sold {len(confirmed)} of 6 seats")
        self.assertState(engine, sold=6, held=0, free=0)


class ThroughputTests(EngineTestCase):
    def test_large_inventory_burst_finishes(self):
        engine, _ = make_engine(200)
        seats = seat_ids(200)
        confirmed = []
        lock = threading.Lock()

        def make_worker(seed):
            rng = random.Random(seed)

            def worker():
                for _ in range(100):
                    seat = rng.choice(seats)
                    try:
                        hold = engine.hold([seat], f"c{seed}", 600_000)
                    except SeatsUnavailable:
                        continue
                    try:
                        engine.confirm(hold.hold_id)
                        with lock:
                            confirmed.append(seat)
                    except SeatlockError:
                        pass

            return worker

        errors = run_concurrently([make_worker(seed) for seed in range(8)], timeout=60)
        self.assertEqual(unexpected(errors), [])
        snap = engine.snapshot()
        self.assertInvariant(engine)
        self.assertEqual(snap.sold, len(confirmed))
        self.assertGreater(snap.sold, 0)
        self.assertLessEqual(snap.sold, 200)


if __name__ == "__main__":
    unittest.main()
