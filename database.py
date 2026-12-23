from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class HotelDatabase:
    """SQLite persistence layer for idempotent event processing and restart recovery."""

    def __init__(self, db_path: str = "hotel_agent.db") -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS processed_events (
                    event_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT,
                    payload_json TEXT NOT NULL,
                    processed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bookings (
                    booking_id TEXT PRIMARY KEY,
                    guest TEXT,
                    room_type TEXT,
                    children INTEGER DEFAULT 0,
                    step_free INTEGER DEFAULT 0,
                    nights INTEGER,
                    status TEXT,
                    room TEXT,
                    comment TEXT,
                    arrival_time TEXT,
                    checkout_due TEXT,
                    arrived_at TEXT,
                    checked_out_at TEXT,
                    raw_json TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS rooms (
                    room TEXT PRIMARY KEY,
                    floor INTEGER,
                    room_type TEXT,
                    occupied_by TEXT,
                    clean INTEGER DEFAULT 1,
                    cleaner_inside INTEGER DEFAULT 0,
                    dirty_since TEXT,
                    blocked INTEGER DEFAULT 0,
                    blocked_reason TEXT,
                    needs_repair INTEGER DEFAULT 0,
                    repair_reason TEXT,
                    repair_requested_at TEXT,
                    raw_json TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS assignments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    booking_id TEXT NOT NULL,
                    room TEXT NOT NULL,
                    hotel_time TEXT,
                    reason TEXT,
                    verified INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS cleaning_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room TEXT NOT NULL,
                    started_at TEXT,
                    expected_finish_at TEXT,
                    finished_at TEXT,
                    status TEXT NOT NULL,
                    verified INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS repair_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room TEXT NOT NULL,
                    reason TEXT,
                    started_at TEXT,
                    expected_finish_at TEXT,
                    finished_at TEXT,
                    status TEXT NOT NULL,
                    verified INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    message_id TEXT PRIMARY KEY,
                    booking_id TEXT,
                    text TEXT NOT NULL,
                    received_at TEXT,
                    topics_json TEXT,
                    escalate INTEGER DEFAULT 0,
                    replied INTEGER DEFAULT 0,
                    reply_text TEXT,
                    replied_at TEXT,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS notices (
                    event_id TEXT PRIMARY KEY,
                    text TEXT NOT NULL,
                    received_at TEXT,
                    deadline TEXT,
                    parsed_json TEXT,
                    plan_json TEXT,
                    status TEXT NOT NULL,
                    verification_notes TEXT,
                    resolved_at TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS action_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action_type TEXT NOT NULL,
                    target TEXT,
                    hotel_time TEXT,
                    details_json TEXT,
                    success INTEGER NOT NULL,
                    error TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # Meta / Cursor
    # ------------------------------------------------------------------
    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO meta (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, str(value), _utc_now()),
            )

    def get_event_cursor(self) -> str:
        return self.get_meta("event_cursor", "0") or "0"

    def set_event_cursor(self, cursor: Any) -> None:
        self.set_meta("event_cursor", str(cursor))

    def reset_for_new_day(self) -> None:
        """Clear per-day operational state so a fresh hotel day starts from cursor 0."""
        with self._lock, self._conn:
            self._conn.executescript(
                """
                DELETE FROM processed_events;
                DELETE FROM bookings;
                DELETE FROM rooms;
                DELETE FROM assignments;
                DELETE FROM cleaning_jobs;
                DELETE FROM repair_jobs;
                DELETE FROM messages;
                DELETE FROM notices;
                DELETE FROM meta WHERE key IN ('event_cursor', 'hotel_time');
                """
            )

    def get_hotel_time(self) -> Optional[str]:
        return self.get_meta("hotel_time")

    def set_hotel_time(self, hotel_time: str) -> None:
        self.set_meta("hotel_time", hotel_time)

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------
    def is_event_processed(self, event_id: Any) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM processed_events WHERE event_id = ?", (str(event_id),)
            ).fetchone()
            return row is not None

    def mark_event_processed(
        self,
        event_id: Any,
        event_type: str,
        occurred_at: Optional[str],
        payload: Dict[str, Any],
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO processed_events
                    (event_id, event_type, occurred_at, payload_json, processed_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    str(event_id),
                    event_type,
                    occurred_at,
                    json.dumps(payload, ensure_ascii=False),
                    _utc_now(),
                ),
            )

    # ------------------------------------------------------------------
    # Bookings
    # ------------------------------------------------------------------
    def upsert_booking(self, data: Dict[str, Any], preserve_events: bool = True) -> None:
        booking_id = str(data.get("booking_id", "")).strip()
        if not booking_id:
            return
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT * FROM bookings WHERE booking_id = ?", (booking_id,)
            ).fetchone()
            if existing and preserve_events:
                existing_dict = dict(existing)
                existing_status = (existing_dict.get("status") or "").lower()
                incoming_status = (data.get("status") or "").lower()
                # Do not let a stale hourly /bookings report resurrect cancelled/checked_out/arrived states
                terminal_states = {"cancelled", "checked_out", "departed", "no_show", "left"}
                if existing_status in terminal_states and incoming_status not in terminal_states:
                    status = existing_dict["status"]
                elif existing_status in {"arrived", "waiting", "checked_in", "in_house"} and incoming_status in {"confirmed", "booked", "pending", "expected", ""}:
                    status = existing_dict["status"]
                else:
                    status = data.get("status") or existing_dict["status"]

                arrived_at = data.get("arrived_at") or existing_dict.get("arrived_at")
                checked_out_at = data.get("checked_out_at") or existing_dict.get("checked_out_at")
                room = data.get("room") if data.get("room") not in (None, "") else existing_dict.get("room")
                if existing_status == "cancelled":
                    room = None
            else:
                status = data.get("status") or "confirmed"
                arrived_at = data.get("arrived_at")
                checked_out_at = data.get("checked_out_at")
                room = data.get("room")

            step_free_val = data.get("step_free")
            if step_free_val is None and existing:
                step_free = int(existing["step_free"] or 0)
            else:
                step_free = 1 if step_free_val else 0

            children_val = data.get("children")
            if children_val is None and existing:
                children = int(existing["children"] or 0)
            else:
                try:
                    children = int(children_val or 0)
                except (TypeError, ValueError):
                    children = 0

            self._conn.execute(
                """
                INSERT INTO bookings (
                    booking_id, guest, room_type, children, step_free, nights,
                    status, room, comment, arrival_time, checkout_due,
                    arrived_at, checked_out_at, raw_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(booking_id) DO UPDATE SET
                    guest = COALESCE(excluded.guest, bookings.guest),
                    room_type = COALESCE(excluded.room_type, bookings.room_type),
                    children = excluded.children,
                    step_free = excluded.step_free,
                    nights = COALESCE(excluded.nights, bookings.nights),
                    status = excluded.status,
                    room = excluded.room,
                    comment = COALESCE(excluded.comment, bookings.comment),
                    arrival_time = COALESCE(excluded.arrival_time, bookings.arrival_time),
                    checkout_due = COALESCE(excluded.checkout_due, bookings.checkout_due),
                    arrived_at = COALESCE(excluded.arrived_at, bookings.arrived_at),
                    checked_out_at = COALESCE(excluded.checked_out_at, bookings.checked_out_at),
                    raw_json = excluded.raw_json,
                    updated_at = excluded.updated_at
                """,
                (
                    booking_id,
                    data.get("guest") or (existing["guest"] if existing else None),
                    data.get("room_type") or (existing["room_type"] if existing else None),
                    children,
                    step_free,
                    data.get("nights") if data.get("nights") is not None else (existing["nights"] if existing else None),
                    status,
                    str(room) if room not in (None, "") else None,
                    data.get("comment") if data.get("comment") is not None else (existing["comment"] if existing else None),
                    data.get("arrival_time") or (existing["arrival_time"] if existing else None),
                    data.get("checkout_due") or (existing["checkout_due"] if existing else None),
                    arrived_at,
                    checked_out_at,
                    json.dumps(data, ensure_ascii=False),
                    _utc_now(),
                ),
            )

    def update_booking_fields(self, booking_id: str, **fields: Any) -> None:
        if not fields:
            return
        allowed = {
            "guest", "room_type", "children", "step_free", "nights", "status",
            "room", "comment", "arrival_time", "checkout_due", "arrived_at", "checked_out_at"
        }
        filtered = {k: v for k, v in fields.items() if k in allowed}
        if not filtered:
            return
        if "step_free" in filtered:
            filtered["step_free"] = 1 if filtered["step_free"] else 0
        if "room" in filtered and filtered["room"] not in (None, ""):
            filtered["room"] = str(filtered["room"])
        filtered["updated_at"] = _utc_now()
        set_clause = ", ".join(f"{k} = ?" for k in filtered)
        values = list(filtered.values()) + [str(booking_id)]
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT 1 FROM bookings WHERE booking_id = ?", (str(booking_id),)
            ).fetchone()
            if not existing:
                payload = {"booking_id": str(booking_id), **filtered}
                self.upsert_booking(payload, preserve_events=False)
                return
            self._conn.execute(
                f"UPDATE bookings SET {set_clause} WHERE booking_id = ?", values
            )

    def get_booking(self, booking_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM bookings WHERE booking_id = ?", (str(booking_id),)
            ).fetchone()
            return self._row_to_booking(row) if row else None

    def get_all_bookings(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM bookings ORDER BY booking_id").fetchall()
            return [self._row_to_booking(r) for r in rows]

    @staticmethod
    def _row_to_booking(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["step_free"] = bool(d.get("step_free"))
        return d

    # ------------------------------------------------------------------
    # Rooms
    # ------------------------------------------------------------------
    def upsert_room(self, data: Dict[str, Any], hotel_time: Optional[str] = None) -> None:
        room_id = str(data.get("room", "")).strip()
        if not room_id:
            return
        clean = 1 if data.get("clean", True) else 0
        cleaner_inside = 1 if data.get("cleaner_inside", False) else 0
        occupied_by = data.get("occupied_by")
        occupied_by_str = str(occupied_by).strip() if occupied_by not in (None, "", False) else None
        floor = data.get("floor")
        if floor is None and len(room_id) >= 3 and room_id[0].isdigit():
            floor = int(room_id[0])
        room_type = data.get("type") or data.get("room_type")

        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT dirty_since, blocked, blocked_reason, needs_repair, repair_reason, repair_requested_at FROM rooms WHERE room = ?",
                (room_id,),
            ).fetchone()

            if clean == 0:
                dirty_since = (existing["dirty_since"] if existing and existing["dirty_since"] else hotel_time)
            else:
                dirty_since = None

            blocked = int(existing["blocked"]) if existing else 0
            blocked_reason = existing["blocked_reason"] if existing else None
            needs_repair = int(existing["needs_repair"]) if existing else 0
            repair_reason = existing["repair_reason"] if existing else None
            repair_requested_at = existing["repair_requested_at"] if existing else None

            self._conn.execute(
                """
                INSERT INTO rooms (
                    room, floor, room_type, occupied_by, clean, cleaner_inside,
                    dirty_since, blocked, blocked_reason, needs_repair, repair_reason,
                    repair_requested_at, raw_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(room) DO UPDATE SET
                    floor = COALESCE(excluded.floor, rooms.floor),
                    room_type = COALESCE(excluded.room_type, rooms.room_type),
                    occupied_by = excluded.occupied_by,
                    clean = excluded.clean,
                    cleaner_inside = excluded.cleaner_inside,
                    dirty_since = excluded.dirty_since,
                    raw_json = excluded.raw_json,
                    updated_at = excluded.updated_at
                """,
                (
                    room_id,
                    floor,
                    room_type,
                    occupied_by_str,
                    clean,
                    cleaner_inside,
                    dirty_since,
                    blocked,
                    blocked_reason,
                    needs_repair,
                    repair_reason,
                    repair_requested_at,
                    json.dumps(data, ensure_ascii=False),
                    _utc_now(),
                ),
            )

    def set_room_flags(
        self,
        room: str,
        *,
        blocked: Optional[bool] = None,
        blocked_reason: Optional[str] = None,
        needs_repair: Optional[bool] = None,
        repair_reason: Optional[str] = None,
        repair_requested_at: Optional[str] = None,
        dirty_since: Optional[str] = None,
        clear_repair: bool = False,
        clear_block: bool = False,
    ) -> None:
        room_id = str(room)
        updates: Dict[str, Any] = {"updated_at": _utc_now()}
        if blocked is not None:
            updates["blocked"] = 1 if blocked else 0
        if blocked_reason is not None:
            updates["blocked_reason"] = blocked_reason
        if clear_block:
            updates["blocked"] = 0
            updates["blocked_reason"] = None
        if needs_repair is not None:
            updates["needs_repair"] = 1 if needs_repair else 0
        if repair_reason is not None:
            updates["repair_reason"] = repair_reason
        if repair_requested_at is not None:
            updates["repair_requested_at"] = repair_requested_at
        if clear_repair:
            updates["needs_repair"] = 0
            updates["repair_reason"] = None
            updates["repair_requested_at"] = None
        if dirty_since is not None:
            updates["dirty_since"] = dirty_since

        set_clause = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [room_id]
        with self._lock, self._conn:
            self._conn.execute(f"UPDATE rooms SET {set_clause} WHERE room = ?", values)

    def get_room(self, room: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM rooms WHERE room = ?", (str(room),)).fetchone()
            return self._row_to_room(row) if row else None

    def get_all_rooms(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM rooms ORDER BY room").fetchall()
            return [self._row_to_room(r) for r in rows]

    @staticmethod
    def _row_to_room(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["clean"] = bool(d.get("clean"))
        d["cleaner_inside"] = bool(d.get("cleaner_inside"))
        d["blocked"] = bool(d.get("blocked"))
        d["needs_repair"] = bool(d.get("needs_repair"))
        return d

    # ------------------------------------------------------------------
    # Assignments
    # ------------------------------------------------------------------
    def record_assignment(
        self,
        booking_id: str,
        room: str,
        hotel_time: Optional[str],
        reason: str = "",
        verified: bool = False,
    ) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO assignments (booking_id, room, hotel_time, reason, verified, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (str(booking_id), str(room), hotel_time, reason, 1 if verified else 0, _utc_now()),
            )
            return int(cur.lastrowid)

    def mark_assignment_verified(self, assignment_id: int, verified: bool = True) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE assignments SET verified = ? WHERE id = ?",
                (1 if verified else 0, assignment_id),
            )

    # ------------------------------------------------------------------
    # Cleaning Jobs
    # ------------------------------------------------------------------
    def create_cleaning_job(
        self, room: str, started_at: Optional[str], expected_finish_at: Optional[str]
    ) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO cleaning_jobs (room, started_at, expected_finish_at, status, created_at)
                VALUES (?, ?, ?, 'active', ?)
                """,
                (str(room), started_at, expected_finish_at, _utc_now()),
            )
            return int(cur.lastrowid)

    def get_active_cleaning_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM cleaning_jobs WHERE status = 'active' ORDER BY id"
            ).fetchall()
            return [dict(r) for r in rows]

    def has_active_cleaning_job(self, room: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM cleaning_jobs WHERE room = ? AND status = 'active'",
                (str(room),),
            ).fetchone()
            return row is not None

    def finish_cleaning_job(
        self, room: str, finished_at: Optional[str], verified: bool = True
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE cleaning_jobs
                SET status = 'finished', finished_at = ?, verified = ?
                WHERE room = ? AND status = 'active'
                """,
                (finished_at, 1 if verified else 0, str(room)),
            )

    # ------------------------------------------------------------------
    # Repair Jobs
    # ------------------------------------------------------------------
    def create_repair_job(
        self,
        room: str,
        reason: str,
        started_at: Optional[str],
        expected_finish_at: Optional[str],
    ) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO repair_jobs (room, reason, started_at, expected_finish_at, status, created_at)
                VALUES (?, ?, ?, ?, 'active', ?)
                """,
                (str(room), reason, started_at, expected_finish_at, _utc_now()),
            )
            return int(cur.lastrowid)

    def get_active_repair_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM repair_jobs WHERE status = 'active' ORDER BY id"
            ).fetchall()
            return [dict(r) for r in rows]

    def has_active_repair_job(self, room: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM repair_jobs WHERE room = ? AND status = 'active'",
                (str(room),),
            ).fetchone()
            return row is not None

    def finish_repair_job(
        self, room: str, finished_at: Optional[str], verified: bool = True
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE repair_jobs
                SET status = 'finished', finished_at = ?, verified = ?
                WHERE room = ? AND status = 'active'
                """,
                (finished_at, 1 if verified else 0, str(room)),
            )

    # ------------------------------------------------------------------
    # Messages
    # ------------------------------------------------------------------
    def upsert_message(
        self,
        message_id: str,
        booking_id: Optional[str],
        text: str,
        received_at: Optional[str],
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO messages (
                    message_id, booking_id, text, received_at, status, created_at
                ) VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (str(message_id), str(booking_id) if booking_id else None, text, received_at, _utc_now()),
            )

    def get_message(self, message_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM messages WHERE message_id = ?", (str(message_id),)
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["replied"] = bool(d.get("replied"))
            d["escalate"] = bool(d.get("escalate"))
            d["topics"] = json.loads(d["topics_json"]) if d.get("topics_json") else []
            return d

    def get_pending_messages(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE replied = 0 ORDER BY created_at"
            ).fetchall()
            out = []
            for row in rows:
                d = dict(row)
                d["replied"] = False
                d["escalate"] = bool(d.get("escalate"))
                d["topics"] = json.loads(d["topics_json"]) if d.get("topics_json") else []
                out.append(d)
            return out

    def mark_message_replied(
        self,
        message_id: str,
        topics: List[str],
        escalate: bool,
        reply_text: str,
        replied_at: Optional[str],
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE messages
                SET topics_json = ?, escalate = ?, replied = 1, reply_text = ?,
                    replied_at = ?, status = 'replied'
                WHERE message_id = ?
                """,
                (
                    json.dumps(topics, ensure_ascii=False),
                    1 if escalate else 0,
                    reply_text,
                    replied_at,
                    str(message_id),
                ),
            )

    # ------------------------------------------------------------------
    # Notices
    # ------------------------------------------------------------------
    def upsert_notice(
        self,
        event_id: str,
        text: str,
        received_at: Optional[str],
        deadline: Optional[str],
        parsed: Dict[str, Any],
        plan: List[Dict[str, Any]],
        status: str = "pending",
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO notices (
                    event_id, text, received_at, deadline, parsed_json, plan_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    deadline = COALESCE(excluded.deadline, notices.deadline),
                    parsed_json = excluded.parsed_json,
                    plan_json = excluded.plan_json
                """,
                (
                    str(event_id),
                    text,
                    received_at,
                    deadline,
                    json.dumps(parsed, ensure_ascii=False),
                    json.dumps(plan, ensure_ascii=False),
                    status,
                    _utc_now(),
                ),
            )

    def update_notice_status(
        self,
        event_id: str,
        status: str,
        verification_notes: Optional[str] = None,
        resolved_at: Optional[str] = None,
        plan: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        with self._lock, self._conn:
            if plan is not None:
                self._conn.execute(
                    """
                    UPDATE notices
                    SET status = ?, verification_notes = ?, resolved_at = ?, plan_json = ?
                    WHERE event_id = ?
                    """,
                    (
                        status,
                        verification_notes,
                        resolved_at,
                        json.dumps(plan, ensure_ascii=False),
                        str(event_id),
                    ),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE notices
                    SET status = ?, verification_notes = ?, resolved_at = ?
                    WHERE event_id = ?
                    """,
                    (status, verification_notes, resolved_at, str(event_id)),
                )

    def get_open_notices(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM notices WHERE status != 'resolved' ORDER BY created_at"
            ).fetchall()
            out = []
            for row in rows:
                d = dict(row)
                d["parsed"] = json.loads(d["parsed_json"]) if d.get("parsed_json") else {}
                d["plan"] = json.loads(d["plan_json"]) if d.get("plan_json") else []
                out.append(d)
            return out

    # ------------------------------------------------------------------
    # Action audit log
    # ------------------------------------------------------------------
    def log_action(
        self,
        action_type: str,
        target: str,
        hotel_time: Optional[str],
        details: Dict[str, Any],
        success: bool,
        error: Optional[str] = None,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO action_log (action_type, target, hotel_time, details_json, success, error, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    action_type,
                    target,
                    hotel_time,
                    json.dumps(details, ensure_ascii=False),
                    1 if success else 0,
                    error,
                    _utc_now(),
                ),
            )
