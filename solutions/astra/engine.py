"""SeatLock: one linearization lock, deadline heap, and blocked-seat wait index.

Only free seats are allocatable. Every allocation, expiry, and state transition
runs under the same lock using one injected timestamp. Historical value objects
are immutable; replacing a record never changes a previously returned object.
A waiting ticket watches one unavailable seat. It cannot become eligible until
that seat is freed. Recheck affected tickets in registration order, preserving
FIFO-with-skip without rescanning unrelated waiters or historical records.
"""
from dataclasses import replace
from heapq import heappop, heappush
from itertools import count
from threading import Lock

from seatlock import (
    DEFAULT_OFFER_TTL_MS, Hold, HoldExpired, HoldNotActive, HoldNotFound,
    HoldStatus, IdempotencyConflict, InvalidRequest, InventorySnapshot,
    Reservation, SeatsUnavailable, SystemClock, Ticket, TicketNotFound,
    TicketStatus,
)


def _identifier(value, name):
    if not isinstance(value, str) or not value:
        raise InvalidRequest(f"{name} must be a non-empty string")
    return value


def _ttl(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise InvalidRequest("TTL must be a positive integer")
    return value


def _seats(values):
    if isinstance(values, (str, bytes)):
        raise InvalidRequest("seat_ids must be a collection")
    try:
        items = tuple(values)
    except (TypeError, ValueError) as exc:
        raise InvalidRequest("invalid seat collection") from exc
    if not items or any(not isinstance(s, str) or not s for s in items):
        raise InvalidRequest("seat_ids must contain non-empty strings")
    if len(set(items)) != len(items):
        raise InvalidRequest("duplicate seat id")
    return tuple(sorted(items))


class Engine:
    def __init__(self, seat_ids, clock, offer_ttl_ms):
        self._inventory = frozenset(_seats(seat_ids))
        self._default_ttl = _ttl(offer_ttl_ms)
        self._clock = SystemClock() if clock is None else clock
        self._lock = Lock()
        self._sequence = count(1)
        self._free = set(self._inventory)
        self._sold = 0
        self._holds = {}
        self._tickets = {}
        self._keys = {}
        self._reservations = {}
        self._active = 0
        self._offered = 0
        self._deadlines = []
        # ticket id -> (registration order, ttl, watched seat)
        self._waiting = {}
        # unavailable seat -> waiting ticket ids watching that seat
        self._watchers = {}

    def _request(self, seat_ids, customer_id):
        seats = _seats(seat_ids)
        if not self._inventory.issuperset(seats):
            raise InvalidRequest("unknown seat id")
        return seats, _identifier(customer_id, "customer_id")

    def _blocker(self, seats):
        return next((s for s in seats if s not in self._free), None)

    def _watch(self, ticket_id, order, ttl, blocker):
        self._waiting[ticket_id] = (order, ttl, blocker)
        self._watchers.setdefault(blocker, set()).add(ticket_id)

    def _unwatch(self, ticket_id):
        order, ttl, blocker = self._waiting.pop(ticket_id)
        watchers = self._watchers[blocker]
        watchers.remove(ticket_id)
        if not watchers:
            del self._watchers[blocker]
        return order, ttl

    def _offer(self, ticket, ttl, now):
        self._free.difference_update(ticket.seat_ids)
        offered = replace(ticket, status=TicketStatus.OFFERED, expires_at=now + ttl)
        self._tickets[ticket.ticket_id] = offered
        self._offered += 1
        heappush(self._deadlines, (offered.expires_at, "ticket", offered.ticket_id))
        return offered

    def _pump(self, freed, now):
        # Only tickets whose watched seat has become free can now qualify.
        candidates = set()
        for seat in freed:
            candidates.update(self._watchers.get(seat, ()))
        for ticket_id in sorted(candidates, key=lambda t: self._waiting[t][0]):
            ticket = self._tickets[ticket_id]
            order, ttl = self._unwatch(ticket_id)
            blocker = self._blocker(ticket.seat_ids)
            if blocker is None:
                self._offer(ticket, ttl, now)
            else:
                self._watch(ticket_id, order, ttl, blocker)

    def _prepare(self):
        """Expire all due allocations before any promotion or public operation."""
        now = self._clock.now_ms()
        freed = set()
        while self._deadlines and self._deadlines[0][0] <= now:
            _, kind, identity = heappop(self._deadlines)
            if kind == "hold":
                record = self._holds[identity]
                if record.status != HoldStatus.ACTIVE:
                    continue  # stale deadline after confirm/release
                self._holds[identity] = replace(record, status=HoldStatus.EXPIRED)
                self._active -= 1
            else:
                record = self._tickets[identity]
                if record.status != TicketStatus.OFFERED:
                    continue  # stale deadline after accept/decline
                self._tickets[identity] = replace(record, status=TicketStatus.EXPIRED)
                self._offered -= 1
            freed.update(record.seat_ids)
        if freed:
            self._free.update(freed)
            self._pump(freed, now)
        return now

    def hold(self, seat_ids, customer_id, ttl_ms, idempotency_key=None):
        seats, customer = self._request(seat_ids, customer_id)
        ttl = _ttl(ttl_ms)
        key = idempotency_key
        if key is not None:
            _identifier(key, "idempotency_key")
        with self._lock:
            now = self._prepare()
            if key is not None and key in self._keys:
                prior = self._holds[self._keys[key]]
                if (prior.customer_id, prior.seat_ids) != (customer, seats):
                    raise IdempotencyConflict("key reused with different request")
                return prior
            if self._blocker(seats) is not None:
                raise SeatsUnavailable("requested seat is unavailable")
            identity = f"h{next(self._sequence)}"
            record = Hold(identity, seats, customer, now + ttl, HoldStatus.ACTIVE)
            self._free.difference_update(seats)
            self._holds[identity] = record
            self._active += 1
            heappush(self._deadlines, (record.expires_at, "hold", identity))
            if key is not None:
                self._keys[key] = identity
            return record

    def _find_hold(self, identity):
        record = self._holds.get(identity)
        if record is None:
            raise HoldNotFound(identity)
        return record

    def _find_ticket(self, identity):
        record = self._tickets.get(identity)
        if record is None:
            raise TicketNotFound(identity)
        return record

    def _reserve(self, kind, identity, record, now):
        reservation = Reservation(f"r{next(self._sequence)}", kind, identity,
                                  record.seat_ids, record.customer_id, now)
        self._reservations[identity] = reservation
        self._sold += len(record.seat_ids)
        return reservation

    def confirm(self, hold_id):
        _identifier(hold_id, "hold_id")
        with self._lock:
            now = self._prepare()
            record = self._find_hold(hold_id)
            if record.status == HoldStatus.CONFIRMED:
                return self._reservations[hold_id]
            if record.status == HoldStatus.EXPIRED:
                raise HoldExpired(hold_id)
            if record.status != HoldStatus.ACTIVE:
                raise HoldNotActive(hold_id)
            reservation = self._reserve("hold", hold_id, record, now)
            self._holds[hold_id] = replace(record, status=HoldStatus.CONFIRMED)
            self._active -= 1
            return reservation

    def release(self, hold_id):
        _identifier(hold_id, "hold_id")
        with self._lock:
            now = self._prepare()
            record = self._find_hold(hold_id)
            if record.status == HoldStatus.CONFIRMED:
                raise InvalidRequest("confirmed hold cannot be released")
            if record.status == HoldStatus.ACTIVE:
                self._holds[hold_id] = replace(record, status=HoldStatus.RELEASED)
                self._active -= 1
                self._free.update(record.seat_ids)
                self._pump(record.seat_ids, now)

    def wait(self, seat_ids, customer_id, offer_ttl_ms=None):
        seats, customer = self._request(seat_ids, customer_id)
        ttl = self._default_ttl if offer_ttl_ms is None else _ttl(offer_ttl_ms)
        with self._lock:
            now = self._prepare()
            order = next(self._sequence)
            identity = f"t{order}"
            record = Ticket(identity, seats, customer, TicketStatus.WAITING, None)
            self._tickets[identity] = record
            blocker = self._blocker(seats)
            if blocker is None:
                return self._offer(record, ttl, now)
            self._watch(identity, order, ttl, blocker)
            return record

    def accept(self, ticket_id):
        _identifier(ticket_id, "ticket_id")
        with self._lock:
            now = self._prepare()
            record = self._find_ticket(ticket_id)
            if record.status == TicketStatus.ACCEPTED:
                return self._reservations[ticket_id]
            if record.status == TicketStatus.EXPIRED:
                raise HoldExpired(ticket_id)
            if record.status != TicketStatus.OFFERED:
                raise HoldNotActive(ticket_id)
            reservation = self._reserve("ticket", ticket_id, record, now)
            self._tickets[ticket_id] = replace(record, status=TicketStatus.ACCEPTED)
            self._offered -= 1
            return reservation

    def decline(self, ticket_id):
        _identifier(ticket_id, "ticket_id")
        with self._lock:
            now = self._prepare()
            record = self._find_ticket(ticket_id)
            if record.status == TicketStatus.WAITING:
                self._unwatch(ticket_id)
                self._tickets[ticket_id] = replace(record, status=TicketStatus.DECLINED)
            elif record.status == TicketStatus.OFFERED:
                self._tickets[ticket_id] = replace(record, status=TicketStatus.DECLINED)
                self._offered -= 1
                self._free.update(record.seat_ids)
                self._pump(record.seat_ids, now)

    def get_hold(self, hold_id):
        _identifier(hold_id, "hold_id")
        with self._lock:
            self._prepare()
            return self._holds.get(hold_id)

    def get_ticket(self, ticket_id):
        _identifier(ticket_id, "ticket_id")
        with self._lock:
            self._prepare()
            return self._tickets.get(ticket_id)

    def snapshot(self):
        with self._lock:
            self._prepare()
            capacity = len(self._inventory)
            free = len(self._free)
            return InventorySnapshot(capacity, free, capacity - free - self._sold,
                                     self._sold, self._active, len(self._waiting),
                                     self._offered)


def create_engine(seat_ids, *, clock=None, offer_ttl_ms=DEFAULT_OFFER_TTL_MS):
    return Engine(seat_ids, clock, offer_ttl_ms)
