from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Set, Tuple

from api_client import HotelAPIClient, HotelAPIError
from config import Config, add_hotel_minutes, hotel_minutes_between, hotel_time_to_minutes
from database import HotelDatabase
from room_allocator import WAITING_STATUSES, infer_floor, infer_room_type, parse_guest_comment


class CleaningManager:
    """Schedules up to 2 cleaners across dirty, unoccupied rooms within 4 hotel hours."""

    def __init__(
        self,
        api: HotelAPIClient,
        db: HotelDatabase,
        config: Config,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.api = api
        self.db = db
        self.config = config
        self.logger = logger or logging.getLogger("hotel_agent.cleaning")

    def reconcile_active_jobs(self, hotel_time: Optional[str]) -> None:
        """Close active cleaning jobs that the live room state shows are finished."""
        rooms_by_id = {r["room"]: r for r in self.db.get_all_rooms()}
        for job in self.db.get_active_cleaning_jobs():
            room_id = job["room"]
            room = rooms_by_id.get(room_id)
            if not room:
                continue
            # If live API says room is clean and cleaner is not inside, mark verified & finished
            if room.get("clean") and not room.get("cleaner_inside"):
                self.db.finish_cleaning_job(room_id, hotel_time, verified=True)
                self.logger.info("Verified cleaning finished for room %s", room_id)
                continue
            # Safety release: if way past expected finish (duration + 20m grace) and cleaner not inside
            if not room.get("cleaner_inside") and hotel_time and job.get("started_at"):
                elapsed = hotel_minutes_between(job["started_at"], hotel_time)
                if elapsed is not None and elapsed >= self.config.cleaning_duration_minutes + 20:
                    self.db.finish_cleaning_job(room_id, hotel_time, verified=bool(room.get("clean")))
                    self.logger.warning(
                        "Released stale cleaning job for room %s after %dm (clean=%s)",
                        room_id,
                        elapsed,
                        room.get("clean"),
                    )

    def _needed_room_attributes(self) -> Tuple[bool, Set[str]]:
        """Check whether waiting guests urgently need floor-1 or specific room types."""
        need_floor_1 = False
        needed_types: Set[str] = set()
        for b in self.db.get_all_bookings():
            status = (b.get("status") or "").lower()
            if status not in WAITING_STATUSES:
                continue
            req = parse_guest_comment(
                b.get("comment"),
                base_room_type=b.get("room_type") or "single",
                base_step_free=bool(b.get("step_free")),
                children=int(b.get("children") or 0),
            )
            if req.step_free:
                need_floor_1 = True
            needed_types.add(req.min_room_type)
        return need_floor_1, needed_types

    def schedule(self, hotel_time: Optional[str]) -> List[str]:
        """Dispatch cleaners to eligible dirty rooms if capacity is available."""
        self.reconcile_active_jobs(hotel_time)

        rooms = self.db.get_all_rooms()
        active_jobs = self.db.get_active_cleaning_jobs()
        active_rooms = {j["room"] for j in active_jobs}
        cleaner_inside_rooms = {r["room"] for r in rooms if r.get("cleaner_inside")}
        busy_cleaners = len(active_rooms | cleaner_inside_rooms)
        free_cleaners = max(0, self.config.max_cleaners - busy_cleaners)

        if free_cleaners <= 0:
            return []

        candidates: List[Dict[str, Any]] = []
        for room in rooms:
            room_id = room["room"]
            if room.get("clean"):
                continue
            if room.get("occupied_by"):
                continue
            if room.get("cleaner_inside"):
                continue
            if room_id in active_rooms:
                continue
            if room.get("blocked") and room.get("needs_repair"):
                # Don't waste a cleaner before repair finishes on a blocked/broken room
                continue
            candidates.append(room)

        if not candidates:
            return []

        need_floor_1, needed_types = self._needed_room_attributes()

        def sort_key(r: Dict[str, Any]) -> Tuple[int, int, int, str]:
            room_id = r["room"]
            floor = infer_floor(room_id, r.get("floor"))
            rtype = infer_room_type(room_id, r.get("room_type"))
            dirty_mins = hotel_minutes_between(r.get("dirty_since"), hotel_time)
            dirty_mins_val = dirty_mins if dirty_mins is not None else 0
            # Urgency tier:
            # 0 = nearing 4h deadline (>= 180 min dirty)
            # 1 = urgently needed by waiting step-free guest
            # 2 = urgently needed by waiting guest room type
            # 3 = normal FIFO
            if dirty_mins_val >= self.config.cleaning_deadline_minutes - 60:
                tier = 0
            elif need_floor_1 and floor == 1:
                tier = 1
            elif rtype in needed_types:
                tier = 2
            else:
                tier = 3

            # Earliest dirty_since first (larger elapsed = higher priority)
            dirty_since_num = hotel_time_to_minutes(r.get("dirty_since"))
            return (
                tier,
                -dirty_mins_val,
                dirty_since_num if dirty_since_num is not None else 9999,
                room_id,
            )

        candidates.sort(key=sort_key)

        dispatched: List[str] = []
        for room in candidates:
            if len(dispatched) >= free_cleaners:
                break
            room_id = room["room"]

            # Recheck live room state immediately before POST /clean (never enter occupied room)
            try:
                live_rooms_resp = self.api.get_rooms()
                live_list = live_rooms_resp.get("rooms", live_rooms_resp.get("data", []))
                live_time = live_rooms_resp.get("hotel_time") or hotel_time
                live_room = next((x for x in live_list if str(x.get("room")) == room_id), None)
                if live_room:
                    self.db.upsert_room(live_room, hotel_time=live_time)
                    if live_room.get("occupied_by"):
                        self.logger.warning(
                            "ABORT cleaning room %s: became occupied by %s",
                            room_id,
                            live_room.get("occupied_by"),
                        )
                        continue
                    if live_room.get("clean"):
                        self.logger.info("SKIP cleaning room %s: already clean", room_id)
                        continue
                    if live_room.get("cleaner_inside"):
                        self.logger.info("SKIP cleaning room %s: cleaner already inside", room_id)
                        continue
                    hotel_time = live_time
            except HotelAPIError as exc:
                self.logger.warning("Could not refresh /rooms before cleaning %s: %s", room_id, exc)
                continue

            if self.db.has_active_cleaning_job(room_id):
                continue

            try:
                resp = self.api.clean_room(room_id)
                expected_finish = add_hotel_minutes(hotel_time, self.config.cleaning_duration_minutes)
                self.db.create_cleaning_job(room_id, hotel_time, expected_finish)
                self.db.log_action(
                    "clean",
                    room_id,
                    hotel_time,
                    {"expected_finish": expected_finish, "response": resp},
                    True,
                )
                self.logger.info(
                    "Started cleaning room %s at %s (est. finish %s)",
                    room_id,
                    hotel_time or "?",
                    expected_finish or "?",
                )
                dispatched.append(room_id)
            except HotelAPIError as exc:
                self.db.log_action("clean", room_id, hotel_time, {}, False, error=str(exc))
                self.logger.error("Failed to start cleaning room %s: %s", room_id, exc)

        return dispatched
