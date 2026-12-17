"""Pickle's Round 2 submission for SeatLock.

What changed from Round 1
------------------------
Round 1 was correct but paid for it on every call: ``_settle()`` walked every hold
and every ticket, ``_pump()`` walked the whole waitlist, and ``snapshot()``
recounted the inventory by iterating it. That is fine for a referee suite of a few
hundred objects and useless for a real inventory: cost grew with *history*.

Round 2 keeps the same single coarse lock (still no lock ordering, still no way to
observe a half-applied step) and replaces the three linear scans:

* **One timestamp per call (R15).** Every public entry point reads the injected
  clock exactly once and threads that value through ``_settle``/``_promote``/
  ``_take``/``_sell``. Because a call therefore observes a single instant, no
  operation can decide "this hold is still alive" and "this seat expired" from two
  different instants, and no operation needs the defensive re-check of its own
  deadline that Round 1's ``confirm()`` carried.
* **Deadline min-heaps (R17).** Holds and offers are pushed onto
  ``(deadline, seq, id)`` heaps with lazy deletion: settling pops only what has
  actually expired, so a call is O(expired + log H) instead of O(H + T). History
  (released/confirmed/expired records) costs nothing until its deadline fires.
* **Blocked-seat watcher index (R16/R17).** A waiting ticket is indexed under each
  seat it cannot get, in a per-seat heap ordered by ``(-priority, registration)``.
  A seat that frees therefore only wakes the tickets that were actually blocked by
  *that* seat -- never the whole queue, and never a full ``sorted()`` of it. Equal
  priority is strict FIFO; higher priority jumps ahead regardless of arrival.
* **Maintained counters (R17).** Seat states and ticket states are counted as they
  change, so ``snapshot()`` is O(1) yet reports real per-seat truth, not an
  identity that a broken engine could satisfy by lying.

Guarantees kept from Round 1: time comes only from the injected clock, value
objects are frozen copies, and every entry point settles before it acts, so an
expired hold/offer is never usable and a seat is never in two places at once.
"""

from __future__ import annotations

import heapq
import threading
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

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
    SeatsUnavailable,
    SystemClock,
    Ticket,
    TicketNotFound,
    TicketStatus,
    _iter_seat_ids,
    _validate_customer,
    _validate_identifier,
    _validate_priority,
    _validate_ttl,
)

__all__ = ["Engine", "create_engine"]

FREE = "free"
HELD = "held"
SOLD = "sold"

#: Rebuild the watcher index once stale entries outnumber live ones by this much.
_WATCHER_SLACK_FLOOR = 1024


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
    __slots__ = (
        "ticket_id",
        "seq",
        "seat_ids",
        "customer_id",
        "priority",
        "status",
        "expires_at",
        "offer_ttl_ms",
        "reservation",
    )

    def __init__(
        self,
        ticket_id: str,
        seq: int,
        seat_ids: Tuple[str, ...],
        customer_id: str,
        priority: int,
        offer_ttl_ms: int,
    ) -> None:
        self.ticket_id = ticket_id
        self.seq = seq
        self.seat_ids = seat_ids
        self.customer_id = customer_id
        self.priority = priority
        self.status: TicketStatus = TicketStatus.WAITING
        self.expires_at: Optional[int] = None
        self.offer_ttl_ms = offer_ttl_ms
        self.reservation: Optional[Reservation] = None

    @property
    def key(self) -> Tuple[int, int]:
        """Promotion order: higher priority first, then strict registration order."""
        return (-self.priority, self.seq)

    def view(self) -> Ticket:
        return Ticket(
            ticket_id=self.ticket_id,
            seat_ids=self.seat_ids,
            customer_id=self.customer_id,
            status=self.status,
            expires_at=self.expires_at,
            priority=self.priority,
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
        self._free_count = len(seats)
        self._held_count = 0
        self._sold_count = 0

        self._holds: Dict[str, _HoldRecord] = {}
        self._tickets: Dict[str, _TicketRecord] = {}
        self._idem: Dict[str, str] = {}

        # (deadline, seq, id) heaps; entries are deleted lazily on settle.
        self._hold_deadlines: List[Tuple[int, int, str]] = []
        self._offer_deadlines: List[Tuple[int, int, str]] = []

        # seat -> heap of (-priority, seq, ticket_id) for WAITING tickets blocked
        # on that seat. Only contended seats ever get an entry.
        self._watchers: Dict[str, List[Tuple[int, int, str]]] = {}
        self._watcher_live = 0      # live (ticket, seat) pairs
        self._watcher_slack = 0     # entries left behind by tickets that left WAITING

        self._active_holds = 0
        self._waiting = 0
        self._offered = 0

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
            now = self._now()
            self._settle(now)

            if key is not None:
                replay_id = self._idem.get(key)
                if replay_id is not None:
                    record = self._holds[replay_id]
                    same_request = (
                        record.customer_id == customer
                        and frozenset(record.seat_ids) == frozenset(seats)
                    )
                    if not same_request:
                        raise IdempotencyConflict(
                            f"idempotency key {key!r} was first used for "
                            f"customer={record.customer_id!r} seats={list(record.seat_ids)}"
                        )
                    return record.view()

            busy = [seat for seat in seats if self._state[seat] is not FREE]
            if busy:
                raise SeatsUnavailable(f"hold: seat(s) {busy} are not free")

            self._hold_seq += 1
            hold_id = f"h-{self._hold_seq:08d}"
            record = _HoldRecord(hold_id, seats, customer, now + ttl)
            self._holds[hold_id] = record
            self._active_holds += 1
            self._take_seats(seats, hold_id)
            heapq.heappush(self._hold_deadlines, (record.expires_at, self._hold_seq, hold_id))
            if key is not None:
                self._idem[key] = hold_id
            return record.view()

    def confirm(self, hold_id: str) -> Reservation:
        hid = _validate_identifier(hold_id, "hold_id")
        with self._lock:
            now = self._now()
            self._settle(now)
            record = self._holds.get(hid)
            if record is None:
                raise HoldNotFound(hid)
            if record.status is HoldStatus.CONFIRMED:
                if record.reservation is not None:
                    return record.reservation
                raise HoldNotActive(f"hold {hid} is confirmed")  # pragma: no cover - defensive
            if record.status is HoldStatus.EXPIRED:
                raise HoldExpired(f"hold {hid} expired at {record.expires_at}")
            if record.status is HoldStatus.RELEASED:
                raise HoldNotActive(f"hold {hid} was released")

            # Still ACTIVE *at this call's single instant*: _settle(now) above has
            # already reaped everything whose deadline is <= now, so there is no
            # window in which `now >= expires_at` and the status is still ACTIVE.
            self._sell_seats(record.seat_ids, record.hold_id)
            self._active_holds -= 1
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
            now = self._now()
            self._settle(now)
            record = self._holds.get(hid)
            if record is None:
                raise HoldNotFound(hid)
            if record.status in (HoldStatus.RELEASED, HoldStatus.EXPIRED):
                return None
            if record.status is HoldStatus.CONFIRMED:
                raise InvalidRequest(f"hold {hid} is already confirmed; a reservation is not releasable")

            freed: List[str] = []
            self._free_seats(record.seat_ids, record.hold_id, freed)
            record.status = HoldStatus.RELEASED
            self._active_holds -= 1
            if freed:
                self._promote(now, freed)
            return None

    def wait(
        self,
        seat_ids: Iterable[str],
        customer_id: str,
        offer_ttl_ms: Optional[int] = None,
        priority: int = 0,
    ) -> Ticket:
        seats = self._requested_seats(seat_ids)
        customer = _validate_customer(customer_id)
        ttl = self._default_offer_ttl_ms if offer_ttl_ms is None else _validate_ttl(offer_ttl_ms, "offer_ttl_ms")
        prio = _validate_priority(priority)

        with self._lock:
            now = self._now()
            self._settle(now)
            self._maybe_compact_watchers()

            self._ticket_seq += 1
            ticket_id = f"t-{self._ticket_seq:08d}"
            record = _TicketRecord(ticket_id, self._ticket_seq, seats, customer, prio, ttl)
            self._tickets[ticket_id] = record
            self._waiting += 1
            self._watcher_live += len(seats)
            key0, key1 = record.key
            watchers = self._watchers
            for seat in seats:
                heap = watchers.get(seat)
                if heap is None:
                    heap = []
                    watchers[seat] = heap
                heapq.heappush(heap, (key0, key1, ticket_id))
            self._promote(now, seats)
            return record.view()

    def accept(self, ticket_id: str) -> Reservation:
        tid = _validate_identifier(ticket_id, "ticket_id")
        with self._lock:
            now = self._now()
            self._settle(now)
            record = self._tickets.get(tid)
            if record is None:
                raise TicketNotFound(tid)
            if record.status is TicketStatus.ACCEPTED:
                if record.reservation is not None:
                    return record.reservation
                raise HoldNotActive(f"ticket {tid} is accepted")  # pragma: no cover - defensive
            if record.status is TicketStatus.EXPIRED:
                raise HoldExpired(f"offer {tid} expired at {record.expires_at}")
            if record.status is not TicketStatus.OFFERED:
                raise HoldNotActive(f"ticket {tid} is {record.status.value}, not offered")

            # As in confirm(): OFFERED at this instant means the offer deadline is
            # still in the future, because _settle(now) ran with the same `now`.
            self._sell_seats(record.seat_ids, record.ticket_id)
            self._offered -= 1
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
            now = self._now()
            self._settle(now)
            record = self._tickets.get(tid)
            if record is None:
                raise TicketNotFound(tid)
            if record.status is TicketStatus.OFFERED:
                freed: List[str] = []
                self._free_seats(record.seat_ids, record.ticket_id, freed)
                record.status = TicketStatus.DECLINED
                self._offered -= 1
                self._watcher_slack += len(record.seat_ids)
                if freed:
                    self._promote(now, freed)
            elif record.status is TicketStatus.WAITING:
                record.status = TicketStatus.DECLINED
                self._waiting -= 1
                self._watcher_live -= len(record.seat_ids)
                self._watcher_slack += len(record.seat_ids)
            return None

    def get_hold(self, hold_id: str) -> Optional[Hold]:
        hid = _validate_identifier(hold_id, "hold_id")
        with self._lock:
            now = self._now()
            self._settle(now)
            record = self._holds.get(hid)
            return None if record is None else record.view()

    def get_ticket(self, ticket_id: str) -> Optional[Ticket]:
        tid = _validate_identifier(ticket_id, "ticket_id")
        with self._lock:
            now = self._now()
            self._settle(now)
            record = self._tickets.get(tid)
            return None if record is None else record.view()

    def snapshot(self) -> InventorySnapshot:
        with self._lock:
            now = self._now()
            self._settle(now)
            return InventorySnapshot(
                capacity=len(self._seats),
                free=self._free_count,
                held=self._held_count,
                sold=self._sold_count,
                active_holds=self._active_holds,
                waiting=self._waiting,
                offered=self._offered,
            )

    # ------------------------------------------------------------------ #
    # internals (all called with the lock held)
    # ------------------------------------------------------------------ #
    def _now(self) -> int:
        """The one instant this call lives in (R15)."""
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

    # -- seat state transitions (counters move with the state) ----------- #
    def _take_seats(self, seats: Tuple[str, ...], owner: str) -> None:
        state = self._state
        owners = self._owner
        for seat in seats:
            state[seat] = HELD
            owners[seat] = owner
        self._held_count += len(seats)
        self._free_count -= len(seats)

    def _free_seats(self, seats: Tuple[str, ...], owner: str, freed: List[str]) -> None:
        state = self._state
        owners = self._owner
        for seat in seats:
            # The owner check is belt and braces: a stale heap entry or a double
            # release must never hand a seat to two parties.
            if owners.get(seat) == owner and state[seat] is HELD:
                state[seat] = FREE
                owners[seat] = None
                self._held_count -= 1
                self._free_count += 1
                freed.append(seat)

    def _sell_seats(self, seats: Tuple[str, ...], owner: str) -> None:
        state = self._state
        owners = self._owner
        sold = 0
        for seat in seats:
            if owners.get(seat) == owner and state[seat] is HELD:
                state[seat] = SOLD
                owners[seat] = None
                sold += 1
        self._held_count -= sold
        self._sold_count += sold

    # -- expiry -------------------------------------------------------- #
    def _settle(self, now: int) -> List[str]:
        """Reap everything whose deadline is <= ``now``, then promote once.

        Cost is O(expired * log H), not O(H + T): records whose deadline is still
        in the future are never looked at.
        """
        freed: List[str] = []

        deadlines = self._hold_deadlines
        while deadlines and deadlines[0][0] <= now:
            deadline, _seq, hold_id = heapq.heappop(deadlines)
            record = self._holds.get(hold_id)
            if (
                record is None
                or record.status is not HoldStatus.ACTIVE
                or record.expires_at != deadline
            ):
                continue  # stale entry: confirmed, released, or already reaped
            self._free_seats(record.seat_ids, record.hold_id, freed)
            record.status = HoldStatus.EXPIRED
            self._active_holds -= 1

        offers = self._offer_deadlines
        while offers and offers[0][0] <= now:
            deadline, _seq, ticket_id = heapq.heappop(offers)
            record = self._tickets.get(ticket_id)
            if (
                record is None
                or record.status is not TicketStatus.OFFERED
                or record.expires_at != deadline
            ):
                continue
            self._free_seats(record.seat_ids, record.ticket_id, freed)
            record.status = TicketStatus.EXPIRED
            self._offered -= 1
            self._watcher_slack += len(record.seat_ids)

        if freed:
            self._promote(now, freed)
        return freed

    # -- promotion ----------------------------------------------------- #
    def _promote(self, now: int, seeds: Sequence[str]) -> None:
        """Offer free seats to waiters, best priority first, FIFO within a priority.

        Only tickets blocked by one of ``seeds`` (the seats that just became free,
        or the seats a new ticket asked for) can have become satisfiable, so only
        those are considered: the queue is never scanned end to end.

        Order is R9's head-to-tail order, generalised by R16: candidates are visited
        in ``(-priority, registration)`` order; a candidate that cannot be satisfied
        *now* is skipped without leaving its place, and the next one is tried.
        """
        if self._waiting <= 0:
            return
        watchers = self._watchers
        if not watchers:
            return

        frontier: List[Tuple[int, int, str, str]] = []
        inflight: Set[str] = set()
        skipped: List[Tuple[str, Tuple[int, int, str]]] = []
        tickets = self._tickets
        state = self._state

        def offer_seat(seat: str) -> None:
            """Push the best still-waiting candidate blocked on ``seat``.

            A seat that is not free any more has nothing to give, so its watchers
            are left alone until the next event frees it again.
            """
            if state[seat] is not FREE or seat in inflight:
                return
            heap = watchers.get(seat)
            if heap is None:
                return
            while heap:
                key0, seq, ticket_id = heap[0]
                record = tickets.get(ticket_id)
                if record is None or record.status is not TicketStatus.WAITING:
                    heapq.heappop(heap)  # lazy deletion of a ticket that left WAITING
                    continue
                heapq.heappush(frontier, (key0, seq, ticket_id, seat))
                inflight.add(seat)
                return

        for seat in seeds:
            offer_seat(seat)

        while frontier:
            key0, seq, ticket_id, seat = heapq.heappop(frontier)
            inflight.discard(seat)
            record = tickets.get(ticket_id)
            if record is None or record.status is not TicketStatus.WAITING:
                offer_seat(seat)
                continue

            heap = watchers.get(seat)
            if heap is not None and heap[0][1] == seq and heap[0][2] == ticket_id:
                heapq.heappop(heap)

            if all(state[seat_id] is FREE for seat_id in record.seat_ids):
                record.status = TicketStatus.OFFERED
                record.expires_at = now + record.offer_ttl_ms
                self._waiting -= 1
                self._offered += 1
                self._watcher_live -= len(record.seat_ids)
                self._watcher_slack += len(record.seat_ids)
                self._take_seats(record.seat_ids, record.ticket_id)
                heapq.heappush(
                    self._offer_deadlines, (record.expires_at, seq, ticket_id)
                )
                # No refill here: every seed's best candidate was already pushed when
                # the pump started, and an offer only ever makes seats *less* free,
                # so no other candidate can have become satisfiable.
            else:
                # Skipped for this event, out of the running only until the pump ends.
                skipped.append((seat, (key0, seq, ticket_id)))
                offer_seat(seat)

        for seat, entry in skipped:
            heap = watchers.get(seat)
            if heap is not None:
                heapq.heappush(heap, entry)

    def _maybe_compact_watchers(self) -> None:
        """Amortised O(1): rebuild the index once stale entries dominate it."""
        if self._watcher_slack < _WATCHER_SLACK_FLOOR or self._watcher_slack <= self._watcher_live:
            return
        watchers = self._watchers
        tickets = self._tickets
        for seat, heap in watchers.items():
            live: List[Tuple[int, int, str]] = []
            for entry in heap:
                record = tickets.get(entry[2])
                if record is not None and record.status is TicketStatus.WAITING:
                    live.append(entry)
            heapq.heapify(live)
            watchers[seat] = live
        self._watcher_slack = 0


def create_engine(
    seat_ids: Iterable[str],
    *,
    clock: Optional[object] = None,
    offer_ttl_ms: int = DEFAULT_OFFER_TTL_MS,
) -> Engine:
    return Engine(seat_ids, clock=clock, offer_ttl_ms=offer_ttl_ms)
