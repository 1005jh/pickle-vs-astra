"""SeatLock — frozen contract shared by both duelists.

Every implementation (``solutions/pickle``, ``solutions/astra``, or your own)
imports its error types and value objects from this module, and exposes::

    create_engine(seat_ids, *, clock=None, offer_ttl_ms=DEFAULT_OFFER_TTL_MS) -> Engine

The referee suite in ``tests/`` only touches the public surface defined here.
A submission PR must not change the public surface of this module.

Round 2 (SPEC.md v2) adds exactly one thing to the surface: ``Ticket.priority`` and
the matching ``priority`` argument of ``wait()`` (R16). It defaults to 0, so every
Round 1 call keeps its meaning; nothing else here changed.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from enum import Enum
from typing import Iterable, Optional, Tuple

__all__ = [
    "SeatlockError",
    "InvalidRequest",
    "SeatsUnavailable",
    "HoldNotFound",
    "HoldNotActive",
    "HoldExpired",
    "IdempotencyConflict",
    "TicketNotFound",
    "HoldStatus",
    "TicketStatus",
    "Hold",
    "Reservation",
    "Ticket",
    "InventorySnapshot",
    "ManualClock",
    "SystemClock",
    "DEFAULT_OFFER_TTL_MS",
]

DEFAULT_OFFER_TTL_MS = 30_000


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class SeatlockError(Exception):
    """Base class for every error the engine is allowed to raise."""


class InvalidRequest(SeatlockError):
    """The caller passed something the API forbids (bad ids, ttl, state)."""


class SeatsUnavailable(SeatlockError):
    """At least one requested seat is not free right now."""


class HoldNotFound(SeatlockError):
    """No hold with that id exists in this engine."""


class HoldNotActive(SeatlockError):
    """The hold (or offer) exists but is no longer usable."""


class HoldExpired(HoldNotActive):
    """The hold (or offer) lapsed before the caller used it."""


class IdempotencyConflict(SeatlockError):
    """The idempotency key was reused with a different request payload."""


class TicketNotFound(SeatlockError):
    """No waitlist ticket with that id exists in this engine."""


# --------------------------------------------------------------------------- #
# Value objects (frozen: they are point-in-time snapshots, never live handles)
# --------------------------------------------------------------------------- #
class HoldStatus(str, Enum):
    ACTIVE = "active"
    CONFIRMED = "confirmed"
    RELEASED = "released"
    EXPIRED = "expired"


class TicketStatus(str, Enum):
    WAITING = "waiting"
    OFFERED = "offered"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    EXPIRED = "expired"


@dataclass(frozen=True)
class Hold:
    hold_id: str
    seat_ids: Tuple[str, ...]
    customer_id: str
    expires_at: int
    status: HoldStatus


@dataclass(frozen=True)
class Reservation:
    reservation_id: str
    source_kind: str  # "hold" | "ticket"
    source_id: str
    seat_ids: Tuple[str, ...]
    customer_id: str
    confirmed_at: int


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    seat_ids: Tuple[str, ...]
    customer_id: str
    status: TicketStatus
    expires_at: Optional[int]  # offer deadline; None if never offered
    priority: int = 0  # Round 2 (R16): the priority the caller asked for


@dataclass(frozen=True)
class InventorySnapshot:
    capacity: int
    free: int
    held: int
    sold: int
    active_holds: int
    waiting: int
    offered: int


# --------------------------------------------------------------------------- #
# Clocks
# --------------------------------------------------------------------------- #
class ManualClock:
    """Deterministic clock for tests. Time only moves when you move it."""

    def __init__(self, start_ms: int = 0) -> None:
        self._t = int(start_ms)

    def now_ms(self) -> int:
        return self._t

    def advance(self, ms: int) -> "ManualClock":
        self._t += int(ms)
        return self

    def set(self, ms: int) -> "ManualClock":
        self._t = int(ms)
        return self


class SystemClock:
    """Wall clock in epoch milliseconds."""

    def now_ms(self) -> int:
        return int(time.time() * 1000)


def _iter_seat_ids(value: Iterable[str]) -> Tuple[str, ...]:
    """Shared validation helper: iterable of distinct non-empty str -> sorted tuple."""
    if isinstance(value, (str, bytes)):
        raise InvalidRequest("seat_ids must be a collection of seat ids, not a string")
    try:
        items = list(value)
    except TypeError as exc:  # pragma: no cover - defensive
        raise InvalidRequest("seat_ids must be iterable") from exc
    if not items:
        raise InvalidRequest("seat_ids must not be empty")
    seen = set()
    for item in items:
        if not isinstance(item, str) or not item:
            raise InvalidRequest("every seat id must be a non-empty string")
        if item in seen:
            raise InvalidRequest(f"duplicate seat id: {item}")
        seen.add(item)
    return tuple(sorted(items))


def _validate_ttl(ttl_ms: object, name: str = "ttl_ms") -> int:
    if isinstance(ttl_ms, bool) or not isinstance(ttl_ms, int):
        raise InvalidRequest(f"{name} must be an int number of milliseconds")
    if ttl_ms <= 0:
        raise InvalidRequest(f"{name} must be > 0")
    return ttl_ms


def _validate_customer(customer_id: object) -> str:
    if not isinstance(customer_id, str) or not customer_id:
        raise InvalidRequest("customer_id must be a non-empty string")
    return customer_id


def _validate_identifier(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise InvalidRequest(f"{name} must be a non-empty string")
    return value


def _validate_priority(value: object) -> int:
    """Round 2 (R16): priority is any int (negative allowed), but never a bool."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidRequest("priority must be an int (bool is not accepted)")
    return value
