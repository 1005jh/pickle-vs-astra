"""Differential check: does the Round 2 engine behave exactly like the Round 1 one?

Round 2 replaces three linear scans with indexes. A randomised differential run is
the cheapest way to be sure the indexes agree with the scan on every ordering the
public API can produce: both engines get the same clock moves and the same
operations, and after every step the full public state is compared -- snapshot
fields, every hold's status and deadline, every ticket's status and deadline, plus
which exception (if any) each call raised.

    python3 tools/differential.py [--seeds 12] [--steps 300]

Priority is not covered here (Round 1 has no such thing); R16's own tests do that.
"""

from __future__ import annotations

import argparse
import random

from seatlock import ManualClock, SeatlockError
from solutions.pickle import engine as round2
from tools.baseline import round1_engine as round1

SEATS = [f"S{index:02d}" for index in range(1, 9)]


def describe(engine, hold_ids, ticket_ids):
    """Every record the script ever created, read back through the public API.

    Ids come from the values the engines returned, never from their format: the
    referee must not care how an implementation mints them.
    """
    snap = engine.snapshot()
    holds = []
    tickets = []
    for hold_id in hold_ids:
        view = engine.get_hold(hold_id)
        if view is not None:
            holds.append((view.hold_id, view.status.value, view.expires_at))
    for ticket_id in ticket_ids:
        view = engine.get_ticket(ticket_id)
        if view is not None:
            tickets.append((view.ticket_id, view.status.value, view.expires_at))
    return (
        (snap.capacity, snap.free, snap.held, snap.sold, snap.active_holds, snap.waiting, snap.offered),
        tuple(holds),
        tuple(tickets),
    )


class Pair:
    """Two engines driven in lockstep."""

    def __init__(self) -> None:
        self.engines = [
            round1.create_engine(SEATS, clock=ManualClock(), offer_ttl_ms=500),
            round2.create_engine(SEATS, clock=ManualClock(), offer_ttl_ms=500),
        ]
        self.holds = []
        self.tickets = []
        self.step = 0

    def apply(self, label, fn):
        outcomes = []
        for engine in self.engines:
            try:
                outcomes.append(("ok", fn(engine)))
            except SeatlockError as exc:
                outcomes.append((type(exc).__name__, None))
        if outcomes[0][0] != outcomes[1][0]:
            raise SystemExit(
                f"step {self.step}: {label} raised {outcomes[0][0]} on round 1 but "
                f"{outcomes[1][0]} on round 2"
            )
        states = [describe(engine, self.holds, self.tickets) for engine in self.engines]
        if states[0] != states[1]:
            raise SystemExit(
                f"step {self.step}: {label} diverged\n  round 1: {states[0]}\n  round 2: {states[1]}"
            )
        self.step += 1
        return outcomes[0][1]

    def advance(self, ms):
        for engine in self.engines:
            engine._clock.advance(ms)  # the injected ManualClock, identical on both
        self.step += 1

    def set(self, ms):
        for engine in self.engines:
            engine._clock.set(ms)
        self.step += 1


def run(seed: int, steps: int) -> int:
    rng = random.Random(seed)
    pair = Pair()
    for _ in range(steps):
        roll = rng.random()
        if roll < 0.30 or not pair.holds:
            seats = rng.sample(SEATS, rng.randint(1, 3))
            key = f"k{rng.randrange(4)}" if rng.random() < 0.2 else None
            ttl = rng.choice([100, 500, 2_000])
            customer = f"c{rng.randrange(4)}"
            hold_id = pair.apply(
                f"hold({seats},{customer},{ttl},{key})",
                lambda engine: engine.hold(seats, customer, ttl, idempotency_key=key).hold_id,
            )
            if hold_id is not None:
                pair.holds.append(hold_id)
        elif roll < 0.45:
            target = rng.choice(pair.holds)
            pair.apply(f"confirm({target})", lambda engine: engine.confirm(target).reservation_id)
        elif roll < 0.60:
            target = rng.choice(pair.holds)
            pair.apply(f"release({target})", lambda engine: engine.release(target))
        elif roll < 0.85 or not pair.tickets:
            seats = rng.sample(SEATS, rng.randint(1, 3))
            ttl = rng.choice([None, 300, 900])
            customer = f"w{rng.randrange(4)}"
            ticket_id = pair.apply(
                f"wait({seats},{customer},{ttl})",
                lambda engine: engine.wait(seats, customer, offer_ttl_ms=ttl).ticket_id,
            )
            if ticket_id is not None:
                pair.tickets.append(ticket_id)
        elif roll < 0.93:
            target = rng.choice(pair.tickets)
            pair.apply(f"accept({target})", lambda engine: engine.accept(target).reservation_id)
        else:
            target = rng.choice(pair.tickets)
            pair.apply(f"decline({target})", lambda engine: engine.decline(target))

        if rng.random() < 0.45:
            pair.advance(rng.choice([50, 400, 500, 1_000]))
        if rng.random() < 0.05:
            pair.set(rng.randrange(0, 6_000))
    return pair.step


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seeds", type=int, default=12)
    parser.add_argument("--steps", type=int, default=300)
    args = parser.parse_args()

    total = 0
    for seed in range(args.seeds):
        steps = run(seed, args.steps)
        total += steps
        print(f"seed {seed:>3}: {steps:>4} steps identical")
    print(f"\nOK - {total} steps agreed over {args.seeds} seeds")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
