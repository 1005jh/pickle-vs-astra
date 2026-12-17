"""R1/R2/R6/R8 input validation: bad input must be InvalidRequest and touch nothing."""

from __future__ import annotations

import unittest

from seatlock import DEFAULT_OFFER_TTL_MS, InvalidRequest
from tests.support import EngineTestCase, impl, make_engine, seat_ids


class ConstructionTests(EngineTestCase):
    def test_engine_starts_fully_free(self):
        engine, _ = make_engine(4)
        self.assertState(engine, free=4, held=0, sold=0, active_holds=0, waiting=0, offered=0)
        self.assertEqual(engine.snapshot().capacity, 4)

    def test_default_offer_ttl_is_used_when_omitted(self):
        engine, clock = make_engine(1)
        seat = seat_ids(1)[0]
        hold = engine.hold([seat], "c1", 1_000)
        engine.release(hold.hold_id)
        ticket = engine.wait([seat], "c2")
        # No seat was free at wait() time? It is free after release, so this should be OFFERED.
        self.assertIsNotNone(ticket)
        self.assertEqual(ticket.expires_at, clock.now_ms() + DEFAULT_OFFER_TTL_MS)

    def test_factory_rejects_empty_inventory(self):
        with self.assertRaises(InvalidRequest):
            impl().create_engine([], clock=None)

    def test_factory_rejects_duplicate_seats(self):
        with self.assertRaises(InvalidRequest):
            impl().create_engine(["A", "A"], clock=None)

    def test_factory_rejects_non_string_seat(self):
        with self.assertRaises(InvalidRequest):
            impl().create_engine(["A", 7], clock=None)

    def test_factory_rejects_bad_offer_ttl(self):
        for bad in (0, -1, 1.5, True, "1000", None):
            with self.subTest(offer_ttl_ms=bad):
                with self.assertRaises(InvalidRequest):
                    impl().create_engine(["A"], clock=None, offer_ttl_ms=bad)


class HoldValidationTests(EngineTestCase):
    def setUp(self):
        self.engine, self.clock = make_engine(4)

    def test_unknown_seat_is_invalid(self):
        with self.assertRaises(InvalidRequest):
            self.engine.hold(["S99"], "c1", 1_000)
        self.assertState(self.engine, free=4, held=0)

    def test_empty_seat_list_is_invalid(self):
        with self.assertRaises(InvalidRequest):
            self.engine.hold([], "c1", 1_000)

    def test_bare_string_is_not_a_seat_collection(self):
        with self.assertRaises(InvalidRequest):
            self.engine.hold("S01", "c1", 1_000)
        self.assertState(self.engine, free=4, held=0)

    def test_duplicate_seats_are_invalid(self):
        with self.assertRaises(InvalidRequest):
            self.engine.hold(["S01", "S01"], "c1", 1_000)
        self.assertState(self.engine, free=4, held=0)

    def test_bad_ttl_is_invalid(self):
        for bad in (0, -5, 1.5, True, "1000"):
            with self.subTest(ttl_ms=bad):
                with self.assertRaises(InvalidRequest):
                    self.engine.hold(["S01"], "c1", bad)
        self.assertState(self.engine, free=4, held=0)

    def test_bad_customer_is_invalid(self):
        for bad in ("", None, 5):
            with self.subTest(customer_id=bad):
                with self.assertRaises(InvalidRequest):
                    self.engine.hold(["S01"], bad, 1_000)
        self.assertState(self.engine, free=4, held=0)

    def test_bad_idempotency_key_is_invalid(self):
        for bad in ("", 5, ["k"]):
            with self.subTest(idempotency_key=bad):
                with self.assertRaises(InvalidRequest):
                    self.engine.hold(["S01"], "c1", 1_000, idempotency_key=bad)
        self.assertState(self.engine, free=4, held=0)

    def test_none_idempotency_key_means_no_key(self):
        first = self.engine.hold(["S01"], "c1", 1_000, idempotency_key=None)
        second = self.engine.hold(["S02"], "c1", 1_000, idempotency_key=None)
        self.assertNotEqual(first.hold_id, second.hold_id)


class WaitValidationTests(EngineTestCase):
    def setUp(self):
        self.engine, self.clock = make_engine(4)

    def test_unknown_seat_is_invalid(self):
        with self.assertRaises(InvalidRequest):
            self.engine.wait(["S99"], "c1")

    def test_empty_seat_list_is_invalid(self):
        with self.assertRaises(InvalidRequest):
            self.engine.wait([], "c1")

    def test_duplicate_seats_are_invalid(self):
        with self.assertRaises(InvalidRequest):
            self.engine.wait(["S01", "S01"], "c1")

    def test_bad_customer_is_invalid(self):
        with self.assertRaises(InvalidRequest):
            self.engine.wait(["S01"], "")

    def test_bad_offer_ttl_is_invalid(self):
        for bad in (0, -1, 2.5, True):
            with self.subTest(offer_ttl_ms=bad):
                with self.assertRaises(InvalidRequest):
                    self.engine.wait(["S01"], "c1", offer_ttl_ms=bad)
        self.assertState(self.engine, waiting=0, offered=0)

    def test_lookup_validates_identifiers(self):
        with self.assertRaises(InvalidRequest):
            self.engine.get_hold("")
        with self.assertRaises(InvalidRequest):
            self.engine.get_ticket("")
        with self.assertRaises(InvalidRequest):
            self.engine.confirm("")
        with self.assertRaises(InvalidRequest):
            self.engine.release("")
        with self.assertRaises(InvalidRequest):
            self.engine.accept("")
        with self.assertRaises(InvalidRequest):
            self.engine.decline("")


if __name__ == "__main__":
    unittest.main()
