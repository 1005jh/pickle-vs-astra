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
from typing import Callable, Iterable, List, Sequence, Tuple

from seatlock import DEFAULT_OFFER_TTL_MS, ManualClock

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
