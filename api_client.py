from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional
from urllib.parse import urlparse

import requests

from config import Config


def _is_safe_api_base(url: str) -> bool:
    """Require HTTPS for remote hosts so the Bearer token is never sent in cleartext."""
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if scheme == "https":
        return True
    if scheme == "http" and host in ("localhost", "127.0.0.1", "::1"):
        return True
    return False


class HotelAPIError(RuntimeError):
    """Raised when the hotel API returns an error or invalid response."""

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        response_body: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body


class RateLimiter:
    """Sliding-window rate limiter enforcing at most `max_rps` requests per second."""

    def __init__(self, max_rps: float = 4.5) -> None:
        self.max_rps = max(0.5, min(5.0, float(max_rps)))
        self.max_requests = max(1, int(self.max_rps))
        self.min_interval = 1.0 / self.max_rps
        self._lock = threading.Lock()
        self._timestamps: Deque[float] = deque()

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                while self._timestamps and now - self._timestamps[0] >= 1.0:
                    self._timestamps.popleft()

                wait_for = 0.0
                if len(self._timestamps) >= self.max_requests:
                    wait_for = max(wait_for, 1.0 - (now - self._timestamps[0]) + 0.01)
                if self._timestamps:
                    elapsed = now - self._timestamps[-1]
                    if elapsed < self.min_interval:
                        wait_for = max(wait_for, self.min_interval - elapsed)

                if wait_for <= 0.0:
                    self._timestamps.append(now)
                    return
            time.sleep(min(wait_for, 0.5))


class HotelAPIClient:
    """Robust REST client for the CBIT Hotel Operations API."""

    def __init__(
        self,
        config: Config,
        logger: Optional[logging.Logger] = None,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.config = config
        self.logger = logger or logging.getLogger("hotel_agent.api")
        self.base_url = config.api_base.rstrip("/")
        if not _is_safe_api_base(self.base_url):
            raise ValueError(
                f"Insecure or invalid HOTEL_API_BASE '{self.base_url}'. "
                "Use https:// for remote API endpoints (http:// is allowed only for localhost)."
            )
        self.rate_limiter = RateLimiter(max_rps=config.max_requests_per_second)
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {config.api_key}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
        )
        self.last_hotel_time: Optional[str] = None

    def _redact(self, text: str) -> str:
        """Ensure the Bearer token is never leaked into logs or error strings."""
        if not text:
            return ""
        if self.config.api_key:
            text = text.replace(self.config.api_key, "[REDACTED]")
        return text

    def _update_hotel_time(self, payload: Any) -> None:
        if isinstance(payload, dict) and payload.get("hotel_time"):
            self.last_hotel_time = str(payload["hotel_time"])

    def _url(self, endpoint: str) -> str:
        return f"{self.base_url}/{endpoint.lstrip('/')}"

    def _parse_json(self, response: requests.Response, method: str, endpoint: str) -> Dict[str, Any]:
        if not response.text:
            return {}
        try:
            data = response.json()
        except ValueError as exc:
            raise HotelAPIError(
                f"Invalid JSON from {method} {endpoint}: {exc}",
                status_code=response.status_code,
                response_body=response.text[:500],
            ) from exc
        if not isinstance(data, dict):
            return {"data": data}
        self._update_hotel_time(data)
        return data

    def _get(self, endpoint: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        url = self._url(endpoint)
        last_error: Optional[Exception] = None

        for attempt in range(1, self.config.max_get_retries + 1):
            self.rate_limiter.acquire()
            try:
                resp = self.session.get(
                    url,
                    params=params,
                    timeout=self.config.request_timeout,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                safe_err = self._redact(str(exc))
                last_error = HotelAPIError(f"Network error on GET {endpoint}: {safe_err}")
                self.logger.warning(
                    "GET %s failed (attempt %d/%d): %s",
                    endpoint,
                    attempt,
                    self.config.max_get_retries,
                    safe_err,
                )
                if attempt < self.config.max_get_retries:
                    time.sleep(min(2.0 ** (attempt - 1), 8.0))
                continue

            if 300 <= resp.status_code < 400:
                location = self._redact(resp.headers.get("Location", ""))
                raise HotelAPIError(
                    f"Unexpected redirect ({resp.status_code}) on GET {endpoint} to '{location}'. "
                    "Refusing to follow redirects with Bearer credentials.",
                    status_code=resp.status_code,
                )

            if resp.status_code in (401, 403):
                body = self._redact(resp.text[:300] if resp.text else "")
                raise HotelAPIError(
                    f"Authentication failed ({resp.status_code}) on GET {endpoint}. "
                    f"Check HOTEL_API_KEY in .env. Response: {body}",
                    status_code=resp.status_code,
                    response_body=body,
                )

            if resp.status_code == 429 or resp.status_code >= 500:
                body = self._redact(resp.text[:300] if resp.text else "")
                last_error = HotelAPIError(
                    f"Transient HTTP {resp.status_code} on GET {endpoint}: {body}",
                    status_code=resp.status_code,
                    response_body=body,
                )
                retry_after = resp.headers.get("Retry-After")
                delay = float(retry_after) if retry_after and retry_after.isdigit() else min(2.0 ** (attempt - 1), 8.0)
                self.logger.warning(
                    "GET %s returned %d (attempt %d/%d), retrying in %.1fs",
                    endpoint,
                    resp.status_code,
                    attempt,
                    self.config.max_get_retries,
                    delay,
                )
                if attempt < self.config.max_get_retries:
                    time.sleep(delay)
                continue

            if not (200 <= resp.status_code < 300):
                body = self._redact(resp.text[:400] if resp.text else "")
                raise HotelAPIError(
                    f"HTTP {resp.status_code} on GET {endpoint}: {body}",
                    status_code=resp.status_code,
                    response_body=body,
                )

            return self._parse_json(resp, "GET", endpoint)

        raise last_error or HotelAPIError(f"GET {endpoint} failed after retries")

    def _post(self, endpoint: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Execute a POST request WITHOUT blind retries to avoid duplicate side effects."""
        url = self._url(endpoint)
        self.rate_limiter.acquire()
        try:
            resp = self.session.post(
                url,
                json=payload,
                timeout=self.config.request_timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise HotelAPIError(f"Network error on POST {endpoint}: {self._redact(str(exc))}") from exc

        if 300 <= resp.status_code < 400:
            location = self._redact(resp.headers.get("Location", ""))
            raise HotelAPIError(
                f"Unexpected redirect ({resp.status_code}) on POST {endpoint} to '{location}'. "
                "Refusing to follow redirects with Bearer credentials.",
                status_code=resp.status_code,
            )

        if resp.status_code in (401, 403):
            body = self._redact(resp.text[:300] if resp.text else "")
            raise HotelAPIError(
                f"Authentication failed ({resp.status_code}) on POST {endpoint}: {body}",
                status_code=resp.status_code,
                response_body=body,
            )

        if not (200 <= resp.status_code < 300):
            body = self._redact(resp.text[:400] if resp.text else "")
            raise HotelAPIError(
                f"HTTP {resp.status_code} on POST {endpoint} with {payload}: {body}",
                status_code=resp.status_code,
                response_body=body,
            )

        return self._parse_json(resp, "POST", endpoint)

    # ------------------------------------------------------------------
    # GET endpoints
    # ------------------------------------------------------------------
    def get_status(self) -> Dict[str, Any]:
        return self._get("/status")

    def get_rooms(self) -> Dict[str, Any]:
        return self._get("/rooms")

    def get_bookings(self) -> Dict[str, Any]:
        return self._get("/bookings")

    def get_events(self, after: Any = 0) -> Dict[str, Any]:
        return self._get("/events", params={"after": after})

    def health_check(self) -> Dict[str, Any]:
        """Verify connectivity and authentication before starting the loop."""
        status = self.get_status()
        hotel_time = status.get("hotel_time", "unknown")
        self.logger.info(
            "API connection OK | base=%s | key=%s | hotel_time=%s | finished=%s",
            self.base_url,
            self.config.masked_api_key(),
            hotel_time,
            status.get("finished", status.get("day_finished", False)),
        )
        return status

    # ------------------------------------------------------------------
    # POST endpoints
    # ------------------------------------------------------------------
    def assign_room(self, booking_id: str, room: str) -> Dict[str, Any]:
        payload = {"booking_id": str(booking_id), "room": str(room)}
        self.logger.info("POST /assign -> %s", payload)
        return self._post("/assign", payload)

    def clean_room(self, room: str) -> Dict[str, Any]:
        payload = {"room": str(room)}
        self.logger.info("POST /clean -> %s", payload)
        return self._post("/clean", payload)

    def repair_room(self, room: str) -> Dict[str, Any]:
        payload = {"room": str(room)}
        self.logger.info("POST /repair -> %s", payload)
        return self._post("/repair", payload)

    def reply_message(
        self,
        message_id: str,
        text: str,
        topics: List[str],
        escalate: bool,
    ) -> Dict[str, Any]:
        payload = {
            "message_id": str(message_id),
            "text": text,
            "topics": topics,
            "escalate": bool(escalate),
        }
        self.logger.info(
            "POST /reply -> message_id=%s topics=%s escalate=%s",
            message_id,
            topics,
            bool(escalate),
        )
        return self._post("/reply", payload)
