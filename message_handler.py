from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from api_client import HotelAPIClient, HotelAPIError
from config import Config
from database import HotelDatabase
from repair_manager import RepairManager

VALID_TOPICS = (
    "room_problem",
    "noise",
    "late_arrival",
    "early_checkin",
    "refund",
    "lost_property",
    "safety",
    "question",
)

TOPIC_PATTERNS: Dict[str, List[str]] = {
    "safety": [
        r"\bhurt\b",
        r"\binjur(?:ed|y|ies)\b",
        r"\bbleed(?:ing)?\b",
        r"\bblood\b",
        r"\bambulance\b",
        r"\bemergency\b",
        r"\bfire\b",
        r"\bsmoke\b",
        r"\bsmell(?:s|ing)?\s+gas\b",
        r"\bgas\s+leak\b",
        r"\bcarbon monoxide\b",
        r"\bspark(?:s|ing)?\b",
        r"\belectric\s+shock\b",
        r"\belectrocut",
        r"\bslippery\b",
        r"\bslipped\b",
        r"\bfell\b",
        r"\bbroken\s+glass\b",
        r"\bsharp\b",
        r"\bthreat(?:en|ening|s)?\b",
        r"\bintruder\b",
        r"\bstranger\b",
        r"\bbreak[\s-]*in\b",
        r"\bbroke\s+in\b",
        r"\bunsafe\b",
        r"\bscared\b",
        r"\bharass(?:ed|ment|ing)?\b",
        r"\bassault\b",
        r"\bfight(?:ing)?\b",
        r"\bmedical\b",
        r"\ballerg(?:y|ic)\b",
        r"\btrapped\b",
        r"\bstuck\s+in\b",
        r"\bdanger(?:ous)?\b",
        r"\bhazard\b",
        r"\bfaint(?:ed|ing)?\b",
        r"\bchest\s+pain\b",
        r"\bdoor\s+(?:won'?t|cannot|can'?t|does(?:n'?t)?)\s+lock\b",
        r"\block\s+(?:is\s+)?broken\b",
        r"\bbroken\s+lock\b",
        r"\bpanic\b",
        r"\bpolice\b",
        r"\bcut\s+my\s+hand\b",
        r"\bhit\s+my\s+head\b",
        r"\bpassed\s+out\b",
        r"\bfell\s+down\b",
        r"\bwater\s+on\s+the\s+floor\b",
        r"\bhospital\b",
        r"\bdoctor\b",
        r"\b(?:911|999|112)\b",
        r"\btrying\s+to\s+open\s+my\s+door\b",
        r"\bno\s+fire\s+alarm\b",
    ],
    "refund": [
        r"\brefund\b",
        r"\bmoney\s+back\b",
        r"\bwant\s+my\s+money\b",
        r"\breimburs(?:e|ement)\b",
        r"\bcompensat(?:e|ion)\b",
        r"\bcomped\b",
        r"\bdiscount\b",
        r"\bwaive\b",
        r"\bcharge\s*back\b",
        r"\bovercharg(?:ed|e)\b",
        r"\bbilled\s+twice\b",
        r"\bdouble\s+charg(?:ed|e)\b",
        r"\bfree\s+night\b",
        r"\bpartial\s+refund\b",
        r"\bfull\s+refund\b",
        r"\bpay\s+(?:me|us)\s+back\b",
        r"\bcredit\s+(?:back|my|our)\b",
    ],
    "room_problem": [
        r"\bbroken\b",
        r"\bleak(?:s|ing|y)?\b",
        r"\bdrip(?:s|ping)?\b",
        r"\bshower\b",
        r"\btoilet\b",
        r"\bsink\b",
        r"\bflush\b",
        r"\btap\b",
        r"\bfaucet\b",
        r"\bair[\s-]*con(?:ditioning|ditioner)?\b",
        r"\ba/?c\b",
        r"\bheat(?:er|ing)\b",
        r"\bno\s+hot\s+water\b",
        r"\bcold\s+water\b",
        r"\bfridge\b",
        r"\brefrigerator\b",
        r"\btv\b",
        r"\btelevision\b",
        r"\bwi[\s-]*fi\b",
        r"\binternet\b",
        r"\blamp\b",
        r"\blight(?:s|bulb)?\b",
        r"\bbulb\b",
        r"\bpower\b",
        r"\boutlet\b",
        r"\bsocket\b",
        r"\bkey\s*card\b",
        r"\block\b",
        r"\bdoor\b",
        r"\bwindow\b",
        r"\bcurtain\b",
        r"\bblind(?:s)?\b",
        r"\bstain(?:ed|s)?\b",
        r"\bdirty\b",
        r"\bmattress\b",
        r"\bclogged\b",
        r"\bblocked\s+(?:drain|sink|toilet)\b",
        r"\bdrain\b",
        r"\bnot\s+working\b",
        r"\bdoesn'?t\s+work\b",
        r"\bwon'?t\s+work\b",
        r"\bout\s+of\s+order\b",
        r"\brepair\b",
        r"\bfix\b",
        r"\bmaintenance\b",
        r"\bsmell(?:s|y)?\b",
        r"\bodor\b",
        r"\bmou?ld\b",
        r"\bbug(?:s)?\b",
        r"\bcockroach\b",
        r"\bant(?:s)?\b",
    ],
    "noise": [
        r"\bnoise\b",
        r"\bnoisy\b",
        r"\bloud\b",
        r"\bparty\b",
        r"\bmusic\b",
        r"\bbark(?:ing)?\b",
        r"\bshout(?:ing)?\b",
        r"\bscream(?:ing)?\b",
        r"\bconstruction\b",
        r"\bdrill(?:ing)?\b",
        r"\bfootsteps\b",
        r"\bstomp(?:ing)?\b",
        r"\bneighbo(?:u)?r(?:s)?\b",
        r"\bnext\s+door\b",
        r"\bupstairs\b",
        r"\bcan'?t\s+sleep\b",
        r"\bcannot\s+sleep\b",
        r"\bkeep(?:s|ing)?\s+me\s+awake\b",
        r"\btv\s+too\s+loud\b",
    ],
    "late_arrival": [
        r"\blate\s+arrival\b",
        r"\barriv(?:e|ing)\s+late\b",
        r"\bcheck[\s-]*in\s+late\b",
        r"\blate\s+check[\s-]*in\b",
        r"\bdelayed\b",
        r"\bflight\s+delay\b",
        r"\btraffic\b",
        r"\bafter\s+(?:midnight|10\s*pm|22:?00|11\s*pm)\b",
        r"\bhold\s+(?:my|our)\s+room\b",
        r"\brunning\s+late\b",
        r"\bcoming\s+late\b",
    ],
    "early_checkin": [
        r"\bearly\s+check[\s-]*in\b",
        r"\bcheck[\s-]*in\s+early\b",
        r"\barriv(?:e|ing)\s+early\b",
        r"\bbefore\s+check[\s-]*in\b",
        r"\bdrop\s+(?:off\s+)?(?:my|our)\s+(?:bags?|luggage)\b",
        r"\bleave\s+(?:my|our)\s+(?:bags?|luggage)\b",
        r"\broom\s+ready\s+early\b",
        r"\bearlier\s+than\s+(?:expected|check[\s-]*in)\b",
    ],
    "lost_property": [
        r"\blost\b",
        r"\bleft\s+behind\b",
        r"\bforg(?:ot|otten)\b",
        r"\bmissing\b",
        r"\bmisplaced\b",
        r"\bleft\s+(?:my|our)\b",
        r"\bdropped\s+(?:my|our)\b",
        r"\bcharger\b",
        r"\bwallet\b",
        r"\bpassport\b",
        r"\bglasses\b",
        r"\bheadphones\b",
        r"\bearring(?:s)?\b",
        r"\bjacket\b",
        r"\bumbrella\b",
        r"\bwatch\b",
    ],
    "question": [
        r"\?",
        r"\bwhat\s+time\b",
        r"\bwhere\s+(?:is|are|can)\b",
        r"\bhow\s+(?:do|can|to)\b",
        r"\bwhen\s+(?:is|are|does|can)\b",
        r"\bdo\s+you\s+have\b",
        r"\bis\s+there\b",
        r"\bcan\s+(?:i|we)\b",
        r"\bcould\s+(?:i|we)\b",
        r"\bbreakfast\b",
        r"\bparking\b",
        r"\bcheck[\s-]*out\s+time\b",
        r"\bwifi\s+password\b",
        r"\btaxi\b",
        r"\bshuttle\b",
        r"\bdirections\b",
        r"\bpool\b",
        r"\bgym\b",
    ],
}

# Physical/repairable defects that should trigger POST /repair
REPAIR_NEEDED_PATTERNS = [
    r"\bbroken\b",
    r"\bleak(?:s|ing|y)?\b",
    r"\bdrip(?:s|ping)?\b",
    r"\bshower\b",
    r"\btoilet\b",
    r"\bsink\b",
    r"\bflush\b",
    r"\btap\b",
    r"\bfaucet\b",
    r"\bair[\s-]*con(?:ditioning|ditioner)?\b",
    r"\ba/?c\b",
    r"\bheat(?:er|ing)\b",
    r"\bno\s+hot\s+water\b",
    r"\bfridge\b",
    r"\btv\b",
    r"\blamp\b",
    r"\blight\b",
    r"\bbulb\b",
    r"\bpower\b",
    r"\boutlet\b",
    r"\bsocket\b",
    r"\block\b",
    r"\bdoor\b",
    r"\bwindow\b",
    r"\bclogged\b",
    r"\bdrain\b",
    r"\bnot\s+working\b",
    r"\bdoesn'?t\s+work\b",
    r"\bwon'?t\s+work\b",
    r"\bout\s+of\s+order\b",
    r"\brepair\b",
    r"\bfix\b",
    r"\bspark(?:s|ing)?\b",
]


def classify_message(text: str) -> Tuple[List[str], bool]:
    """Classify a guest message into all applicable topics and determine escalation."""
    low = (text or "").strip().lower()
    topics: List[str] = []
    for topic in VALID_TOPICS:
        patterns = TOPIC_PATTERNS[topic]
        if any(re.search(p, low) for p in patterns):
            topics.append(topic)

    # Fallback: if no topic matched, default to 'question'
    if not topics:
        topics.append("question")

    escalate = ("refund" in topics) or ("safety" in topics)
    return topics, escalate


def needs_repair_dispatch(text: str, topics: List[str]) -> bool:
    """Return True if the message indicates a physical room issue requiring a repair job."""
    low = (text or "").strip().lower()
    if "room_problem" in topics or "safety" in topics:
        if any(re.search(p, low) for p in REPAIR_NEEDED_PATTERNS):
            return True
    return False


def build_reply_text(
    text: str,
    topics: List[str],
    escalate: bool,
    *,
    guest_name: Optional[str] = None,
    room: Optional[str] = None,
    repair_queued: bool = False,
) -> str:
    """Generate a concise, empathetic, compliant reply with no unauthorized refund promises."""
    safe_name = re.sub(r"[\r\n\x00-\x1f\x7f]+", " ", str(guest_name)).strip() if guest_name else ""
    safe_name = safe_name[:60]
    safe_room = re.sub(r"[^0-9A-Za-z-]", "", str(room))[:10] if room else ""
    greeting = f"Hello {safe_name}," if safe_name else "Hello,"
    parts: List[str] = [greeting]

    if "safety" in topics:
        parts.append(
            "Thank you for alerting us immediately. Your safety is our top priority. "
            "If you are in immediate danger, please move to a safe area and contact emergency services right away. "
            "We have escalated this issue to management for urgent attention."
        )

    if "room_problem" in topics:
        if repair_queued and safe_room:
            parts.append(
                f"We apologize for the issue in room {safe_room}. We have dispatched our repair person to inspect and fix it as soon as possible."
            )
        elif repair_queued:
            parts.append(
                "We apologize for the inconvenience. Our repair person has been notified and will attend to the issue as soon as possible."
            )
        else:
            parts.append(
                "We apologize for the inconvenience with your room. Our team is reviewing this right away and will follow up promptly."
            )

    if "noise" in topics:
        parts.append(
            "We are sorry for the disturbance caused by the noise. Our team will address this promptly so you can rest comfortably."
        )

    if "late_arrival" in topics:
        parts.append(
            "Thank you for letting us know about your late arrival. We have noted this on your booking so our team is aware."
        )

    if "early_checkin" in topics:
        parts.append(
            "Thank you for letting us know about your early arrival. We will do our best to have a suitable clean room ready as soon as one is available."
        )

    if "lost_property" in topics:
        parts.append(
            "We are sorry to hear you are missing an item. Our team will check the room and lost-and-found area and follow up with you as soon as possible."
        )

    if "refund" in topics:
        # STRICT COMPLIANCE: never promise a refund or claim a manager approved one
        parts.append(
            "We understand your request regarding a refund. Only hotel management can authorize refunds, "
            "so we have escalated your request to management for review."
        )

    if "question" in topics and len(parts) == 1:
        parts.append(
            "Thank you for reaching out. We have received your question and our front desk team will be happy to assist you."
        )
    elif "question" in topics:
        parts.append("Please let us know if you have any further questions.")

    parts.append("Kind regards, Hotel Reception")
    return " ".join(parts)


class MessageHandler:
    """Handles guest messages idempotently, prioritizing safety issues and dispatching repairs."""

    def __init__(
        self,
        api: HotelAPIClient,
        db: HotelDatabase,
        repair_manager: RepairManager,
        config: Config,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.api = api
        self.db = db
        self.repair_manager = repair_manager
        self.config = config
        self.logger = logger or logging.getLogger("hotel_agent.messages")

    def _resolve_room_for_booking(self, booking_id: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
        if not booking_id:
            return None, None
        booking = self.db.get_booking(booking_id)
        guest_name = booking.get("guest") if booking else None
        room = booking.get("room") if booking else None

        if not room:
            # Cross-check live /rooms table
            bid_low = str(booking_id).strip().lower()
            guest_low = str(guest_name or "").strip().lower()
            for r in self.db.get_all_rooms():
                occ = str(r.get("occupied_by") or "").strip().lower()
                if occ and (occ == bid_low or (guest_low and occ == guest_low)):
                    room = r["room"]
                    break
        return room, guest_name

    def process_pending(self, hotel_time: Optional[str]) -> int:
        pending = self.db.get_pending_messages()
        if not pending:
            return 0

        # Prioritize safety messages first (30-min deadline)
        def priority_key(m: Dict[str, Any]) -> Tuple[int, str]:
            topics, _ = classify_message(m["text"])
            return (0 if "safety" in topics else 1, str(m.get("received_at") or ""))

        pending.sort(key=priority_key)

        replied_count = 0
        for msg in pending:
            mid = msg["message_id"]
            existing = self.db.get_message(mid)
            if existing and existing.get("replied"):
                continue

            text = msg["text"]
            booking_id = msg.get("booking_id")
            topics, escalate = classify_message(text)
            room, guest_name = self._resolve_room_for_booking(booking_id)

            repair_queued = False
            if needs_repair_dispatch(text, topics):
                if room:
                    self.repair_manager.queue_repair(
                        room=room,
                        reason=f"guest message {mid}: {text}",
                        hotel_time=hotel_time,
                    )
                    repair_queued = True
                else:
                    # Check if the message itself mentions a room number (e.g. "room 304")
                    m_room = re.search(r"\broom\s+([1-4]0[1-5])\b", text.lower())
                    if m_room:
                        room = m_room.group(1)
                        self.repair_manager.queue_repair(
                            room=room,
                            reason=f"guest message {mid}: {text}",
                            hotel_time=hotel_time,
                        )
                        repair_queued = True
                    else:
                        self.logger.warning(
                            "Message %s reports a room issue but room could not be resolved (booking_id=%s)",
                            mid,
                            booking_id,
                        )

            reply_text = build_reply_text(
                text,
                topics,
                escalate,
                guest_name=guest_name,
                room=room,
                repair_queued=repair_queued,
            )

            try:
                resp = self.api.reply_message(mid, reply_text, topics, escalate)
                self.db.mark_message_replied(mid, topics, escalate, reply_text, hotel_time)
                self.db.log_action(
                    "reply",
                    mid,
                    hotel_time,
                    {"topics": topics, "escalate": escalate, "room": room, "repair_queued": repair_queued, "response": resp},
                    True,
                )
                self.logger.info(
                    "Replied to message %s (booking=%s, topics=%s, escalate=%s, repair_queued=%s)",
                    mid,
                    booking_id or "?",
                    topics,
                    escalate,
                    repair_queued,
                )
                replied_count += 1
            except HotelAPIError as exc:
                # If the API says already replied (409/400 duplicate), mark it replied locally so we stop retrying
                err_low = str(exc).lower()
                if exc.status_code == 409 or "already" in err_low:
                    self.db.mark_message_replied(mid, topics, escalate, reply_text, hotel_time)
                    self.logger.info("Message %s was already replied on server; marked complete", mid)
                else:
                    self.db.log_action("reply", mid, hotel_time, {"topics": topics, "escalate": escalate}, False, error=str(exc))
                    self.logger.error("Failed to reply to message %s: %s", mid, exc)

        return replied_count
