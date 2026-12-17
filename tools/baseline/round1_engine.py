"""Pickle's Round 1 submission for SeatLock.

Design notes
------------
* One :class:`threading.RLock` guards every mutation and every read. The domain is
  small (a single inventory) and the referee suite is adversarial, so a single
  coarse lock is cheaper than being clever: there is no lock-ordering problem and
  therefore no deadlock, and the snapshot cannot tear.
* Time comes only from the injected clock, so expiry is a pure comparison at the
  moment of observation. Expired holds/offers are reaped by ``_settle()`` which
  every public entry point calls before doing anything else. Nothing is ever
  "waiting for a timer".
* Value objects are frozen copies. Handing out a live record would let a caller
  mutate engine state through a "read".
"""

from __future__ import annotations

import threading
from collections import deque
from typing import Deque, Dict, Iterable, List, Optional, Tuple

from seatlock import (
    DEFAULT_OFFER_TTL_MS,
    Hold,
    HoldExpired,
    HoldNotFound,
    HoldNotActive,
    HoldStatus,
    IdempotencyConflict,
    InvalidRequest,
    InventorySnapshot,
    Reservation,
    SeatlockError,
    SeatsUnavailable,
    SystemClock,
    Ticket,
    TicketNotFound,
    TicketStatus,
    _iter_seat_ids,
    _validate_customer,
    _validate_identifier,
    _validate_ttl,
)

__all__ = ["Engine", "create_engine"]

FREE = "free"
HELD = "held"
SOLD = "sold"


class _HoldRecord:
    __slots__ = ("hold_id", "seat_ids", "customer_id", "expires_at", "status", "reservation")

    def __init__(self, hold_id: str, seat_ids: Tuple[str, ...], customer_id: str, expires_at: int) -> None:
        self.hold_id = hold_id
        self.seat_ids = seat_ids
        self.customer_id = customer_id
        self.expires_at = expires_at
        self.status: HoldStatus = HoldStatus.ACTIVE
        self.reservation: Optional[Reservation] = None

    def view(self) -> Hold:
        return Hold(
            hold_id=self.hold_id,
            seat_ids=self.seat_ids,
            customer_id=self.customer_id,
            expires_at=self.expires_at,
            status=self.status,
        )


class _TicketRecord:
    __slots__ = ("ticket_id", "seat_ids", "customer_id", "status", "expires_at", "offer_ttl_ms", "reservation")

    def __init__(self, ticket_id: str, seat_ids: Tuple[str, ...], customer_id: str, offer_ttl_ms: int) -> None:
        self.ticket_id = ticket_id
        self.seat_ids = seat_ids
        self.customer_id = customer_id
        self.status: TicketStatus = TicketStatus.WAITING
        self.expires_at: Optional[int] = None
        self.offer_ttl_ms = offer_ttl_ms
        self.reservation: Optional[Reservation] = None

    def view(self) -> Ticket:
        return Ticket(
            ticket_id=self.ticket_id,
            seat_ids=self.seat_ids,
            customer_id=self.customer_id,
            status=self.status,
            expires_at=self.expires_at,
        )


class Engine:
    """A single-inventory seat hold / reservation engine."""

    def __init__(
        self,
        seat_ids: Iterable[str],
        clock: Optional[object] = None,
        offer_ttl_ms: int = DEFAULT_OFFER_TTL_MS,
    ) -> None:
        seats = _iter_seat_ids(seat_ids)
        if isinstance(offer_ttl_ms, bool) or not isinstance(offer_ttl_ms, int):
            raise InvalidRequest("offer_ttl_ms must be an int number of milliseconds")
        if offer_ttl_ms <= 0:
            raise InvalidRequest("offer_ttl_ms must be > 0")
        if clock is not None and not callable(getattr(clock, "now_ms", None)):
            raise InvalidRequest("clock must expose now_ms()")

        self._lock = threading.RLock()
        self._clock = clock if clock is not None else SystemClock()
        self._default_offer_ttl_ms = offer_ttl_ms
        self._seats: Tuple[str, ...] = seats
        self._seat_set = frozenset(seats)
        self._state: Dict[str, str] = {seat: FREE for seat in seats}
        self._owner: Dict[str, Optional[str]] = {seat: None for seat in seats}

        self._holds: Dict[str, _HoldRecord] = {}
        self._tickets: Dict[str, _TicketRecord] = {}
        self._queue: Deque[str] = deque()
        self._idem: Dict[str, str] = {}

        self._hold_seq = 0
        self._ticket_seq = 0
        self._reservation_seq = 0

    # ------------------------------------------------------------------ #
    # public API
    # ------------------------------------------------------------------ #
    def hold(
        self,
        seat_ids: Iterable[str],
        customer_id: str,
        ttl_ms: int,
        idempotency_key: Optional[str] = None,
    ) -> Hold:
        seats = self._requested_seats(seat_ids)
        customer = _validate_customer(customer_id)
        ttl = _validate_ttl(ttl_ms)
        key = self._idem_key(idempotency_key)

        with self._lock:
            self._settle()

            if key is not None:
                replay_id = self._idem.get(key)
                if replay_id is not None:
                    record = self._holds[replay_id]
                    same_request = record.customer_id == customer and frozenset(record.seat_ids) == frozenset(seats)
                    if not same_request:
                        raise IdempotencyConflict(
                            f"idempotency key {key!r} was first used for "
                            f"customer={record.customer_id!r} seats={list(record.seat_ids)}"
                        )
                    return record.view()

            now = self._now()
            self._require_free(seats, "hold")

            self._hold_seq += 1
            hold_id = f"h-{self._hold_seq:08d}"
            record = _HoldRecord(hold_id, seats, customer, now + ttl)
            self._holds[hold_id] = record
            self._take(seats, hold_id)
            if key is not None:
                self._idem[key] = hold_id
            return record.view()

    def confirm(self, hold_id: str) -> Reservation:
        hid = _validate_identifier(hold_id, "hold_id")
        with self._lock:
            self._settle()
            record = self._holds.get(hid)
            if record is None:
                raise HoldNotFound(hid)
            if record.status is HoldStatus.CONFIRMED:
                assert record.reservation is not None
                return record.reservation
            if record.status is HoldStatus.EXPIRED:
                raise HoldExpired(f"hold {hid} expired at {record.expires_at}")
            if record.status is HoldStatus.RELEASED:
                raise HoldNotActive(f"hold {hid} was released")

            now = self._now()
            if now >= record.expires_at:  # defensive: _settle() should already have reaped it
                self._reap_hold(record)
                self._pump()
                raise HoldExpired(f"hold {hid} expired at {record.expires_at}")

            for seat in record.seat_ids:
                self._state[seat] = SOLD
            self._reservation_seq += 1
            reservation = Reservation(
                reservation_id=f"r-{self._reservation_seq:08d}",
                source_kind="hold",
                source_id=record.hold_id,
                seat_ids=record.seat_ids,
                customer_id=record.customer_id,
                confirmed_at=now,
            )
            record.status = HoldStatus.CONFIRMED
            record.reservation = reservation
            return reservation

    def release(self, hold_id: str) -> None:
        hid = _validate_identifier(hold_id, "hold_id")
        with self._lock:
            self._settle()
            record = self._holds.get(hid)
            if record is None:
                raise HoldNotFound(hid)
            if record.status in (HoldStatus.RELEASED, HoldStatus.EXPIRED):
                return None
            if record.status is HoldStatus.CONFIRMED:
                raise InvalidRequest(f"hold {hid} is already confirmed; a reservation is not releasable")
            self._give_back(record.seat_ids, record.hold_id)
            record.status = HoldStatus.RELEASED
            self._pump()
            return None

    def wait(
        self,
        seat_ids: Iterable[str],
        customer_id: str,
        offer_ttl_ms: Optional[int] = None,
    ) -> Ticket:
        seats = self._requested_seats(seat_ids)
        customer = _validate_customer(customer_id)
        ttl = self._default_offer_ttl_ms if offer_ttl_ms is None else _validate_ttl(offer_ttl_ms, "offer_ttl_ms")

        with self._lock:
            self._settle()
            self._ticket_seq += 1
            ticket_id = f"t-{self._ticket_seq:08d}"
            record = _TicketRecord(ticket_id, seats, customer, ttl)
            self._tickets[ticket_id] = record
            self._queue.append(ticket_id)
            self._pump()
            return record.view()

    def accept(self, ticket_id: str) -> Reservation:
        tid = _validate_identifier(ticket_id, "ticket_id")
        with self._lock:
            self._settle()
            record = self._tickets.get(tid)
            if record is None:
                raise TicketNotFound(tid)
            if record.status is TicketStatus.ACCEPTED:
                assert record.reservation is not None
                return record.reservation
            if record.status is TicketStatus.EXPIRED:
                raise HoldExpired(f"offer {tid} expired at {record.expires_at}")
            if record.status in (TicketStatus.WAITING, TicketStatus.DECLINED):
                raise HoldNotActive(f"ticket {tid} is {record.status.value}, not offered")

            now = self._now()
            if record.expires_at is not None and now >= record.expires_at:
                self._reap_ticket(record)
                self._pump()
                raise HoldExpired(f"offer {tid} expired at {record.expires_at}")

            for seat in record.seat_ids:
                self._state[seat] = SOLD
            self._reservation_seq += 1
            reservation = Reservation(
                reservation_id=f"r-{self._reservation_seq:08d}",
                source_kind="ticket",
                source_id=record.ticket_id,
                seat_ids=record.seat_ids,
                customer_id=record.customer_id,
                confirmed_at=now,
            )
            record.status = TicketStatus.ACCEPTED
            record.reservation = reservation
            return reservation

    def decline(self, ticket_id: str) -> None:
        tid = _validate_identifier(ticket_id, "ticket_id")
        with self._lock:
            self._settle()
            record = self._tickets.get(tid)
            if record is None:
                raise TicketNotFound(tid)
            if record.status is TicketStatus.OFFERED:
                self._give_back(record.seat_ids, record.ticket_id)
                record.status = TicketStatus.DECLINED
                self._pump()
            elif record.status is TicketStatus.WAITING:
                record.status = TicketStatus.DECLINED
                self._compact_queue()
            return None

    def get_hold(self, hold_id: str) -> Optional[Hold]:
        hid = _validate_identifier(hold_id, "hold_id")
        with self._lock:
            self._settle()
            record = self._holds.get(hid)
            return None if record is None else record.view()

    def get_ticket(self, ticket_id: str) -> Optional[Ticket]:
        tid = _validate_identifier(ticket_id, "ticket_id")
        with self._lock:
            self._settle()
            record = self._tickets.get(tid)
            return None if record is None else record.view()

    def snapshot(self) -> InventorySnapshot:
        with self._lock:
            self._settle()
            counts = {FREE: 0, HELD: 0, SOLD: 0}
            for state in self._state.values():
                counts[state] += 1
            active_holds = sum(1 for record in self._holds.values() if record.status is HoldStatus.ACTIVE)
            waiting = sum(1 for record in self._tickets.values() if record.status is TicketStatus.WAITING)
            offered = sum(1 for record in self._tickets.values() if record.status is TicketStatus.OFFERED)
            return InventorySnapshot(
                capacity=len(self._seats),
                free=counts[FREE],
                held=counts[HELD],
                sold=counts[SOLD],
                active_holds=active_holds,
                waiting=waiting,
                offered=offered,
            )

    # ------------------------------------------------------------------ #
    # internals (all called with the lock held)
    # ------------------------------------------------------------------ #
    def _now(self) -> int:
        return int(self._clock.now_ms())

    def _requested_seats(self, seat_ids: Iterable[str]) -> Tuple[str, ...]:
        seats = _iter_seat_ids(seat_ids)
        unknown = [seat for seat in seats if seat not in self._seat_set]
        if unknown:
            raise InvalidRequest(f"unknown seat id(s): {unknown}")
        return seats

    @staticmethod
    def _idem_key(idempotency_key: Optional[str]) -> Optional[str]:
        if idempotency_key is None:
            return None
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise InvalidRequest("idempotency_key must be None or a non-empty string")
        return idempotency_key

    def _require_free(self, seats: Tuple[str, ...], what: str) -> None:
        busy = [seat for seat in seats if self._state[seat] is not FREE]
        if busy:
            raise SeatsUnavailable(f"{what}: seat(s) {busy} are not free")

    def _take(self, seats: Tuple[str, ...], owner: str) -> None:
        for seat in seats:
            self._state[seat] = HELD
            self._owner[seat] = owner

    def _give_back(self, seats: Tuple[str, ...], owner: str) -> None:
        for seat in seats:
            if self._owner.get(seat) == owner:
                self._state[seat] = FREE
                self._owner[seat] = None

    def _reap_hold(self, record: _HoldRecord) -> None:
        self._give_back(record.seat_ids, record.hold_id)
        record.status = HoldStatus.EXPIRED

    def _reap_ticket(self, record: _TicketRecord) -> None:
        self._give_back(record.seat_ids, record.ticket_id)
        record.status = TicketStatus.EXPIRED

    def _sweep(self) -> bool:
        """Expire anything whose deadline has passed. Returns True if anything changed."""
        now = self._now()
        changed = False
        for record in self._holds.values():
            if record.status is HoldStatus.ACTIVE and now >= record.expires_at:
                self._reap_hold(record)
                changed = True
        for record in self._tickets.values():
            if (
                record.status is TicketStatus.OFFERED
                and record.expires_at is not None
                and now >= record.expires_at
            ):
                self._reap_ticket(record)
                changed = True
        if changed:
            self._compact_queue()
        return changed

    def _compact_queue(self) -> None:
        self._queue = deque(tid for tid in self._queue if self._tickets[tid].status is TicketStatus.WAITING)

    def _settle(self) -> None:
        self._sweep()
        self._pump()

    def _pump(self) -> None:
        """Offer free seats to waiting tickets, head to tail, skipping what does not fit."""
        if not self._queue:
            return
        now = self._now()
        offered_any = False
        for ticket_id in self._queue:
            record = self._tickets[ticket_id]
            if record.status is not TicketStatus.WAITING:
                continue
            if any(self._state[seat] is not FREE for seat in record.seat_ids):
                continue
            record.status = TicketStatus.OFFERED
            record.expires_at = now + record.offer_ttl_ms
            self._take(record.seat_ids, record.ticket_id)
            offered_any = True
        if offered_any:
            self._compact_queue()


def create_engine(
    seat_ids: Iterable[str],
    *,
    clock: Optional[object] = None,
    offer_ttl_ms: int = DEFAULT_OFFER_TTL_MS,
) -> Engine:
    return Engine(seat_ids, clock=clock, offer_ttl_ms=offer_ttl_ms)
