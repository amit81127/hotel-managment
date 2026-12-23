from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

from api_client import HotelAPIClient, HotelAPIError
from cleaning_manager import CleaningManager
from config import Config, hotel_time_to_minutes
from database import HotelDatabase
from event_processor import EventProcessor
from message_handler import MessageHandler
from notice_handler import NoticeHandler
from repair_manager import RepairManager
from room_allocator import WAITING_STATUSES, RoomAllocator


def _extract_list(payload: Dict[str, Any], primary_key: str) -> List[Dict[str, Any]]:
    val = payload.get(primary_key)
    if isinstance(val, list):
        return val
    data = payload.get("data")
    if isinstance(data, list):
        return data
    return []


class HotelScheduler:
    """Orchestrates the full autonomous hotel operations loop."""

    def __init__(
        self,
        config: Config,
        api: HotelAPIClient,
        db: HotelDatabase,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.config = config
        self.api = api
        self.db = db
        self.logger = logger or logging.getLogger("hotel_agent.scheduler")

        self.allocator = RoomAllocator(api=api, db=db, logger=self.logger)
        self.cleaning = CleaningManager(api=api, db=db, config=config, logger=self.logger)
        self.repair = RepairManager(api=api, db=db, config=config, logger=self.logger)
        self.messages = MessageHandler(
            api=api, db=db, repair_manager=self.repair, config=config, logger=self.logger
        )
        self.notices = NoticeHandler(
            db=db, allocator=self.allocator, repair_manager=self.repair, logger=self.logger
        )
        self.events = EventProcessor(
            api=api, db=db, notice_handler=self.notices, logger=self.logger
        )

        self._last_bookings_sync_hour: Optional[str] = None
        self._cycle_count = 0

    def sync_rooms(self) -> Optional[str]:
        resp = self.api.get_rooms()
        hotel_time = resp.get("hotel_time") or self.api.last_hotel_time
        if hotel_time:
            self.db.set_hotel_time(str(hotel_time))
        rooms = _extract_list(resp, "rooms")
        for r in rooms:
            self.db.upsert_room(r, hotel_time=hotel_time)
        return str(hotel_time) if hotel_time else None

    def sync_bookings(self, force: bool = False) -> Optional[str]:
        current_time = self.db.get_hotel_time() or self.api.last_hotel_time
        current_hour = current_time[:2] if current_time and ":" in current_time else None
        if not force and self._last_bookings_sync_hour is not None and current_hour == self._last_bookings_sync_hour:
            return current_time

        resp = self.api.get_bookings()
        hotel_time = resp.get("hotel_time") or current_time
        if hotel_time:
            self.db.set_hotel_time(str(hotel_time))
            if ":" in str(hotel_time):
                self._last_bookings_sync_hour = str(hotel_time).split("T")[-1][:2]
        bookings = _extract_list(resp, "bookings")
        for b in bookings:
            self.db.upsert_booking(b, preserve_events=True)
        return str(hotel_time) if hotel_time else None

    def _verify_assignments(self, recent_assignments: List[Dict[str, Any]]) -> None:
        if not recent_assignments:
            return
        self.sync_rooms()
        rooms_by_id = {r["room"]: r for r in self.db.get_all_rooms()}
        for item in recent_assignments:
            room_id = item["room"]
            bid = item["booking_id"]
            booking = self.db.get_booking(bid)
            guest_name = str((booking or {}).get("guest") or "").strip().lower()
            room = rooms_by_id.get(room_id)
            occ = str((room or {}).get("occupied_by") or "").strip().lower()
            if occ and (occ == bid.lower() or (guest_name and occ == guest_name)):
                self.db.mark_assignment_verified(item["assignment_id"], True)
                self.logger.info("VERIFIED assignment: %s in room %s", bid, room_id)
            else:
                # Revert local booking status so the next cycle retries instead of assuming check-in succeeded
                self.db.update_booking_fields(bid, status="arrived", room=None)
                self.logger.warning(
                    "UNVERIFIED assignment: expected %s in room %s, live occupied_by=%s (reverted to arrived for retry)",
                    bid,
                    room_id,
                    (room or {}).get("occupied_by"),
                )

    def run_once(self) -> Dict[str, Any]:
        """Execute a single end-to-end operational polling cycle."""
        self._cycle_count += 1

        # 1. Check status / day completion
        status = self.api.get_status()
        hotel_time = str(status.get("hotel_time") or self.api.last_hotel_time or "")

        # Detect a brand-new hotel day (clock jumped backwards significantly) and reset stale DB state
        prev_time = self.db.get_hotel_time()
        if prev_time and hotel_time:
            prev_m = hotel_time_to_minutes(prev_time)
            curr_m = hotel_time_to_minutes(hotel_time)
            if prev_m is not None and curr_m is not None and (prev_m - curr_m) >= 30:
                self.logger.warning(
                    "Detected new hotel day (clock jumped from %s -> %s). Resetting local day state & event cursor.",
                    prev_time,
                    hotel_time,
                )
                self.db.reset_for_new_day()
                self._last_bookings_sync_hour = None
                self._cycle_count = 1

        if hotel_time:
            self.db.set_hotel_time(hotel_time)
        finished = bool(status.get("finished") or status.get("day_finished"))
        if finished:
            self.logger.info("Hotel day is over at %s (finished=True).", hotel_time or "?")
            return {
                "hotel_time": hotel_time,
                "finished": True,
                "events": 0,
                "assigned": 0,
                "replied": 0,
                "cleaned": 0,
                "repaired": 0,
            }

        # 2. Fetch and process ALL new events
        new_events = self.events.poll_all_events()

        # 3. Sync live room state (and bookings hourly or on first cycle)
        self.sync_rooms()
        self.sync_bookings(force=(self._cycle_count == 1))

        # 4. Handle operational notices first (highest scoring priority)
        self.notices.execute_and_verify_open_notices(hotel_time)

        # 5. Reply to pending guest messages (safety first!) & queue repairs
        replied = self.messages.process_pending(hotel_time)

        # 6. Assign arriving/waiting guests IMMEDIATELY (30-min timeout!)
        assigned = self.allocator.assign_waiting_guests(hotel_time)

        # 7. Dispatch repair person for queued issues (2h deadline, 1 worker)
        repaired = self.repair.schedule(hotel_time)

        # 8. Dispatch cleaners for dirty rooms (4h deadline, 2 cleaners)
        cleaned = self.cleaning.schedule(hotel_time)

        # 9. Verify new assignments against live /rooms
        self._verify_assignments(assigned)

        # 10. Periodic status summary
        if self._cycle_count == 1 or self._cycle_count % 10 == 0 or new_events or assigned or replied or cleaned or repaired:
            self.log_summary(hotel_time)

        return {
            "hotel_time": hotel_time,
            "finished": finished,
            "events": len(new_events),
            "assigned": len(assigned),
            "replied": replied,
            "cleaned": len(cleaned),
            "repaired": len(repaired),
        }

    def log_summary(self, hotel_time: str) -> None:
        rooms = self.db.get_all_rooms()
        free = sum(1 for r in rooms if not r.get("occupied_by") and r.get("clean") and not r.get("blocked"))
        occ = sum(1 for r in rooms if r.get("occupied_by"))
        dirty = sum(1 for r in rooms if not r.get("clean") and not r.get("occupied_by"))
        cleaning_now = len(self.db.get_active_cleaning_jobs())
        repair_now = len(self.db.get_active_repair_jobs())
        waiting = sum(1 for b in self.db.get_all_bookings() if (b.get("status") or "").lower() in WAITING_STATUSES)
        open_msgs = len(self.db.get_pending_messages())
        open_notices = len(self.db.get_open_notices())

        self.logger.info(
            "STATUS [%s] rooms(free=%d occ=%d dirty=%d) | waiting=%d | cleaners=%d/%d | repair=%d/%d | msgs=%d | notices=%d",
            hotel_time or "?",
            free,
            occ,
            dirty,
            waiting,
            cleaning_now,
            self.config.max_cleaners,
            repair_now,
            self.config.max_repair_workers,
            open_msgs,
            open_notices,
        )

    def run_forever(self) -> None:
        """Continuously operate the hotel until the day finishes or interrupted."""
        self.api.health_check()
        self.logger.info("Starting autonomous hotel operations loop (poll_interval=%.1fs)...", self.config.poll_interval)

        while True:
            try:
                result = self.run_once()
                if result.get("finished"):
                    self.logger.info(
                        "Hotel day finished at %s. Exiting cleanly.",
                        result.get("hotel_time") or "?",
                    )
                    break
            except HotelAPIError as exc:
                if exc.status_code in (401, 403):
                    self.logger.error("Stopping safely due to auth error: %s", exc)
                    raise
                if exc.status_code == 410:
                    self.logger.info("Hotel day ended (HTTP 410). Exiting cleanly.")
                    break
                self.logger.warning("API error during cycle (will retry next poll): %s", exc)
            except KeyboardInterrupt:
                self.logger.info("Interrupted by user. State persisted safely in SQLite.")
                break
            except Exception as exc:
                self.logger.exception("Unexpected error during cycle: %s", exc)

            time.sleep(self.config.poll_interval)
