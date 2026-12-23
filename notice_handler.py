from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Set

from config import add_hotel_minutes, hotel_time_to_minutes, minutes_to_hotel_time
from database import HotelDatabase
from logger import sanitize_log_text
from repair_manager import RepairManager
from room_allocator import RoomAllocator, infer_floor, infer_room_type

ALL_HOTEL_ROOMS = [
    f"{floor}0{num}" for floor in range(1, 5) for num in range(1, 6)
]


def extract_affected_rooms(text: str, rooms: Optional[List[Dict[str, Any]]] = None) -> List[str]:
    """Extract all affected room IDs from a natural-language notice."""
    low = (text or "").lower()
    known_rooms = {str(r["room"]) for r in rooms} if rooms else set(ALL_HOTEL_ROOMS)
    found: Set[str] = set()

    # Room ranges like "301-304" or "301 to 304" or "301 through 304"
    for m in re.finditer(r"\b([1-4]0[1-5])\s*(?:-|–|to|through)\s*([1-4]0[1-5])\b", low):
        start, end = int(m.group(1)), int(m.group(2))
        if start > end:
            start, end = end, start
        for r_int in range(start, end + 1):
            rid = str(r_int)
            if rid in known_rooms:
                found.add(rid)

    # Explicit room numbers like "room 304", "301, 302 and 303"
    for m in re.finditer(r"\b([1-4]0[1-5])\b", low):
        rid = m.group(1)
        if rid in known_rooms:
            found.add(rid)

    # Whole-floor references ("floor 3", "3rd floor", "third floor", "entire 2nd floor")
    word_to_floor = {"first": 1, "second": 2, "third": 3, "fourth": 4, "ground": 1}
    floor_nums: Set[int] = set()
    for m in re.finditer(r"\b(?:floor\s+([1-4])|([1-4])(?:st|nd|rd|th)\s+floor)\b", low):
        fl = int(m.group(1) or m.group(2))
        floor_nums.add(fl)
    for word, fl in word_to_floor.items():
        if re.search(rf"\b{word}\s+floor\b", low):
            floor_nums.add(fl)

    # Only expand a floor to all rooms on that floor if the notice isn't already naming specific rooms
    # OR explicitly says "all rooms on floor X" / "entire floor X" / "whole floor X"
    expand_floors = (
        not found
        or bool(re.search(r"\b(?:all|every|entire|whole)\b.*\bfloor\b|\bfloor\b.*\b(?:closed|evacuat|outage|shut|no water|no power|affected)\b", low))
    )
    if floor_nums and expand_floors:
        for rid in known_rooms:
            if infer_floor(rid) in floor_nums:
                found.add(rid)

    # Room type sweep ("all family rooms", "every single room")
    for rtype in ("single", "double", "family"):
        if re.search(rf"\b(?:all|every)\s+{rtype}\s+rooms?\b", low):
            for rid in known_rooms:
                if infer_room_type(rid) == rtype:
                    found.add(rid)

    return sorted(found)


def extract_deadline(text: str, reference_time: Optional[str] = None) -> Optional[str]:
    """Extract an operational deadline time (HH:MM) from a natural-language notice."""
    low = (text or "").lower()

    # Relative deadlines: "within 2 hours", "in 90 minutes", "within 45 min"
    rel_hour = re.search(r"\b(?:within|in|next)\s+(\d+(?:\.\d+)?)\s*(?:hours?|hrs?)\b", low)
    if rel_hour and reference_time:
        mins = int(round(float(rel_hour.group(1)) * 60))
        return add_hotel_minutes(reference_time, mins)

    rel_min = re.search(r"\b(?:within|in|next)\s+(\d+)\s*(?:minutes?|mins?)\b", low)
    if rel_min and reference_time:
        return add_hotel_minutes(reference_time, int(rel_min.group(1)))

    # Absolute 12h time with AM/PM: "by 2:30 pm", "before 11 am"
    ampm = re.search(r"\b(?:by|before|until|deadline(?:\s+is)?|no later than)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", low)
    if ampm:
        hour = int(ampm.group(1))
        minute = int(ampm.group(2) or 0)
        suffix = ampm.group(3)
        if suffix == "pm" and hour != 12:
            hour += 12
        elif suffix == "am" and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return f"{hour:02d}:{minute:02d}"

    # Absolute 24h time: "by 14:30", "before 16:00"
    hhmm = re.search(r"\b(?:by|before|until|deadline(?:\s+is)?|no later than)\s+(\d{1,2}):(\d{2})\b", low)
    if hhmm:
        hour, minute = int(hhmm.group(1)), int(hhmm.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return f"{hour:02d}:{minute:02d}"

    # Fallback: any HH:MM appearing near "deadline" or at the end
    any_hhmm = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", low)
    if any_hhmm:
        return f"{int(any_hhmm.group(1)):02d}:{int(any_hhmm.group(2)):02d}"

    return None


def parse_notice(
    text: str,
    hotel_time: Optional[str] = None,
    rooms: Optional[List[Dict[str, Any]]] = None,
    bookings: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Parse a plain-English operational notice into a structured action plan."""
    raw = (text or "").strip()
    low = raw.lower()

    affected_rooms = extract_affected_rooms(raw, rooms=rooms)
    deadline = extract_deadline(raw, reference_time=hotel_time)

    # Identify explicitly mentioned guest names or booking IDs
    affected_guests: List[str] = []
    if bookings:
        for b in bookings:
            bid = str(b.get("booking_id") or "").strip()
            guest = str(b.get("guest") or "").strip()
            if bid and bid.lower() in low:
                affected_guests.append(bid)
            elif guest and len(guest) >= 3 and guest.lower() in low:
                affected_guests.append(f"{guest} ({bid})")

    # Classify required action types flexibly without hardcoding any specific incident
    move_patterns = [
        r"\bevacuat",
        r"\bmove\s+(?:the\s+|all\s+|any\s+)?guest",
        r"\brelocat",
        r"\bvacat",
        r"\bout\s+of\s+service\b",
        r"\buninhabitable\b",
        r"\bcannot\s+stay\b",
        r"\bcan'?t\s+stay\b",
        r"\bunsafe\b",
        r"\bmust\s+leave\b",
        r"\bclose(?:d)?\s+(?:for|until|due|the)\b",
        r"\bflood",
        r"\bburst\s+pipe\b",
        r"\bgas\s+leak\b",
        r"\bfire\b",
        r"\bsmoke\b",
        r"\bpower\s+(?:outage|cut|failure|out)\b",
        r"\bno\s+water\b",
        r"\bwater\s+(?:shut[\s-]*off|outage|cut|leak)\b",
        r"\bno\s+heating\b",
        r"\bno\s+electricity\b",
    ]
    block_patterns = move_patterns + [
        r"\bdo\s+not\s+(?:assign|put|book|check[\s-]*in)\b",
        r"\bdon'?t\s+(?:assign|put|book|check[\s-]*in)\b",
        r"\bunavailable\b",
        r"\bblocked\b",
        r"\bclosed\b",
    ]
    repair_patterns = [
        r"\brepair",
        r"\bfix\b",
        r"\bmaintenance\b",
        r"\bbroken\b",
        r"\bleak",
        r"\bburst\b",
        r"\bpipe\b",
        r"\bflood",
        r"\bpower\b",
        r"\belectric",
        r"\bheating\b",
        r"\bboiler\b",
        r"\bair[\s-]*con",
        r"\ba/?c\b",
        r"\bwater\b",
        r"\bwindow\b",
        r"\block\b",
        r"\bdamag",
        r"\bfault",
        r"\boutage\b",
    ]
    clean_patterns = [
        r"\bclean",
        r"\bsanitiz",
        r"\bdisinfect",
        r"\bspill",
        r"\bmess\b",
        r"\bdirty\b",
        r"\bmud\b",
        r"\bglass\b",
        r"\bsmoke\b",
        r"\bdeep\s+clean\b",
        r"\bhousekeeping\b",
    ]
    reopen_patterns = [
        r"\bre[\s-]*open",
        r"\bback\s+(?:in\s+service|online|normal)\b",
        r"\bresolved\b",
        r"\ball\s+clear\b",
        r"\bclear\s+to\s+use\b",
    ]

    needs_move = any(re.search(p, low) for p in move_patterns)
    needs_block = any(re.search(p, low) for p in block_patterns)
    needs_repair = any(re.search(p, low) for p in repair_patterns)
    needs_clean = any(re.search(p, low) for p in clean_patterns)
    is_reopen = any(re.search(p, low) for p in reopen_patterns)

    if is_reopen and not (needs_move or needs_repair or needs_clean):
        actions = [{"type": "unblock_room", "rooms": affected_rooms, "status": "pending"}]
        verification = "Confirm affected rooms are unblocked and available in /rooms."
    else:
        actions: List[Dict[str, Any]] = []
        if needs_block and affected_rooms:
            actions.append({"type": "block_room", "rooms": affected_rooms, "status": "pending"})
        if needs_move and affected_rooms:
            actions.append({"type": "move_guest", "rooms": affected_rooms, "status": "pending"})
        if needs_repair and affected_rooms:
            actions.append({"type": "repair", "rooms": affected_rooms, "status": "pending"})
        if needs_clean and affected_rooms:
            actions.append({"type": "clean", "rooms": affected_rooms, "status": "pending"})
        if not actions:
            actions.append({"type": "manual_review", "rooms": affected_rooms, "status": "pending"})

        ver_parts = []
        if needs_move:
            ver_parts.append("Confirm no guest remains in affected rooms via /rooms.")
        if needs_repair:
            ver_parts.append("Confirm repair dispatched and repair.finished received for affected rooms.")
        if needs_clean:
            ver_parts.append("Confirm affected rooms are clean=true in /rooms.")
        if not ver_parts:
            ver_parts.append("Verify notice outcome via /rooms, /events, and /status.")
        verification = " ".join(ver_parts)

    return {
        "summary": raw[:220],
        "affected_rooms": affected_rooms,
        "affected_guests": affected_guests,
        "deadline": deadline,
        "actions": actions,
        "verification": verification,
    }


class NoticeHandler:
    """Interprets, executes, and verifies natural-language operational notices."""

    def __init__(
        self,
        db: HotelDatabase,
        allocator: RoomAllocator,
        repair_manager: RepairManager,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.db = db
        self.allocator = allocator
        self.repair_manager = repair_manager
        self.logger = logger or logging.getLogger("hotel_agent.notice")

    def register_notice(self, event_id: str, text: str, hotel_time: Optional[str]) -> Dict[str, Any]:
        """Parse and persist a newly received notice event."""
        rooms = self.db.get_all_rooms()
        bookings = self.db.get_all_bookings()
        parsed = parse_notice(text, hotel_time=hotel_time, rooms=rooms, bookings=bookings)
        plan = parsed["actions"]

        self.db.upsert_notice(
            event_id=str(event_id),
            text=text,
            received_at=hotel_time,
            deadline=parsed.get("deadline"),
            parsed=parsed,
            plan=plan,
            status="pending",
        )

        self.logger.warning("=" * 72)
        self.logger.warning("OPERATIONAL NOTICE RECEIVED (event_id=%s, time=%s)", event_id, hotel_time or "?")
        self.logger.warning("TEXT: %s", sanitize_log_text(text, max_len=600))
        self.logger.warning(
            "PLAN: rooms=%s | deadline=%s | actions=%s",
            parsed["affected_rooms"],
            parsed.get("deadline") or "unspecified",
            [a["type"] for a in plan],
        )
        self.logger.warning("VERIFY: %s", parsed["verification"])
        self.logger.warning("=" * 72)
        return parsed

    def execute_and_verify_open_notices(self, hotel_time: Optional[str]) -> None:
        """Progress all open notices and confirm completion against live API/DB state."""
        open_notices = self.db.get_open_notices()
        if not open_notices:
            return

        rooms_by_id = {r["room"]: r for r in self.db.get_all_rooms()}

        for notice in open_notices:
            event_id = notice["event_id"]
            text = notice["text"]
            parsed = notice.get("parsed") or {}
            plan: List[Dict[str, Any]] = notice.get("plan") or parsed.get("actions") or []
            affected_rooms: List[str] = parsed.get("affected_rooms") or []
            affected_set = set(affected_rooms)

            all_done = True
            notes: List[str] = []

            for step in plan:
                atype = step.get("type")
                target_rooms = step.get("rooms") or affected_rooms

                if atype == "unblock_room":
                    for rid in target_rooms:
                        self.db.set_room_flags(rid, clear_block=True)
                    step["status"] = "done"
                    notes.append(f"unblocked {target_rooms}")

                elif atype == "block_room":
                    for rid in target_rooms:
                        room = rooms_by_id.get(rid)
                        if room and not room.get("blocked"):
                            self.db.set_room_flags(rid, blocked=True, blocked_reason=f"notice {event_id}")
                    step["status"] = "done"
                    notes.append(f"blocked {target_rooms}")

                elif atype == "move_guest":
                    still_occupied = []
                    reserved_for_moves = set(affected_set)
                    for rid in target_rooms:
                        room = rooms_by_id.get(rid)
                        if room and room.get("occupied_by"):
                            moved_to = self.allocator.move_guest_from_room(
                                rid,
                                reason=f"notice {event_id}",
                                hotel_time=hotel_time,
                                exclude_rooms=reserved_for_moves,
                            )
                            if not moved_to:
                                still_occupied.append(rid)
                            else:
                                reserved_for_moves.add(moved_to)
                                if rid in rooms_by_id:
                                    rooms_by_id[rid]["occupied_by"] = None
                                if moved_to in rooms_by_id:
                                    rooms_by_id[moved_to]["occupied_by"] = room.get("occupied_by")
                    if still_occupied:
                        step["status"] = "pending"
                        all_done = False
                        notes.append(f"awaiting move from {still_occupied}")
                    else:
                        step["status"] = "done"
                        notes.append(f"verified vacated {target_rooms}")

                elif atype == "repair":
                    pending_repair = []
                    for rid in target_rooms:
                        room = rooms_by_id.get(rid)
                        if not room:
                            continue
                        if step.get("status") != "queued" and step.get("status") != "done":
                            self.repair_manager.queue_repair(
                                rid,
                                reason=f"notice {event_id}: {text}",
                                hotel_time=hotel_time,
                            )
                            room = self.db.get_room(rid) or room
                        if room.get("needs_repair") or self.db.has_active_repair_job(rid):
                            pending_repair.append(rid)
                    if pending_repair:
                        step["status"] = "queued"
                        all_done = False
                        notes.append(f"awaiting repair finish for {pending_repair}")
                    else:
                        step["status"] = "done"
                        notes.append(f"verified repairs complete for {target_rooms}")

                elif atype == "clean":
                    still_dirty = []
                    for rid in target_rooms:
                        room = rooms_by_id.get(rid)
                        if room and not room.get("clean"):
                            still_dirty.append(rid)
                    if still_dirty:
                        step["status"] = "pending"
                        all_done = False
                        notes.append(f"awaiting clean for {still_dirty}")
                    else:
                        step["status"] = "done"
                        notes.append(f"verified clean for {target_rooms}")

                elif atype == "manual_review":
                    step["status"] = "needs_review"
                    all_done = False
                    notes.append("flagged for operator review")

            if all_done and plan:
                # Unblock affected rooms once every required action is verified complete
                for rid in affected_rooms:
                    room = self.db.get_room(rid)
                    if room and room.get("blocked") and not room.get("needs_repair"):
                        self.db.set_room_flags(rid, clear_block=True)
                self.db.update_notice_status(
                    event_id,
                    status="resolved",
                    verification_notes="; ".join(notes),
                    resolved_at=hotel_time,
                    plan=plan,
                )
                self.logger.info("NOTICE RESOLVED & VERIFIED (event_id=%s): %s", event_id, "; ".join(notes))
            else:
                new_status = "needs_review" if any(s.get("status") == "needs_review" for s in plan) else "in_progress"
                self.db.update_notice_status(
                    event_id,
                    status=new_status,
                    verification_notes="; ".join(notes),
                    plan=plan,
                )
                # Log deadline countdown if available
                deadline = notice.get("deadline")
                if deadline and hotel_time:
                    now_m = hotel_time_to_minutes(hotel_time)
                    due_m = hotel_time_to_minutes(deadline)
                    if now_m is not None and due_m is not None:
                        rem = due_m - now_m
                        if rem <= 30:
                            self.logger.warning(
                                "URGENT NOTICE %s deadline %s (%dm remaining): %s",
                                event_id,
                                deadline,
                                rem,
                                "; ".join(notes),
                            )
