"""SeatLock v2: one lock, one clock sample, explicit ownership.

Inventory owns seat transitions; DeadlineIndex owns expiry scheduling;
WaitQueue owns priority and blocker indexing. Engine orchestrates lifecycle.
Each waiting ticket watches exactly one occupied seat. Freeing it exposes a
sorted stream; merge only the heads of newly free seats, stopping each stream
when its seat is taken. Repark blocked tickets with their ORIGINAL rank.
All helpers run under Engine's lock; no callbacks into public engine methods.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from heapq import heapify, heappop, heappush
from itertools import count
from threading import Lock
from typing import Iterable, Optional, Tuple

from seatlock import (
    DEFAULT_OFFER_TTL_MS, Hold, HoldExpired, HoldNotActive, HoldNotFound,
    HoldStatus, IdempotencyConflict, InvalidRequest, InventorySnapshot,
    Reservation, SeatlockError, SeatsUnavailable, SystemClock, Ticket,
    TicketNotFound, TicketStatus,
)


def _identifier(value, name):
    if not isinstance(value, str) or not value:
        raise InvalidRequest(f"{name} must be a non-empty string")
    return value


def _integer(value, name, positive=False):
    if isinstance(value, bool) or not isinstance(value, int) or (positive and value <= 0):
        raise InvalidRequest(f"{name} must be {'a positive' if positive else 'an'} integer")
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


def _invariant(condition, message):
    if not condition:
        raise SeatlockError(f"internal invariant: {message}")


class _Inventory:
    """Three disjoint partitions; held/sold maps retain explicit source owners."""

    def __init__(self, seats):
        self.seats = frozenset(seats)
        self.free = set(seats)
        self.held = {}
        self.sold = {}

    def blocker(self, seats):
        return next((s for s in seats if s not in self.free), None)

    def take(self, seats, owner):
        if self.blocker(seats) is not None:
            raise SeatsUnavailable("requested seat is unavailable")
        _invariant(not any(s in self.held or s in self.sold for s in seats),
                   "free seat already has an owner")
        self.free.difference_update(seats)
        self.held.update((s, owner) for s in seats)

    def finish(self, seats, owner, sell=False):
        # Preflight the entire allocation before touching any seat.
        _invariant(all(self.held.get(s) == owner and s not in self.free
                       and s not in self.sold for s in seats), "allocation ownership mismatch")
        for seat in seats:
            del self.held[seat]
            if sell:
                self.sold[seat] = owner
            else:
                self.free.add(seat)

    def counts(self):
        counts = len(self.free), len(self.held), len(self.sold)
        _invariant(sum(counts) == len(self.seats), "seat partitions disagree")
        return counts


class _DeadlineIndex:
    """Live deadlines plus lazy heap; bounded stale entries by amortized rebuild."""

    def __init__(self):
        self._heap = []
        self._live = {}

    def __contains__(self, identity):
        return identity in self._live

    def add(self, identity, deadline):
        _invariant(identity not in self._live, "duplicate deadline")
        self._live[identity] = deadline
        heappush(self._heap, (deadline, identity))

    def remove(self, identity):
        _invariant(identity in self._live, "missing deadline")
        del self._live[identity]
        if len(self._heap) > 2 * len(self._live) + 64:
            self._heap = [(deadline, key) for key, deadline in self._live.items()]
            heapify(self._heap)

    def due(self, now):
        while self._heap and self._heap[0][0] <= now:
            deadline, identity = heappop(self._heap)
            if self._live.get(identity) == deadline:
                yield identity  # Engine completes transition and removes live entry.


@dataclass(frozen=True)
class _Waiting:
    rank: Tuple[int, int, str]  # -priority, immutable registration order, ticket id
    ttl: int
    blocker: str


class _Bucket:
    """Priority heap of live ranks, with bounded lazy deletion for decline."""

    def __init__(self):
        self.heap = []
        self.live = set()

    def add(self, rank):
        self.live.add(rank)
        heappush(self.heap, rank)

    def discard(self, rank):
        self.live.remove(rank)
        if len(self.heap) > 2 * len(self.live) + 64:
            self.heap = list(self.live)
            heapify(self.heap)

    def peek(self):
        while self.heap and self.heap[0] not in self.live:
            heappop(self.heap)
        return self.heap[0] if self.heap else None

    def pop(self):
        rank = heappop(self.heap)
        self.live.remove(rank)
        return rank


class _WaitQueue:
    """Exactly one bucket membership per waiting ticket, keyed by a busy seat."""

    def __init__(self):
        self._entries = {}
        self._buckets = {}

    def __len__(self):
        return len(self._entries)

    def park(self, rank, ttl, blocker):
        identity = rank[2]
        _invariant(identity not in self._entries, "duplicate waiting ticket")
        self._entries[identity] = _Waiting(rank, ttl, blocker)
        bucket = self._buckets.get(blocker)
        if bucket is None:
            bucket = self._buckets[blocker] = _Bucket()
        bucket.add(rank)

    def discard(self, identity):
        entry = self._entries.pop(identity)
        bucket = self._buckets[entry.blocker]
        bucket.discard(entry.rank)
        if not bucket.live:
            del self._buckets[entry.blocker]

    def candidates(self, freed, inventory):
        """Merge freed buckets in global rank order; skip a bucket once reoccupied.

        Caller must process each yielded entry before requesting the next one.
        A reparked entry watches an occupied seat, so it cannot enter a free
        stream in this pass. All other waiting tickets remain ineligible.
        """
        heads = []

        def enqueue(seat):
            bucket = self._buckets.get(seat)
            if seat in inventory.free and bucket is not None:
                rank = bucket.peek()
                if rank is not None:
                    heappush(heads, (rank, seat))

        for seat in freed:
            enqueue(seat)
        while heads:
            rank, seat = heappop(heads)
            if seat not in inventory.free:
                continue
            bucket = self._buckets[seat]
            _invariant(bucket.pop() == rank, "wait bucket rank mismatch")
            entry = self._entries.pop(rank[2])
            if not bucket.live:
                del self._buckets[seat]
            yield entry
            enqueue(seat)


class Engine:
    def __init__(self, seat_ids, clock, offer_ttl_ms):
        self._inventory = _Inventory(_seats(seat_ids))
        self._default_ttl = _integer(offer_ttl_ms, "offer_ttl_ms", positive=True)
        self._clock = SystemClock() if clock is None else clock
        if not callable(getattr(self._clock, "now_ms", None)):
            raise InvalidRequest("clock must expose now_ms()")
        self._lock = Lock()
        self._sequence = count(1)
        self._holds = {}
        self._tickets = {}
        self._keys = {}
        self._reservations = {}
        self._active_holds = set()
        self._offered = set()
        self._deadlines = _DeadlineIndex()
        self._waiting = _WaitQueue()

    def _request(self, seat_ids, customer_id):
        seats = _seats(seat_ids)
        if not self._inventory.seats.issuperset(seats):
            raise InvalidRequest("unknown seat id")
        return seats, _identifier(customer_id, "customer_id")

    def _allocate(self, record, identity, live):
        self._inventory.take(record.seat_ids, identity)
        live.add(identity)
        self._deadlines.add(identity, record.expires_at)

    def _finish(self, record, identity, live, sell=False):
        _invariant(identity in live and identity in self._deadlines, "allocation not live")
        self._inventory.finish(record.seat_ids, identity, sell)
        live.remove(identity)
        self._deadlines.remove(identity)

    def _offer(self, ticket, ttl, now):
        offered = replace(ticket, status=TicketStatus.OFFERED, expires_at=now + ttl)
        self._allocate(offered, ticket.ticket_id, self._offered)
        self._tickets[ticket.ticket_id] = offered
        return offered

    def _promote(self, freed, now):
        for entry in self._waiting.candidates(freed, self._inventory):
            ticket = self._tickets[entry.rank[2]]
            _invariant(ticket.status == TicketStatus.WAITING, "non-waiting candidate")
            blocker = self._inventory.blocker(ticket.seat_ids)
            if blocker is None:
                self._offer(ticket, entry.ttl, now)
            else:
                self._waiting.park(entry.rank, entry.ttl, blocker)

    def _close_hold(self, record, status):
        self._finish(record, record.hold_id, self._active_holds,
                     sell=status == HoldStatus.CONFIRMED)
        self._holds[record.hold_id] = replace(record, status=status)

    def _close_offer(self, record, status):
        self._finish(record, record.ticket_id, self._offered,
                     sell=status == TicketStatus.ACCEPTED)
        self._tickets[record.ticket_id] = replace(record, status=status)

    def _prepare(self):
        """Called once under lock. Validate time before modifying any state."""
        now = _integer(self._clock.now_ms(), "clock.now_ms()")
        freed = set()
        for identity in self._deadlines.due(now):
            if identity in self._active_holds:
                record = self._holds[identity]
                self._close_hold(record, HoldStatus.EXPIRED)
            else:
                _invariant(identity in self._offered, "deadline without allocation")
                record = self._tickets[identity]
                self._close_offer(record, TicketStatus.EXPIRED)
            freed.update(record.seat_ids)
        if freed:
            self._promote(freed, now)
        return now

    def hold(self, seat_ids: Iterable[str], customer_id: str, ttl_ms: int,
             idempotency_key: Optional[str] = None) -> Hold:
        seats, customer = self._request(seat_ids, customer_id)
        ttl = _integer(ttl_ms, "ttl_ms", positive=True)
        key = None if idempotency_key is None else _identifier(idempotency_key, "idempotency_key")
        with self._lock:
            now = self._prepare()
            if key is not None and key in self._keys:
                prior = self._holds[self._keys[key]]
                if (prior.customer_id, prior.seat_ids) != (customer, seats):
                    raise IdempotencyConflict("key reused with different request")
                return prior
            identity = f"h{next(self._sequence)}"
            record = Hold(identity, seats, customer, now + ttl, HoldStatus.ACTIVE)
            self._allocate(record, identity, self._active_holds)
            self._holds[identity] = record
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

    def _reservation(self, kind, identity, record, now):
        reservation = Reservation(f"r{next(self._sequence)}", kind, identity,
                                  record.seat_ids, record.customer_id, now)
        self._reservations[identity] = reservation
        return reservation

    def confirm(self, hold_id: str) -> Reservation:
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
            self._close_hold(record, HoldStatus.CONFIRMED)
            return self._reservation("hold", hold_id, record, now)

    def release(self, hold_id: str) -> None:
        _identifier(hold_id, "hold_id")
        with self._lock:
            now = self._prepare()
            record = self._find_hold(hold_id)
            if record.status == HoldStatus.CONFIRMED:
                raise InvalidRequest("confirmed hold cannot be released")
            if record.status == HoldStatus.ACTIVE:
                self._close_hold(record, HoldStatus.RELEASED)
                self._promote(record.seat_ids, now)

    def wait(self, seat_ids: Iterable[str], customer_id: str,
             offer_ttl_ms: Optional[int] = None, priority: int = 0) -> Ticket:
        seats, customer = self._request(seat_ids, customer_id)
        ttl = self._default_ttl if offer_ttl_ms is None else _integer(offer_ttl_ms, "offer_ttl_ms", positive=True)
        priority = _integer(priority, "priority")
        with self._lock:
            now = self._prepare()
            order = next(self._sequence)
            identity = f"t{order}"
            record = Ticket(identity, seats, customer, TicketStatus.WAITING, None, priority)
            blocker = self._inventory.blocker(seats)
            if blocker is None:
                return self._offer(record, ttl, now)
            self._tickets[identity] = record
            self._waiting.park((-priority, order, identity), ttl, blocker)
            return record

    def accept(self, ticket_id: str) -> Reservation:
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
            self._close_offer(record, TicketStatus.ACCEPTED)
            return self._reservation("ticket", ticket_id, record, now)

    def decline(self, ticket_id: str) -> None:
        _identifier(ticket_id, "ticket_id")
        with self._lock:
            now = self._prepare()
            record = self._find_ticket(ticket_id)
            if record.status == TicketStatus.WAITING:
                self._waiting.discard(ticket_id)
                self._tickets[ticket_id] = replace(record, status=TicketStatus.DECLINED)
            elif record.status == TicketStatus.OFFERED:
                self._close_offer(record, TicketStatus.DECLINED)
                self._promote(record.seat_ids, now)

    def get_hold(self, hold_id: str) -> Optional[Hold]:
        _identifier(hold_id, "hold_id")
        with self._lock:
            self._prepare()
            return self._holds.get(hold_id)

    def get_ticket(self, ticket_id: str) -> Optional[Ticket]:
        _identifier(ticket_id, "ticket_id")
        with self._lock:
            self._prepare()
            return self._tickets.get(ticket_id)

    def snapshot(self) -> InventorySnapshot:
        with self._lock:
            self._prepare()
            free, held, sold = self._inventory.counts()
            return InventorySnapshot(len(self._inventory.seats), free, held, sold,
                                     len(self._active_holds), len(self._waiting), len(self._offered))


def create_engine(seat_ids: Iterable[str], *, clock=None,
                  offer_ttl_ms: int = DEFAULT_OFFER_TTL_MS) -> Engine:
    return Engine(seat_ids, clock, offer_ttl_ms)
