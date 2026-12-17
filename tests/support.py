"""Shared helpers for the referee suite.

The suite is implementation-agnostic: it imports the module named by the
``SEATLOCK_IMPL`` environment variable (default: ``solutions.pickle.engine``)
and only ever touches ``create_engine`` plus the documented engine methods.
"""

from __future__ import annotations

import importlib
import os
import threading
import unittest
from collections import deque
from typing import Callable, Iterable, List, Sequence

from seatlock import (
    HoldStatus,
    ManualClock,
    SeatsUnavailable,
    TicketStatus,
)

IMPL_MODULE = os.environ.get("SEATLOCK_IMPL") or "solutions.pickle.engine"

_loaded = {}


def impl():
    """The implementation module under test."""
    if "module" not in _loaded:
        module = importlib.import_module(IMPL_MODULE)
        if not callable(getattr(module, "create_engine", None)):
            raise RuntimeError(f"{IMPL_MODULE} does not expose create_engine()")
        _loaded["module"] = module
    return _loaded["module"]


def seat_ids(count: int) -> List[str]:
    return [f"S{i:02d}" for i in range(1, count + 1)]


def make_engine(count: int = 4, *, clock=None, offer_ttl_ms=None):
    """Build an engine over ``count`` seats and return ``(engine, clock)``."""
    clock = ManualClock() if clock is None else clock
    kwargs = {"clock": clock}
    if offer_ttl_ms is not None:
        kwargs["offer_ttl_ms"] = offer_ttl_ms
    engine = impl().create_engine(seat_ids(count), **kwargs)
    return engine, clock


class EngineTestCase(unittest.TestCase):
    """Common assertions: every snapshot must satisfy the R7 invariant."""

    def assertInvariant(self, engine) -> None:  # noqa: N802 - unittest naming
        snap = engine.snapshot()
        self.assertEqual(
            snap.free + snap.held + snap.sold,
            snap.capacity,
            f"torn snapshot: {snap}",
        )
        self.assertGreaterEqual(snap.free, 0)
        self.assertGreaterEqual(snap.held, 0)
        self.assertGreaterEqual(snap.sold, 0)

    def assertState(self, engine, *, free=None, held=None, sold=None, active_holds=None,  # noqa: N802
                    waiting=None, offered=None) -> None:
        snap = engine.snapshot()
        self.assertInvariant(engine)
        expected = {
            "free": free,
            "held": held,
            "sold": sold,
            "active_holds": active_holds,
            "waiting": waiting,
            "offered": offered,
        }
        for field, value in expected.items():
            if value is not None:
                self.assertEqual(getattr(snap, field), value, f"snapshot.{field} (snapshot={snap})")


def run_concurrently(functions: Sequence[Callable[[], None]], timeout: float = 30.0):
    """Start every callable at a barrier; return the list of raised exceptions.

    Raises AssertionError if any thread is still alive after ``timeout``
    (i.e. a deadlock), which fails the test as a deadlock rather than a hang.
    """
    barrier = threading.Barrier(len(functions))
    errors: List[BaseException] = []
    errors_lock = threading.Lock()

    def wrap(fn: Callable[[], None]) -> None:
        try:
            barrier.wait(timeout=timeout)
            fn()
        except BaseException as exc:  # noqa: BLE001 - collected and re-raised by the test
            with errors_lock:
                errors.append(exc)

    threads = [threading.Thread(target=wrap, args=(fn,), daemon=True) for fn in functions]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout)
    alive = [thread for thread in threads if thread.is_alive()]
    if alive:
        raise AssertionError(f"deadlock: {len(alive)} thread(s) still running after {timeout}s")
    return errors


def unexpected(errors: Iterable[BaseException], allowed=()) -> List[BaseException]:
    """Errors that are not instances of one of the ``allowed`` exception types."""
    return [exc for exc in errors if not isinstance(exc, tuple(allowed))]


class BoundaryClock:
    """A legal monotonic clock that sits on a deadline boundary (R15).

    It never goes backwards, but it advances 1 ms on **every** observation. A caller
    that reads it once gets one instant; a caller that reads it twice gets two and
    produces timestamps that no single-instant execution could produce. R15 says a
    public call must linearize at one instant, so this clock turns a hidden second
    read into an observable wrong deadline instead of a rare race.

    ``set()``/``advance()`` move the clock without counting as an observation.
    """

    def __init__(self, start_ms: int = 0, step_ms: int = 1) -> None:
        self._t = int(start_ms)
        self._step = int(step_ms)
        self.observations = 0

    def now_ms(self) -> int:
        value = self._t
        self._t += self._step
        self.observations += 1
        return value

    def set(self, ms: int) -> "BoundaryClock":
        self._t = int(ms)
        return self

    def advance(self, ms: int) -> "BoundaryClock":
        self._t += int(ms)
        return self


class ScriptedClock(ManualClock):
    """A clock whose successive observations are scripted in advance.

    Astra's P1 used exactly this shape: ``reads = [9, 9, 10]`` moves the clock to 9
    for the first two observations and to 10 for the third, so an engine that reads
    the clock twice inside one call sweeps at 9 and acts at 10. Every value is
    monotonically non-decreasing, so this is a legal ``now_ms()`` clock.
    """

    def __init__(self, start_ms: int = 0) -> None:
        super().__init__(start_ms)
        self.reads = deque()
        self.observations = 0

    def now_ms(self) -> int:
        if self.reads:
            self.set(self.reads.popleft())
        self.observations += 1
        return super().now_ms()


def derived_counts(engine, capacity: int, hold_ids, ticket_ids):
    """Recompute the R7/R17 counts from public lookups only.

    ``get_hold``/``get_ticket`` are the only source of truth a referee is allowed
    to use, so a snapshot can be checked against the records it claims to describe
    instead of against the identity ``free + held + sold == capacity`` (which a
    permanently empty engine satisfies too). Callers must not move the clock
    between these lookups and the snapshot they compare against.
    """
    held = 0
    sold = 0
    active_holds = 0
    waiting = 0
    offered = 0
    for hold_id in hold_ids:
        record = engine.get_hold(hold_id)
        if record is None:
            continue
        if record.status is HoldStatus.ACTIVE:
            held += len(record.seat_ids)
            active_holds += 1
        elif record.status is HoldStatus.CONFIRMED:
            sold += len(record.seat_ids)
    for ticket_id in ticket_ids:
        record = engine.get_ticket(ticket_id)
        if record is None:
            continue
        if record.status is TicketStatus.OFFERED:
            held += len(record.seat_ids)
            offered += 1
        elif record.status is TicketStatus.ACCEPTED:
            sold += len(record.seat_ids)
        elif record.status is TicketStatus.WAITING:
            waiting += 1
    return {
        "capacity": capacity,
        "free": capacity - held - sold,
        "held": held,
        "sold": sold,
        "active_holds": active_holds,
        "waiting": waiting,
        "offered": offered,
    }


def probe_free_seats(engine, seats, hold_ms: int = 1_000):
    """Ask the engine which seats are really free, one seat at a time.

    A seat the engine says is free must actually be holdable; a seat it says is
    held or sold must refuse a hold. Probe holds are released again, so the engine
    ends in the state it started in -- as long as no waitlist is present (a release
    would trigger a promotion, which is the point of the R8/R9 tests, not this one).
    """
    free = 0
    taken = 0
    probes = []
    for seat in seats:
        try:
            probes.append(engine.hold([seat], "probe", hold_ms))
        except SeatsUnavailable:
            taken += 1
        else:
            free += 1
    for probe in probes:
        engine.release(probe.hold_id)
    return free, taken

