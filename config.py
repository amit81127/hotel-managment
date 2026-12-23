from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional fallback before pip install
    def load_dotenv(dotenv_path: Optional[Path] = None, override: bool = False) -> bool:
        path = Path(dotenv_path) if dotenv_path else Path(".env")
        if not path.exists():
            return False
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if override or key not in os.environ:
                os.environ[key] = value
        return True


def _parse_float(value: Optional[str], default: float) -> float:
    if value is None or value.strip() == "":
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _parse_int(value: Optional[str], default: int) -> int:
    if value is None or value.strip() == "":
        return default
    try:
        return int(value)
    except ValueError:
        return default


@dataclass(frozen=True)
class Config:
    api_base: str
    api_key: str
    poll_interval: float
    request_timeout: float
    max_requests_per_second: float
    max_get_retries: int
    db_path: str
    log_level: str
    log_file: str
    llm_api_key: Optional[str] = None
    llm_base_url: Optional[str] = None
    llm_model: Optional[str] = None

    # Hotel operational constants (from specification)
    max_cleaners: int = 2
    cleaning_duration_minutes: int = 30
    cleaning_deadline_minutes: int = 240  # 4 hotel hours

    max_repair_workers: int = 1
    repair_duration_minutes: int = 45
    repair_deadline_minutes: int = 120  # 2 hotel hours

    message_deadline_minutes: int = 120  # 2 hotel hours
    safety_deadline_minutes: int = 30  # 30 hotel minutes
    guest_wait_deadline_minutes: int = 30  # 30 hotel minutes

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key and self.api_key != "YOUR_KEY")

    def masked_api_key(self) -> str:
        if not self.api_key:
            return "<missing>"
        if len(self.api_key) <= 6:
            return "***"
        return f"{self.api_key[:3]}...{self.api_key[-3:]}"


def load_config(env_path: Optional[str] = None) -> Config:
    """Load configuration from .env and environment variables."""
    base_dir = Path(__file__).resolve().parent
    dotenv_target = Path(env_path) if env_path else base_dir / ".env"
    load_dotenv(dotenv_target, override=False)

    api_base = os.getenv(
        "HOTEL_API_BASE", "https://ai-interview.azzurrohotels.com/api/hotel/v1"
    ).rstrip("/")
    api_key = os.getenv("HOTEL_API_KEY", "").strip()
    if any(ch in api_key for ch in ("\r", "\n", "\x00")):
        raise ValueError("HOTEL_API_KEY contains invalid control characters.")

    poll_interval = max(0.5, _parse_float(os.getenv("POLL_INTERVAL"), 2.0))
    request_timeout = max(2.0, _parse_float(os.getenv("REQUEST_TIMEOUT"), 15.0))
    max_rps = min(5.0, max(0.5, _parse_float(os.getenv("MAX_RPS"), 4.5)))
    max_get_retries = max(1, _parse_int(os.getenv("MAX_GET_RETRIES"), 3))
    db_path = os.getenv("DB_PATH", str(base_dir / "hotel_agent.db"))
    log_level = os.getenv("LOG_LEVEL", "INFO").upper()
    log_file = os.getenv("LOG_FILE", str(base_dir / "hotel_agent.log"))

    llm_api_key = (
        os.getenv("LLM_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or os.getenv("GEMINI_API_KEY")
        or None
    )
    llm_base_url = os.getenv("LLM_BASE_URL") or None
    llm_model = os.getenv("LLM_MODEL") or None

    return Config(
        api_base=api_base,
        api_key=api_key,
        poll_interval=poll_interval,
        request_timeout=request_timeout,
        max_requests_per_second=max_rps,
        max_get_retries=max_get_retries,
        db_path=db_path,
        log_level=log_level,
        log_file=log_file,
        llm_api_key=llm_api_key.strip() if llm_api_key else None,
        llm_base_url=llm_base_url.strip() if llm_base_url else None,
        llm_model=llm_model.strip() if llm_model else None,
    )


def hotel_time_to_minutes(time_str: Optional[str]) -> Optional[int]:
    """Convert hotel time like '08:43' or '2026-12-23T08:43:00Z' into minutes since 00:00."""
    if not time_str:
        return None
    s = str(time_str).strip()
    if not s:
        return None
    if "T" in s:
        s = s.split("T", 1)[1]
    elif " " in s:
        s = s.split(" ", 1)[1]
    parts = s.split(":")
    if len(parts) >= 2:
        try:
            hour = int(parts[0])
            minute = int(parts[1][:2])
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return hour * 60 + minute
        except ValueError:
            return None
    return None


def minutes_to_hotel_time(total_minutes: int) -> str:
    """Format minutes since midnight as 'HH:MM'."""
    wrapped = total_minutes % (24 * 60)
    return f"{wrapped // 60:02d}:{wrapped % 60:02d}"


def add_hotel_minutes(time_str: Optional[str], delta: int) -> Optional[str]:
    base = hotel_time_to_minutes(time_str)
    if base is None:
        return None
    return minutes_to_hotel_time(base + delta)


def hotel_minutes_between(start_time: Optional[str], end_time: Optional[str]) -> Optional[int]:
    start = hotel_time_to_minutes(start_time)
    end = hotel_time_to_minutes(end_time)
    if start is None or end is None:
        return None
    diff = end - start
    if diff < -720:
        diff += 1440
    return diff

