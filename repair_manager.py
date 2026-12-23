from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from api_client import HotelAPIClient, HotelAPIError
from config import Config, add_hotel_minutes, hotel_minutes_between, hotel_time_to_minutes
from database import HotelDatabase


class RepairManager:
    """Schedules the single repair person for broken room issues within 2 hotel hours."""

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
        self.logger = logger or logging.getLogger("hotel_agent.repair")

    def queue_repair(
        self,
        room: str,
        reason: str,
        hotel_time: Optional[str],
    ) -> None:
        """Record that a room needs repair (idempotent: won't duplicate active/pending issue)."""
        room_id = str(room).strip()
        if not room_id:
            return
        if self.db.has_active_repair_job(room_id):
            self.logger.info("Repair already active for room %s; not duplicating", room_id)
            return
        existing = self.db.get_room(room_id)
        if existing and existing.get("needs_repair"):
            # Preserve earliest request timestamp for deadline tracking
            self.logger.info("Repair already queued for room %s (%s)", room_id, existing.get("repair_reason"))
            return
        self.db.set_room_flags(
            room_id,
            needs_repair=True,
            repair_reason=reason[:300],
            repair_requested_at=hotel_time,
        )
        self.logger.info("Queued repair for room %s: %s (requested at %s)", room_id, reason[:120], hotel_time or "?")

    def reconcile_active_jobs(self, hotel_time: Optional[str]) -> None:
        """Release stale active repair jobs if past expected completion + grace."""
        for job in self.db.get_active_repair_jobs():
            if not hotel_time or not job.get("started_at"):
                continue
            elapsed = hotel_minutes_between(job["started_at"], hotel_time)
            if elapsed is not None and elapsed >= self.config.repair_duration_minutes + 30:
                room_id = job["room"]
                self.logger.warning(
                    "Repair job for room %s still marked active after %dm (no repair.finished event yet)",
                    room_id,
                    elapsed,
                )

    def schedule(self, hotel_time: Optional[str]) -> List[str]:
        """Dispatch the single repair person to the most urgent room needing repair."""
        self.reconcile_active_jobs(hotel_time)

        active_jobs = self.db.get_active_repair_jobs()
        if len(active_jobs) >= self.config.max_repair_workers:
            return []

        candidates: List[Dict[str, Any]] = []
        for room in self.db.get_all_rooms():
            if not room.get("needs_repair"):
                continue
            if self.db.has_active_repair_job(room["room"]):
                continue
            candidates.append(room)

        if not candidates:
            return []

        # Prioritize:
        # 1. Blocked/notice rooms or occupied rooms
        # 2. Earliest repair_requested_at (FIFO / closest to 2h deadline)
        def sort_key(r: Dict[str, Any]) -> Tuple[int, int, str]:
            tier = 0 if (r.get("blocked") or r.get("occupied_by")) else 1
            req_mins = hotel_time_to_minutes(r.get("repair_requested_at"))
            return (tier, req_mins if req_mins is not None else 9999, r["room"])

        candidates.sort(key=sort_key)

        target = candidates[0]
        room_id = target["room"]
        reason = target.get("repair_reason") or "reported room issue"

        try:
            resp = self.api.repair_room(room_id)
            expected_finish = add_hotel_minutes(hotel_time, self.config.repair_duration_minutes)
            self.db.create_repair_job(room_id, reason, hotel_time, expected_finish)
            self.db.log_action(
                "repair",
                room_id,
                hotel_time,
                {"reason": reason, "expected_finish": expected_finish, "response": resp},
                True,
            )
            self.logger.info(
                "Dispatched repair person to room %s at %s (est. finish %s, reason=%s)",
                room_id,
                hotel_time or "?",
                expected_finish or "?",
                reason[:120],
            )
            return [room_id]
        except HotelAPIError as exc:
            self.db.log_action("repair", room_id, hotel_time, {"reason": reason}, False, error=str(exc))
            self.logger.error("Failed to dispatch repair to room %s: %s", room_id, exc)
            return []
