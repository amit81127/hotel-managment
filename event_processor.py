from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from api_client import HotelAPIClient
from database import HotelDatabase
from logger import sanitize_log_text
from notice_handler import NoticeHandler
from room_allocator import infer_room_type


class EventProcessor:
    """Fetches paginated events from /events, deduplicates via SQLite, and updates hotel state."""

    def __init__(
        self,
        api: HotelAPIClient,
        db: HotelDatabase,
        notice_handler: NoticeHandler,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.api = api
        self.db = db
        self.notice_handler = notice_handler
        self.logger = logger or logging.getLogger("hotel_agent.events")

    def poll_all_events(self, max_pages: int = 20) -> List[Dict[str, Any]]:
        """Drain all available events in batches of 50 without skipping any."""
        processed: List[Dict[str, Any]] = []
        cursor = self.db.get_event_cursor()

        for _ in range(max_pages):
            resp = self.api.get_events(after=cursor)
            events = resp.get("events", [])
            next_cursor = resp.get("next")
            hotel_time = resp.get("hotel_time") or self.api.last_hotel_time
            if hotel_time:
                self.db.set_hotel_time(str(hotel_time))

            if not events:
                if next_cursor is not None and str(next_cursor) != str(cursor):
                    self.db.set_event_cursor(next_cursor)
                break

            for ev in events:
                event_id = ev.get("event_id")
                if event_id is None:
                    self.logger.warning("Skipping malformed event without event_id: %s", ev)
                    continue
                if self.db.is_event_processed(event_id):
                    continue
                self._handle_event(ev, fallback_time=hotel_time)
                self.db.mark_event_processed(
                    event_id=event_id,
                    event_type=str(ev.get("type", "unknown")),
                    occurred_at=ev.get("occurred_at"),
                    payload=ev,
                )
                processed.append(ev)

            if next_cursor is not None and str(next_cursor) != str(cursor):
                cursor = str(next_cursor)
                self.db.set_event_cursor(cursor)
            else:
                # If API doesn't advance cursor, advance using max numeric event_id when safe
                last_id = events[-1].get("event_id")
                if last_id is not None and str(last_id) != str(cursor):
                    cursor = str(last_id)
                    self.db.set_event_cursor(cursor)
                else:
                    break

            if len(events) < 50:
                break

        return processed

    def _handle_event(self, ev: Dict[str, Any], fallback_time: Optional[str]) -> None:
        etype = str(ev.get("type", "")).strip()
        occurred_at = str(ev.get("occurred_at") or fallback_time or "") or None
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}

        self.logger.info(
            "EVENT [%s] id=%s at=%s data=%s",
            sanitize_log_text(etype, 64),
            sanitize_log_text(ev.get("event_id"), 64),
            sanitize_log_text(occurred_at or "?", 32),
            sanitize_log_text(data, 400),
        )

        if etype == "booking.created":
            booking_data = dict(data)
            booking_data.setdefault("status", "confirmed")
            if booking_data.get("room_type"):
                booking_data["room_type"] = infer_room_type("", booking_data["room_type"])
            self.db.upsert_booking(booking_data, preserve_events=False)

        elif etype == "booking.changed":
            bid = data.get("booking_id")
            if not bid:
                self.logger.warning("booking.changed without booking_id: %s", data)
                return
            changes = data.get("changes") if isinstance(data.get("changes"), dict) else {}
            merged = {k: v for k, v in data.items() if k != "changes"}
            merged.update(changes)
            if merged.get("room_type"):
                merged["room_type"] = infer_room_type("", merged["room_type"])
            self.db.update_booking_fields(str(bid), **merged)

        elif etype == "booking.cancelled":
            bid = data.get("booking_id")
            if bid:
                self.db.update_booking_fields(str(bid), status="cancelled", room=None)

        elif etype == "guest.arrived":
            bid = data.get("booking_id")
            if bid:
                existing = self.db.get_booking(str(bid))
                if not existing:
                    self.db.upsert_booking(
                        {"booking_id": str(bid), "status": "arrived", "arrived_at": occurred_at, **data},
                        preserve_events=False,
                    )
                else:
                    self.db.update_booking_fields(
                        str(bid),
                        status="arrived",
                        arrived_at=existing.get("arrived_at") or occurred_at,
                    )

        elif etype == "guest.checked_out":
            bid = data.get("booking_id")
            room = data.get("room")
            if bid:
                self.db.update_booking_fields(
                    str(bid),
                    status="checked_out",
                    checked_out_at=occurred_at,
                )
            if room:
                self.db.set_room_flags(str(room), dirty_since=occurred_at)
                # Update cached room row so we know it became dirty even before next /rooms refresh
                r = self.db.get_room(str(room))
                if r:
                    self.db.upsert_room(
                        {**r, "room": str(room), "occupied_by": None, "clean": False, "cleaner_inside": False},
                        hotel_time=occurred_at,
                    )

        elif etype == "message.received":
            mid = data.get("message_id") or f"msg_{ev.get('event_id')}"
            bid = data.get("booking_id")
            text = str(data.get("text") or "").strip()
            self.db.upsert_message(str(mid), str(bid) if bid else None, text, occurred_at)

        elif etype == "cleaning.finished":
            room = data.get("room")
            if room:
                self.db.finish_cleaning_job(str(room), occurred_at, verified=True)
                r = self.db.get_room(str(room))
                if r:
                    self.db.upsert_room(
                        {**r, "room": str(room), "clean": True, "cleaner_inside": False},
                        hotel_time=occurred_at,
                    )

        elif etype == "repair.finished":
            room = data.get("room")
            if room:
                self.db.finish_repair_job(str(room), occurred_at, verified=True)
                self.db.set_room_flags(str(room), clear_repair=True)
                self.logger.info("Repair finished and verified cleared for room %s", room)

        elif etype == "notice":
            text = str(data.get("text") or ev.get("text") or "").strip()
            if text:
                self.notice_handler.register_notice(
                    event_id=str(ev.get("event_id")),
                    text=text,
                    hotel_time=occurred_at,
                )
        else:
            self.logger.info("Unhandled event type '%s' recorded for visibility", etype)
