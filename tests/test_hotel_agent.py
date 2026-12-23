from __future__ import annotations

import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

# Ensure project root is importable
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from api_client import HotelAPIClient
from config import Config
from database import HotelDatabase
from logger import sanitize_log_text
from message_handler import build_reply_text, classify_message, needs_repair_dispatch
from notice_handler import extract_affected_rooms, extract_deadline, parse_notice
from room_allocator import (
    infer_floor,
    infer_room_type,
    is_room_suitable,
    parse_guest_comment,
    score_room,
)
from scheduler import HotelScheduler


def make_test_config(db_path: str = ":memory:") -> Config:
    return Config(
        api_base="https://example.invalid/api/hotel/v1",
        api_key="test-key-not-real",
        poll_interval=0.1,
        request_timeout=5.0,
        max_requests_per_second=5.0,
        max_get_retries=2,
        db_path=db_path,
        log_level="CRITICAL",
        log_file="",
    )


def make_hotel_rooms() -> List[Dict[str, Any]]:
    rooms: List[Dict[str, Any]] = []
    for floor in range(1, 5):
        for num in range(1, 6):
            rid = f"{floor}0{num}"
            rooms.append(
                {
                    "room": rid,
                    "floor": floor,
                    "type": infer_room_type(rid),
                    "occupied_by": None,
                    "clean": True,
                    "cleaner_inside": False,
                }
            )
    return rooms


class FakeHotelAPI:
    """In-memory fake API client matching the documented hotel REST API schema."""

    def __init__(self, rooms: Optional[List[Dict[str, Any]]] = None) -> None:
        self.hotel_time = "09:00"
        self.finished = False
        self.rooms = {r["room"]: dict(r) for r in (rooms or make_hotel_rooms())}
        self.bookings: List[Dict[str, Any]] = []
        self.events: List[Dict[str, Any]] = []
        self.last_hotel_time = self.hotel_time
        self.post_calls: List[Dict[str, Any]] = []

    def health_check(self) -> Dict[str, Any]:
        return self.get_status()

    def get_status(self) -> Dict[str, Any]:
        return {"hotel_time": self.hotel_time, "finished": self.finished}

    def get_rooms(self) -> Dict[str, Any]:
        return {"hotel_time": self.hotel_time, "rooms": [dict(r) for r in self.rooms.values()]}

    def get_bookings(self) -> Dict[str, Any]:
        return {"hotel_time": self.hotel_time, "bookings": [dict(b) for b in self.bookings]}

    def get_events(self, after: Any = 0) -> Dict[str, Any]:
        after_int = int(after or 0)
        batch = [e for e in self.events if int(e["event_id"]) > after_int][:50]
        next_cursor = batch[-1]["event_id"] if batch else after_int
        return {"hotel_time": self.hotel_time, "events": batch, "next": next_cursor}

    def assign_room(self, booking_id: str, room: str) -> Dict[str, Any]:
        self.post_calls.append({"endpoint": "/assign", "booking_id": booking_id, "room": room})
        # Move out of any previous room
        for r in self.rooms.values():
            if r.get("occupied_by") == booking_id:
                r["occupied_by"] = None
        self.rooms[str(room)]["occupied_by"] = str(booking_id)
        return {"hotel_time": self.hotel_time, "ok": True}

    def clean_room(self, room: str) -> Dict[str, Any]:
        self.post_calls.append({"endpoint": "/clean", "room": room})
        self.rooms[str(room)]["cleaner_inside"] = True
        return {"hotel_time": self.hotel_time, "ok": True}

    def repair_room(self, room: str) -> Dict[str, Any]:
        self.post_calls.append({"endpoint": "/repair", "room": room})
        return {"hotel_time": self.hotel_time, "ok": True}

    def reply_message(
        self, message_id: str, text: str, topics: List[str], escalate: bool
    ) -> Dict[str, Any]:
        # Simulate API rejecting duplicate replies
        if any(c.get("endpoint") == "/reply" and c.get("message_id") == message_id for c in self.post_calls):
            raise AssertionError(f"Duplicate reply attempted for {message_id}")
        self.post_calls.append(
            {
                "endpoint": "/reply",
                "message_id": message_id,
                "text": text,
                "topics": topics,
                "escalate": escalate,
            }
        )
        return {"hotel_time": self.hotel_time, "ok": True}


class TestRoomRulesAndComments(unittest.TestCase):
    def test_room_type_and_floor_inference(self) -> None:
        self.assertEqual(infer_room_type("101"), "single")
        self.assertEqual(infer_room_type("202"), "single")
        self.assertEqual(infer_room_type("303"), "double")
        self.assertEqual(infer_room_type("404"), "double")
        self.assertEqual(infer_room_type("305"), "family")
        self.assertEqual(infer_floor("304"), 3)
        self.assertEqual(infer_floor("105"), 1)

    def test_step_free_comment_forces_floor_1(self) -> None:
        req = parse_guest_comment("Guest uses a wheelchair and cannot do stairs", base_room_type="double")
        self.assertTrue(req.step_free)
        self.assertEqual(req.min_room_type, "double")

        ok_floor2, _ = is_room_suitable({"room": "203", "floor": 2, "type": "double", "clean": True}, req)
        ok_floor1, _ = is_room_suitable({"room": "103", "floor": 1, "type": "double", "clean": True}, req)
        self.assertFalse(ok_floor2)
        self.assertTrue(ok_floor1)

    def test_never_assign_smaller_room(self) -> None:
        req = parse_guest_comment("Family with two kids needing a crib", base_room_type="single")
        self.assertEqual(req.min_room_type, "family")
        ok_single, _ = is_room_suitable({"room": "201", "floor": 2, "type": "single", "clean": True}, req)
        ok_double, _ = is_room_suitable({"room": "203", "floor": 2, "type": "double", "clean": True}, req)
        ok_family, _ = is_room_suitable({"room": "205", "floor": 2, "type": "family", "clean": True}, req)
        self.assertFalse(ok_single)
        self.assertFalse(ok_double)
        self.assertTrue(ok_family)

    def test_quiet_guest_prefers_high_floor_and_preserves_floor_1(self) -> None:
        req = parse_guest_comment("Please give me a quiet room, I am a light sleeper", base_room_type="single")
        self.assertTrue(req.prefer_quiet)
        s1 = score_room({"room": "101", "floor": 1, "type": "single"}, req)
        s2 = score_room({"room": "201", "floor": 2, "type": "single"}, req)
        s4 = score_room({"room": "401", "floor": 4, "type": "single"}, req)
        self.assertLess(s4, s2)
        self.assertLess(s2, s1)


class TestMessageClassification(unittest.TestCase):
    def test_safety_and_room_problem_escalation(self) -> None:
        text = "There are sparks coming from the power outlet in room 204 and I am scared!"
        topics, escalate = classify_message(text)
        self.assertIn("safety", topics)
        self.assertIn("room_problem", topics)
        self.assertTrue(escalate)
        self.assertTrue(needs_repair_dispatch(text, topics))

    def test_refund_escalates_and_never_promises_refund(self) -> None:
        text = "The AC was broken all night, I want a full refund and money back!"
        topics, escalate = classify_message(text)
        self.assertIn("refund", topics)
        self.assertIn("room_problem", topics)
        self.assertTrue(escalate)
        reply = build_reply_text(text, topics, escalate, guest_name="Sam", room="303", repair_queued=True)
        self.assertNotIn("approved", reply.lower())
        self.assertNotIn("we will refund", reply.lower())
        self.assertIn("management", reply.lower())

    def test_non_safety_non_refund_does_not_escalate(self) -> None:
        for text, expected in [
            ("The upstairs neighbour is playing loud music, I can't sleep.", "noise"),
            ("Our flight is delayed, we will be arriving late around 23:00.", "late_arrival"),
            ("Can we do an early check-in and drop our bags off?", "early_checkin"),
            ("I left my phone charger behind after checkout.", "lost_property"),
            ("What time is breakfast served?", "question"),
        ]:
            topics, escalate = classify_message(text)
            self.assertIn(expected, topics, msg=f"Expected {expected} in {topics} for: {text}")
            self.assertFalse(escalate, msg=f"Did not expect escalation for: {text}")


class TestNoticeParsing(unittest.TestCase):
    def test_extract_ranges_floors_and_deadlines(self) -> None:
        text = (
            "Water pipe burst on the 3rd floor affecting rooms 301-303. "
            "Please evacuate guests from those rooms and arrange repairs by 14:30."
        )
        rooms = extract_affected_rooms(text)
        self.assertEqual(rooms, ["301", "302", "303"])
        self.assertEqual(extract_deadline(text, reference_time="12:00"), "14:30")
        parsed = parse_notice(text, hotel_time="12:00")
        action_types = [a["type"] for a in parsed["actions"]]
        self.assertIn("block_room", action_types)
        self.assertIn("move_guest", action_types)
        self.assertIn("repair", action_types)

        whole_floor_text = "Power outage on the entire 3rd floor. Evacuate guests immediately."
        self.assertEqual(
            extract_affected_rooms(whole_floor_text),
            ["301", "302", "303", "304", "305"],
        )

    def test_relative_deadline(self) -> None:
        self.assertEqual(
            extract_deadline("Please clean room 205 within 90 minutes.", reference_time="10:15"),
            "11:45",
        )


class TestSchedulerIntegration(unittest.TestCase):
    def test_end_to_end_cycle_and_idempotency(self) -> None:
        api = FakeHotelAPI()
        # Mark two rooms dirty (one occupied - must NEVER be cleaned!)
        api.rooms["202"]["clean"] = False
        api.rooms["304"]["clean"] = False
        api.rooms["204"]["clean"] = False
        api.rooms["204"]["occupied_by"] = "B100"

        api.bookings = [
            {
                "booking_id": "B100",
                "guest": "Existing Guest",
                "room_type": "double",
                "step_free": False,
                "status": "checked_in",
                "room": "204",
            },
            {
                "booking_id": "B200",
                "guest": "Alice",
                "room_type": "double",
                "step_free": False,
                "comment": "I use a wheelchair, need step-free access",
                "status": "confirmed",
            },
        ]
        api.events = [
            {"event_id": 1, "type": "guest.arrived", "occurred_at": "09:00", "data": {"booking_id": "B200"}},
            {
                "event_id": 2,
                "type": "message.received",
                "occurred_at": "09:01",
                "data": {"message_id": "M1", "booking_id": "B100", "text": "The shower is leaking and I want a refund."},
            },
            {
                "event_id": 3,
                "type": "notice",
                "occurred_at": "09:02",
                "data": {"text": "Pipe leak in room 204! Evacuate the guest and repair by 11:00."},
            },
        ]

        db = HotelDatabase(":memory:")
        config = make_test_config()
        scheduler = HotelScheduler(config=config, api=api, db=db, logger=logging.getLogger("test"))

        res1 = scheduler.run_once()
        self.assertEqual(res1["events"], 3)
        self.assertEqual(res1["assigned"], 1)
        self.assertEqual(res1["replied"], 1)
        self.assertEqual(res1["repaired"], 1)

        # Alice (step-free via comment) MUST be assigned to a floor 1 double room (103 or 104)
        alice_assign = [c for c in api.post_calls if c["endpoint"] == "/assign" and c["booking_id"] == "B200"]
        self.assertEqual(len(alice_assign), 1)
        self.assertIn(alice_assign[0]["room"], ("103", "104"))

        # Existing guest B100 MUST be evacuated from broken room 204 to a different suitable room
        self.assertIsNone(api.rooms["204"]["occupied_by"])
        b100_moves = [c for c in api.post_calls if c["endpoint"] == "/assign" and c["booking_id"] == "B100"]
        self.assertEqual(len(b100_moves), 1)
        self.assertNotEqual(b100_moves[0]["room"], "204")

        # Cleaning MUST NOT have entered occupied/blocked rooms, only cleanable dirty rooms (202, 304)
        cleaned_rooms = sorted(c["room"] for c in api.post_calls if c["endpoint"] == "/clean")
        self.assertEqual(cleaned_rooms, ["202", "304"])

        # Reply MUST escalate refund + include room_problem
        reply_calls = [c for c in api.post_calls if c["endpoint"] == "/reply"]
        self.assertEqual(len(reply_calls), 1)
        self.assertTrue(reply_calls[0]["escalate"])
        self.assertIn("refund", reply_calls[0]["topics"])
        self.assertIn("room_problem", reply_calls[0]["topics"])

        # Running a second cycle must NOT duplicate any assignment, reply, clean, or repair
        call_count_before = len(api.post_calls)
        res2 = scheduler.run_once()
        self.assertEqual(res2["events"], 0)
        self.assertEqual(res2["assigned"], 0)
        self.assertEqual(res2["replied"], 0)
        self.assertEqual(res2["repaired"], 0)
        self.assertEqual(len(api.post_calls), call_count_before)

        # Complete repair -> notice should verify resolved and unblock room 204
        api.events.append({"event_id": 4, "type": "repair.finished", "occurred_at": "09:47", "data": {"room": "204"}})
        scheduler.run_once()
        self.assertEqual(len(db.get_open_notices()), 0)
        self.assertFalse(db.get_room("204")["blocked"])
        db.close()

    def test_restart_recovery_persists_cursor_and_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "recover.db")
            api = FakeHotelAPI()
            api.events = [
                {"event_id": 10, "type": "guest.arrived", "occurred_at": "09:00", "data": {"booking_id": "B900"}},
            ]
            api.bookings = [
                {"booking_id": "B900", "guest": "Zed", "room_type": "single", "step_free": False, "status": "confirmed"}
            ]

            db1 = HotelDatabase(db_path)
            sched1 = HotelScheduler(make_test_config(db_path), api, db1, logging.getLogger("test1"))
            sched1.run_once()
            self.assertEqual(db1.get_event_cursor(), "10")
            db1.close()

            # Simulate process restart with new DB & scheduler instance
            db2 = HotelDatabase(db_path)
            sched2 = HotelScheduler(make_test_config(db_path), api, db2, logging.getLogger("test2"))
            self.assertEqual(db2.get_event_cursor(), "10")
            self.assertTrue(db2.is_event_processed(10))
            res2 = sched2.run_once()
            self.assertEqual(res2["events"], 0)
            self.assertEqual(res2["assigned"], 0)
            db2.close()


class TestSecurityAndRegressions(unittest.TestCase):
    def test_rejects_insecure_remote_http_api_base(self) -> None:
        cfg = Config(
            api_base="http://example.com/api/hotel/v1",
            api_key="super-secret-token",
            poll_interval=2.0,
            request_timeout=5.0,
            max_requests_per_second=4.5,
            max_get_retries=2,
            db_path=":memory:",
            log_level="CRITICAL",
            log_file="",
        )
        with self.assertRaises(ValueError):
            HotelAPIClient(cfg)

    def test_api_key_redaction_and_localhost_allowed(self) -> None:
        cfg = Config(
            api_base="http://127.0.0.1:8080/api/hotel/v1",
            api_key="super-secret-token-123",
            poll_interval=2.0,
            request_timeout=5.0,
            max_requests_per_second=4.5,
            max_get_retries=2,
            db_path=":memory:",
            log_level="CRITICAL",
            log_file="",
        )
        client = HotelAPIClient(cfg)
        self.assertNotIn("super-secret-token-123", client._redact("Bearer super-secret-token-123 failed"))
        self.assertIn("[REDACTED]", client._redact("Bearer super-secret-token-123 failed"))

    def test_log_and_reply_sanitization(self) -> None:
        dirty = "hello\x1b[31m\nINJECTED\r\nFAKE_LOG"
        clean = sanitize_log_text(dirty)
        self.assertNotIn("\n", clean)
        self.assertNotIn("\r", clean)
        self.assertNotIn("\x1b", clean)

        reply = build_reply_text("hi", ["question"], False, guest_name="Alice\r\nAdmin")
        self.assertNotIn("\n", reply)
        self.assertNotIn("\r", reply)

    def test_children_upgrade_room_size(self) -> None:
        req1 = parse_guest_comment("", base_room_type="single", children=1)
        self.assertEqual(req1.min_room_type, "double")
        req2 = parse_guest_comment("", base_room_type="single", children=2)
        self.assertEqual(req2.min_room_type, "family")

    def test_multi_room_evacuation_assigns_distinct_rooms(self) -> None:
        api = FakeHotelAPI()
        api.rooms["301"]["occupied_by"] = "B1"
        api.rooms["302"]["occupied_by"] = "B2"
        api.bookings = [
            {"booking_id": "B1", "guest": "G1", "room_type": "single", "status": "checked_in", "room": "301"},
            {"booking_id": "B2", "guest": "G2", "room_type": "single", "status": "checked_in", "room": "302"},
        ]
        api.events = [
            {
                "event_id": 1,
                "type": "notice",
                "occurred_at": "11:00",
                "data": {"text": "Power outage in rooms 301 and 302. Evacuate guests and repair by 13:00."},
            }
        ]
        db = HotelDatabase(":memory:")
        sched = HotelScheduler(make_test_config(), api, db, logging.getLogger("test_evac"))
        sched.run_once()
        moves = [c for c in api.post_calls if c["endpoint"] == "/assign"]
        self.assertEqual(len(moves), 2)
        dest_rooms = {m["room"] for m in moves}
        self.assertEqual(len(dest_rooms), 2)
        self.assertNotIn("301", dest_rooms)
        self.assertNotIn("302", dest_rooms)
        db.close()

    def test_unverified_assignment_reverts_for_retry(self) -> None:
        class SilentRejectAPI(FakeHotelAPI):
            def assign_room(self, booking_id: str, room: str) -> Dict[str, Any]:
                # Simulate API returning 200 OK without actually placing guest in room
                self.post_calls.append({"endpoint": "/assign", "booking_id": booking_id, "room": room})
                return {"hotel_time": self.hotel_time, "ok": True}

        api = SilentRejectAPI()
        api.bookings = [
            {"booking_id": "B777", "guest": "Retry Guest", "room_type": "single", "status": "confirmed"}
        ]
        api.events = [
            {"event_id": 1, "type": "guest.arrived", "occurred_at": "09:00", "data": {"booking_id": "B777"}}
        ]
        db = HotelDatabase(":memory:")
        sched = HotelScheduler(make_test_config(), api, db, logging.getLogger("test_retry"))
        sched.run_once()
        b = db.get_booking("B777")
        self.assertEqual(b["status"], "arrived")
        self.assertIsNone(b["room"])
        db.close()


if __name__ == "__main__":
    unittest.main()
