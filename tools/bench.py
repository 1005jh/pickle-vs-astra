"""Round 1 vs Round 2, on the workloads the rounds are actually judged on.

    python3 tools/bench.py                # full protocol
    python3 tools/bench.py --quick        # ~5x less work, same shape

Segments
--------
``history``   a 5,000-seat hall with a day of released holds behind it: hold+release,
              ``snapshot()`` and ``get_hold()`` on a free seat.
``hot-seat``  one seat, 2,000 people queued for it, 500 hand-overs (release/decline).
``spread``    2,000 waiters each blocked on their own seat, 1,000 seats freed one by one.
``boundary``  a clock that sits on a deadline boundary (``BoundaryClock``), where a
              call that reads the clock twice produces a deadline it cannot justify.
              This segment reports *correctness*, not speed: Round 1's number is wrong.

Both engines are the real submissions: ``solutions/pickle/engine.py`` and the frozen
``tools/baseline/round1_engine.py``.
"""

from __future__ import annotations

import argparse
import time

from seatlock import ManualClock
from solutions.pickle import engine as round2
from tests.support import BoundaryClock
from tools.baseline import round1_engine as round1


def seats_for(count: int):
    return [f"S{index:05d}" for index in range(count)]


def make(mod, seats, clock=None, offer_ttl_ms=60_000):
    return mod.create_engine(seats, clock=clock if clock is not None else ManualClock(), offer_ttl_ms=offer_ttl_ms)


# --------------------------------------------------------------------------- #
# workloads
# --------------------------------------------------------------------------- #
def workload_history(mod, *, capacity=5_000, history=5_000, rounds=2_000):
    seats = seats_for(capacity)
    engine = make(mod, seats)
    sample = engine.hold([seats[4]], "sample", 600_000).hold_id
    for index in range(history):
        hold = engine.hold([seats[index % (capacity - 10) + 5]], "history", 600_000)
        engine.release(hold.hold_id)
    churn = seats[-1]

    started = time.perf_counter()
    for _ in range(rounds):
        hold = engine.hold([churn], "churn", 600_000)
        engine.release(hold.hold_id)
        engine.snapshot()
        engine.get_hold(sample)
    elapsed = time.perf_counter() - started
    return elapsed, rounds, "4 calls/round"


def workload_hot_seat(mod, *, waiters=2_000, rounds=500):
    seats = seats_for(3)
    engine = make(mod, seats)
    hold = engine.hold([seats[0]], "owner", 600_000)
    tickets = [engine.wait([seats[0]], f"w{index}") for index in range(waiters)]

    started = time.perf_counter()
    engine.release(hold.hold_id)
    for index in range(rounds):
        engine.decline(tickets[index].ticket_id)
    elapsed = time.perf_counter() - started
    return elapsed, rounds, f"W={waiters}"


def workload_spread(mod, *, waiters=2_000, rounds=1_000):
    capacity = waiters + 10
    seats = seats_for(capacity)
    engine = make(mod, seats)
    blocked = seats[:waiters]
    holds = {}
    for index, seat in enumerate(blocked):
        holds[seat] = engine.hold([seat], f"o{index}", 600_000)
    tickets = [engine.wait([seat], f"w{index}") for index, seat in enumerate(blocked)]

    started = time.perf_counter()
    for index in range(rounds):
        engine.release(holds[blocked[index]].hold_id)
    elapsed = time.perf_counter() - started
    offered = sum(
        1 for ticket in tickets if engine.get_ticket(ticket.ticket_id).status.value == "offered"
    )
    return elapsed, rounds, f"W={waiters}, offered={offered}"


def boundary_probe(mod):
    """A clock that advances 1 ms per observation: does one call mean one instant?"""
    observations = {}

    clock = BoundaryClock(1_000)
    engine = make(mod, seats_for(3), clock=clock)
    observations["expires_at"] = engine.hold(["S00001"], "c1", 250).expires_at

    # Confirm a hold one millisecond before its own deadline. At the instant the call
    # starts the hold is still valid, so it must be confirmable. An engine that reads
    # the clock twice (settle at t, act at t+1) rejects it as expired.
    clock_b = BoundaryClock(0)
    engine_b = make(mod, seats_for(3), clock=clock_b)
    pending = engine_b.hold(["S00002"], "c2", 1_000)
    clock_b.set(pending.expires_at - 1)
    try:
        engine_b.confirm(pending.hold_id)
        observations["confirm_one_ms_early"] = "accepted"
    except Exception as exc:  # noqa: BLE001 - the exception is the finding
        observations["confirm_one_ms_early"] = f"raised {type(exc).__name__}"

    ok = observations["expires_at"] == 1_250 and observations["confirm_one_ms_early"] == "accepted"
    return observations, ok


# --------------------------------------------------------------------------- #
def run(name, fn, mod, **kwargs):
    try:
        elapsed, units, note = fn(mod, **kwargs)
    except Exception as exc:  # noqa: BLE001 - a benchmark that breaks is a result
        return None, f"raised {type(exc).__name__}: {exc}"
    per_op = elapsed / units * 1_000_000
    return elapsed, f"{elapsed:8.3f}s  ({per_op:9.1f} us/op, {units} ops, {note})"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true", help="smaller workloads")
    args = parser.parse_args()

    scale = 0.2 if args.quick else 1.0
    workloads = [
        ("history", workload_history, {"rounds": max(200, int(2_000 * scale)), "history": max(1_000, int(5_000 * scale))}),
        ("hot-seat", workload_hot_seat, {"waiters": max(200, int(2_000 * scale)), "rounds": max(100, int(500 * scale))}),
        ("spread", workload_spread, {"waiters": max(200, int(2_000 * scale)), "rounds": max(100, int(1_000 * scale))}),
    ]

    print(f"{'workload':<10} {'round 1':<58} {'round 2':<58} speed-up")
    print("-" * 150)
    for name, fn, kwargs in workloads:
        r1_time, r1_note = run(name, fn, round1, **kwargs)
        r2_time, r2_note = run(name, fn, round2, **kwargs)
        if r1_time and r2_time:
            speedup = f"x{r1_time / r2_time:,.0f}"
        else:
            speedup = "-"
        print(f"{name:<10} {r1_note:<58} {r2_note:<58} {speedup}")
    print("-" * 150)

    print("\nboundary clock (one call = one instant; R15)")
    for label, mod in (("round 1", round1), ("round 2", round2)):
        observations, ok = boundary_probe(mod)
        verdict = "ok" if ok else "WRONG"
        print(
            f"  {label:<8} hold(ttl=250) on a clock at 1000 -> expires_at="
            f"{observations['expires_at']} (want 1250); confirm 1 ms before the deadline -> "
            f"{observations['confirm_one_ms_early']} (want accepted)  [{verdict}]"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
