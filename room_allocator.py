from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from api_client import HotelAPIClient, HotelAPIError
from config import hotel_minutes_between
from database import HotelDatabase

ROOM_RANK = {
    "single": 1,
    "double": 2,
    "family": 3,
}

WAITING_STATUSES = {"arrived", "waiting", "pending_room"}
ACTIVE_STAY_STATUSES = {"checked_in", "in_house", "staying", "occupied"}
TERMINAL_STATUSES = {"cancelled", "checked_out", "departed", "no_show", "left"}


def infer_room_type(room_id: str, api_room_type: Optional[str] = None) -> str:
    """Determine room type from API field or room number convention."""
    if api_room_type:
        norm = str(api_room_type).strip().lower()
        if norm in ROOM_RANK:
            return norm
        if "single" in norm:
            return "single"
        if "double" in norm or "twin" in norm:
            return "double"
        if "family" in norm or "suite" in norm:
            return "family"
    s = str(room_id).strip()
    if s and s[-1].isdigit():
        last = int(s[-1])
        if last in (1, 2):
            return "single"
        if last in (3, 4):
            return "double"
        if last == 5:
            return "family"
    return "single"


def infer_floor(room_id: str, api_floor: Optional[Any] = None) -> int:
    if api_floor is not None:
        try:
            return int(api_floor)
        except (TypeError, ValueError):
            pass
    s = str(room_id).strip()
    if s and s[0].isdigit():
        return int(s[0])
    return 1


@dataclass
class RoomRequirements:
    min_room_type: str = "single"
    step_free: bool = False
    prefer_floor_1: bool = False
    preferred_floor: Optional[int] = None
    avoid_floor_1: bool = False
    prefer_high_floor: bool = False
    prefer_low_floor: bool = False
    prefer_quiet: bool = False
    preferred_rooms: Set[str] = field(default_factory=set)
    avoid_rooms: Set[str] = field(default_factory=set)
    notes: List[str] = field(default_factory=list)


def parse_guest_comment(comment: Optional[str], base_room_type: str = "single", base_step_free: bool = False, children: int = 0) -> RoomRequirements:
    """Extract room-selection constraints and soft preferences from a booking comment."""
    norm_base = infer_room_type("", base_room_type) if base_room_type else "single"
    req = RoomRequirements(
        min_room_type=norm_base,
        step_free=bool(base_step_free),
    )
    if children and children >= 2 and ROOM_RANK[req.min_room_type] < ROOM_RANK["family"]:
        req.min_room_type = "family"
        req.notes.append(f"Booking lists {children} children; upgraded min room type to family")
    elif children and children == 1 and ROOM_RANK[req.min_room_type] < ROOM_RANK["double"]:
        req.min_room_type = "double"
        req.notes.append("Booking lists 1 child; upgraded min room type to at least double")
    elif children and children > 0:
        req.notes.append(f"Booking lists {children} child(ren)")

    if not comment:
        return req

    text = str(comment).strip()
    low = text.lower()

    # Accessibility / step-free (hard constraint: must be floor 1)
    step_free_patterns = [
        r"\bstep[\s-]*free\b",
        r"\bwheel[\s-]*chair\b",
        r"\bno stairs\b",
        r"\bavoid stairs\b",
        r"\bcan(?:'|no)t (?:do|use|climb) stairs\b",
        r"\bunable to (?:do|use|climb) stairs\b",
        r"\bdifficulty (?:with|climbing) stairs\b",
        r"\bground floor only\b",
        r"\bmust be (?:on )?(?:the )?(?:ground|first|1st) floor\b",
        r"\bfloor 1 only\b",
        r"\bmobility\b",
        r"\bwalker\b",
        r"\bcrutches\b",
        r"\baccessible room\b",
        r"\bdisability\b",
        r"\bdisabled\b",
        r"\bbad knee\b",
        r"\bbroken leg\b",
        r"\bhip replacement\b",
    ]
    if any(re.search(p, low) for p in step_free_patterns):
        req.step_free = True
        req.notes.append("Hard constraint: step-free (floor 1)")

    # Soft ground/first floor preference (stroller, elderly, heavy luggage)
    soft_floor1_patterns = [
        r"\bground floor\b",
        r"\b(?:first|1st) floor\b",
        r"\bfloor 1\b",
        r"\bstroller\b",
        r"\bpram\b",
        r"\bbuggy\b",
        r"\bheavy luggage\b",
        r"\belderly\b",
        r"\bgrandmother\b",
        r"\bgrandfather\b",
    ]
    if not req.step_free and any(re.search(p, low) for p in soft_floor1_patterns):
        req.prefer_floor_1 = True
        req.prefer_low_floor = True
        req.notes.append("Soft preference: floor 1 / low floor")

    # Capacity / room size upgrades mentioned in comments
    family_patterns = [
        r"\bfamily room\b",
        r"\bfamily with\b",
        r"\b(?:with|bringing|have|got)\s+(?:\d+|two|three|four|our|young)?\s*(?:kid|kids|child|children|toddler|baby|infant)\b",
        r"\bcrib\b",
        r"\bcot\b",
        r"\bextra bed\b",
        r"\b3 guests\b",
        r"\b4 guests\b",
        r"\b5 guests\b",
        r"\bfour of us\b",
        r"\bthree of us\b",
        r"\bfamily of\b",
    ]
    double_patterns = [
        r"\bdouble room\b",
        r"\bdouble bed\b",
        r"\btwin beds?\b",
        r"\btwo beds\b",
        r"\bcouple\b",
        r"\b2 guests\b",
        r"\btwo of us\b",
        r"\bmy partner\b",
        r"\bmy wife\b",
        r"\bmy husband\b",
        r"\bhoneymoon\b",
    ]
    if any(re.search(p, low) for p in family_patterns):
        if ROOM_RANK[req.min_room_type] < ROOM_RANK["family"]:
            req.min_room_type = "family"
            req.notes.append("Upgraded minimum room type to family from comment")
    elif any(re.search(p, low) for p in double_patterns):
        if ROOM_RANK[req.min_room_type] < ROOM_RANK["double"]:
            req.min_room_type = "double"
            req.notes.append("Upgraded minimum room type to double from comment")

    # Specific floor preferences
    if re.search(r"\b(?:top|highest|upper|high|higher)\s+floor\b", low):
        req.prefer_high_floor = True
        req.notes.append("Soft preference: high/top floor")
    if re.search(r"\b(?:low|lower)\s+floor\b", low):
        req.prefer_low_floor = True
        req.notes.append("Soft preference: low floor")
    if re.search(r"\b(?:not|avoid|away from)\s+(?:the\s+)?(?:ground|first|1st)\s+floor\b", low):
        req.avoid_floor_1 = True
        req.notes.append("Soft preference: avoid floor 1")

    floor_match = re.search(r"\bfloor\s+([1-4])\b|\b([1-4])(?:st|nd|rd|th)\s+floor\b", low)
    if floor_match:
        fl = int(floor_match.group(1) or floor_match.group(2))
        req.preferred_floor = fl
        req.notes.append(f"Soft preference: floor {fl}")

    # Quiet preference
    quiet_patterns = [
        r"\bquiet\b",
        r"\bpeaceful\b",
        r"\blight sleeper\b",
        r"\bsensitive to noise\b",
        r"\baway from (?:noise|street|lobby|stairs|elevator|lift)\b",
        r"\bnoise\b",
        r"\bsilent\b",
        r"\brest\b",
    ]
    if any(re.search(p, low) for p in quiet_patterns):
        req.prefer_quiet = True
        req.notes.append("Soft preference: quiet room (prefer higher floor)")

    # Specific room numbers preferred or avoided (101-405)
    for m in re.finditer(r"\b(not|avoid|except|no)\s+(?:room\s+)?([1-4]0[1-5])\b", low):
        req.avoid_rooms.add(m.group(2))
        req.notes.append(f"Avoid room {m.group(2)}")

    for m in re.finditer(r"\b(?:room|prefer|request|like|want)\s+(?:room\s+)?([1-4]0[1-5])\b", low):
        room_no = m.group(1)
        if room_no not in req.avoid_rooms:
            req.preferred_rooms.add(room_no)
            req.notes.append(f"Prefer room {room_no}")

    return req


def is_room_suitable(
    room: Dict[str, Any],
    req: RoomRequirements,
    *,
    allow_dirty: bool = False,
    reserved_rooms: Optional[Set[str]] = None,
) -> Tuple[bool, str]:
    """Check whether a room satisfies all hard rules for a booking."""
    room_id = str(room.get("room", ""))
    if room.get("blocked"):
        return False, f"room {room_id} is blocked ({room.get('blocked_reason') or 'notice'})"
    if room.get("needs_repair"):
        return False, f"room {room_id} needs repair"
    if room.get("occupied_by"):
        return False, f"room {room_id} is occupied by {room.get('occupied_by')}"
    if room.get("cleaner_inside"):
        return False, f"room {room_id} has a cleaner inside"
    if not allow_dirty and not room.get("clean", True):
        return False, f"room {room_id} is dirty"
    if reserved_rooms and room_id in reserved_rooms:
        return False, f"room {room_id} is already reserved"

    floor = infer_floor(room_id, room.get("floor"))
    if req.step_free and floor != 1:
        return False, f"room {room_id} is on floor {floor}, guest requires floor 1 (step-free)"

    room_type = infer_room_type(room_id, room.get("room_type") or room.get("type"))
    if ROOM_RANK.get(room_type, 1) < ROOM_RANK.get(req.min_room_type, 1):
        return False, f"room {room_id} is {room_type}, smaller than required {req.min_room_type}"

    return True, "suitable"


def score_room(
    room: Dict[str, Any],
    req: RoomRequirements,
    *,
    reserve_floor1_for_accessibility: bool = True,
) -> Tuple[int, int, str]:
    """Return a sort key where LOWER tuple is BETTER."""
    room_id = str(room.get("room", ""))
    floor = infer_floor(room_id, room.get("floor"))
    room_type = infer_room_type(room_id, room.get("room_type") or room.get("type"))
    size_diff = ROOM_RANK[room_type] - ROOM_RANK[req.min_room_type]

    penalty = 0

    # Strongly prefer exact room size match so family/double rooms aren't wasted
    penalty += size_diff * 40

    # Preserve floor 1 for step-free guests unless this guest needs or prefers floor 1
    if reserve_floor1_for_accessibility and not req.step_free and not req.prefer_floor_1:
        if floor == 1:
            penalty += 50

    # Preferred/avoided specific room
    if room_id in req.avoid_rooms:
        penalty += 30
    if req.preferred_rooms and room_id in req.preferred_rooms:
        penalty -= 60

    # Floor preferences
    if req.preferred_floor is not None:
        if floor == req.preferred_floor:
            penalty -= 25
        else:
            penalty += abs(floor - req.preferred_floor) * 5

    if req.prefer_floor_1 and floor == 1:
        penalty -= 25
    if req.avoid_floor_1 and floor == 1:
        penalty += 25

    if req.prefer_high_floor:
        penalty += (4 - floor) * 6
    if req.prefer_low_floor and not req.prefer_floor_1:
        penalty += (floor - 1) * 6

    # Quiet preference: higher floor is a safe heuristic using only known API attributes (floor/room)
    if req.prefer_quiet:
        penalty += (4 - floor) * 8

    return (penalty, size_diff, room_id)


class RoomAllocator:
    """Assigns suitable free, clean rooms to arriving guests and handles necessary moves."""

    def __init__(
        self,
        api: HotelAPIClient,
        db: HotelDatabase,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.api = api
        self.db = db
        self.logger = logger or logging.getLogger("hotel_agent.allocator")

    def select_best_room(
        self,
        booking: Dict[str, Any],
        rooms: List[Dict[str, Any]],
        reserved_rooms: Optional[Set[str]] = None,
    ) -> Optional[Tuple[Dict[str, Any], RoomRequirements]]:
        req = parse_guest_comment(
            booking.get("comment"),
            base_room_type=booking.get("room_type") or "single",
            base_step_free=bool(booking.get("step_free")),
            children=int(booking.get("children") or 0),
        )
        candidates: List[Tuple[Tuple[int, int, str], Dict[str, Any]]] = []
        for room in rooms:
            ok, _ = is_room_suitable(room, req, reserved_rooms=reserved_rooms)
            if ok:
                candidates.append((score_room(room, req), room))

        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        return candidates[0][1], req

    def _is_guest_currently_in_room(self, booking: Dict[str, Any], rooms_by_id: Dict[str, Dict[str, Any]]) -> Optional[str]:
        bid = str(booking.get("booking_id", ""))
        guest = str(booking.get("guest") or "").strip().lower()
        for room_id, room in rooms_by_id.items():
            occ = str(room.get("occupied_by") or "").strip()
            if not occ:
                continue
            if occ == bid or (guest and occ.lower() == guest):
                return room_id
        return None

    def assign_waiting_guests(self, hotel_time: Optional[str]) -> List[Dict[str, Any]]:
        """Immediately assign suitable free, clean rooms to arrived/waiting guests."""
        rooms = self.db.get_all_rooms()
        rooms_by_id = {r["room"]: r for r in rooms}
        bookings = self.db.get_all_bookings()

        # Find bookings that are waiting for a room right now
        waiting: List[Dict[str, Any]] = []
        for b in bookings:
            status = (b.get("status") or "").lower()
            if status in TERMINAL_STATUSES:
                continue
            if status in WAITING_STATUSES:
                current_room = self._is_guest_currently_in_room(b, rooms_by_id)
                if current_room:
                    # Already checked in per live /rooms!
                    self.db.update_booking_fields(b["booking_id"], status="checked_in", room=current_room)
                    continue
                waiting.append(b)

        if not waiting:
            return []

        # Prioritize:
        # 1. Step-free guests first (floor 1 is scarce)
        # 2. Guests who have been waiting longest (closest to 30-min deadline)
        # 3. Family bookings (only 4 family rooms in the hotel)
        def priority_key(b: Dict[str, Any]) -> Tuple[int, int, int, str]:
            req = parse_guest_comment(
                b.get("comment"),
                base_room_type=b.get("room_type") or "single",
                base_step_free=bool(b.get("step_free")),
                children=int(b.get("children") or 0),
            )
            waited = hotel_minutes_between(b.get("arrived_at"), hotel_time)
            waited_score = -(waited if waited is not None else 0)
            return (
                0 if req.step_free else 1,
                waited_score,
                -ROOM_RANK.get(req.min_room_type, 1),
                str(b.get("booking_id", "")),
            )

        waiting.sort(key=priority_key)

        assigned_results: List[Dict[str, Any]] = []
        reserved_rooms: Set[str] = set()

        for b in waiting:
            bid = str(b["booking_id"])
            guest = b.get("guest") or bid

            # If booking already has a room assigned, check if it's still valid and ready
            pre_room_id = b.get("room")
            if pre_room_id and pre_room_id in rooms_by_id:
                pre_room = rooms_by_id[pre_room_id]
                req = parse_guest_comment(
                    b.get("comment"),
                    base_room_type=b.get("room_type") or "single",
                    base_step_free=bool(b.get("step_free")),
                    children=int(b.get("children") or 0),
                )
                ok, _ = is_room_suitable(pre_room, req, reserved_rooms=reserved_rooms)
                if ok:
                    chosen_room = pre_room
                else:
                    chosen = self.select_best_room(b, rooms, reserved_rooms=reserved_rooms)
                    chosen_room, req = (chosen[0], chosen[1]) if chosen else (None, req)
            else:
                chosen = self.select_best_room(b, rooms, reserved_rooms=reserved_rooms)
                if chosen:
                    chosen_room, req = chosen
                else:
                    chosen_room = None
                    req = parse_guest_comment(
                        b.get("comment"),
                        base_room_type=b.get("room_type") or "single",
                        base_step_free=bool(b.get("step_free")),
                        children=int(b.get("children") or 0),
                    )

            if not chosen_room:
                waited = hotel_minutes_between(b.get("arrived_at"), hotel_time)
                self.logger.warning(
                    "NO SUITABLE ROOM YET for waiting guest %s (booking=%s, need=%s, step_free=%s, waited=%sm)",
                    guest,
                    bid,
                    req.min_room_type,
                    req.step_free,
                    waited if waited is not None else "?",
                )
                continue

            room_id = chosen_room["room"]
            reason = f"arrived_guest; min={req.min_room_type}; step_free={req.step_free}"
            if req.notes:
                reason += f"; notes={' | '.join(req.notes)}"

            try:
                resp = self.api.assign_room(bid, room_id)
                reserved_rooms.add(room_id)
                assign_id = self.db.record_assignment(bid, room_id, hotel_time, reason=reason, verified=False)
                self.db.update_booking_fields(bid, status="checked_in", room=room_id)
                self.db.log_action("assign", f"{bid}->{room_id}", hotel_time, {"reason": reason, "response": resp}, True)
                self.logger.info(
                    "Assigned %s (%s) -> room %s (%s, floor %s) [%s]",
                    guest,
                    bid,
                    room_id,
                    infer_room_type(room_id, chosen_room.get("room_type")),
                    infer_floor(room_id, chosen_room.get("floor")),
                    reason,
                )
                assigned_results.append(
                    {"booking_id": bid, "room": room_id, "assignment_id": assign_id, "verified": False}
                )
            except HotelAPIError as exc:
                self.db.log_action("assign", f"{bid}->{room_id}", hotel_time, {"reason": reason}, False, error=str(exc))
                self.logger.error("Failed to assign %s -> %s: %s", bid, room_id, exc)

        return assigned_results

    def move_guest_from_room(
        self,
        room_id: str,
        reason: str,
        hotel_time: Optional[str],
        exclude_rooms: Optional[Set[str]] = None,
    ) -> Optional[str]:
        """Move a currently checked-in guest out of `room_id` for a genuine operational reason."""
        rooms = self.db.get_all_rooms()
        rooms_by_id = {r["room"]: r for r in rooms}
        source_room = rooms_by_id.get(str(room_id))
        if not source_room or not source_room.get("occupied_by"):
            return None

        occupant = str(source_room["occupied_by"]).strip()
        booking = self._find_booking_for_occupant(occupant)
        if not booking:
            self.logger.error(
                "Cannot move occupant '%s' from room %s: matching booking not found",
                occupant,
                room_id,
            )
            return None

        reserved = set(exclude_rooms or set())
        reserved.add(str(room_id))

        chosen = self.select_best_room(booking, rooms, reserved_rooms=reserved)
        if not chosen:
            self.logger.error(
                "Cannot move guest %s (%s) from room %s: no suitable free clean room available!",
                occupant,
                booking["booking_id"],
                room_id,
            )
            return None

        new_room, req = chosen
        new_room_id = new_room["room"]
        bid = booking["booking_id"]
        try:
            resp = self.api.assign_room(bid, new_room_id)
            self.db.record_assignment(bid, new_room_id, hotel_time, reason=f"move:{reason}", verified=False)
            self.db.update_booking_fields(bid, status="checked_in", room=new_room_id)
            # Update local room state immediately so subsequent moves in the same cycle
            # cannot pick the same destination room before the next /rooms sync.
            self.db.upsert_room(
                {**source_room, "room": str(room_id), "occupied_by": None},
                hotel_time=hotel_time,
            )
            self.db.upsert_room(
                {**new_room, "room": new_room_id, "occupied_by": str(bid)},
                hotel_time=hotel_time,
            )
            self.db.log_action(
                "move",
                f"{bid}:{room_id}->{new_room_id}",
                hotel_time,
                {"reason": reason, "notes": req.notes, "response": resp},
                True,
            )
            self.logger.warning(
                "MOVED guest %s (%s) from room %s -> %s (reason: %s)",
                booking.get("guest") or occupant,
                bid,
                room_id,
                new_room_id,
                reason,
            )
            return new_room_id
        except HotelAPIError as exc:
            self.db.log_action(
                "move",
                f"{bid}:{room_id}->{new_room_id}",
                hotel_time,
                {"reason": reason},
                False,
                error=str(exc),
            )
            self.logger.error("Failed to move %s from %s -> %s: %s", bid, room_id, new_room_id, exc)
            return None

    def _find_booking_for_occupant(self, occupant: str) -> Optional[Dict[str, Any]]:
        occ_low = occupant.strip().lower()
        for b in self.db.get_all_bookings():
            if str(b.get("booking_id", "")).strip().lower() == occ_low:
                return b
        for b in self.db.get_all_bookings():
            if str(b.get("guest") or "").strip().lower() == occ_low:
                return b
        return None
