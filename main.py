from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Dict, List

from api_client import HotelAPIClient, HotelAPIError
from config import load_config
from database import HotelDatabase
from logger import setup_logger
from scheduler import HotelScheduler


def _extract_list(payload: Dict[str, Any], primary_key: str) -> List[Dict[str, Any]]:
    val = payload.get(primary_key)
    if isinstance(val, list):
        return val
    data = payload.get("data")
    if isinstance(data, list):
        return data
    return []


def run_check() -> int:
    config = load_config()
    logger = setup_logger(level=config.log_level, log_file=config.log_file)

    if not config.is_configured:
        logger.error(
            "HOTEL_API_KEY is not configured. Copy .env.example to .env and set your real API key."
        )
        return 1

    api = HotelAPIClient(config, logger=logger)
    try:
        status = api.health_check()
        finished = bool(status.get("finished") or status.get("day_finished"))
        if finished:
            print("\n=== Hotel API Check Summary ===")
            print(f"Base URL     : {config.api_base}")
            print(f"API Key      : {config.masked_api_key()}")
            print(f"Hotel Time   : {status.get('hotel_time', 'unknown')}")
            print("Day Finished : True")
            print("Status       : Connection and authentication OK, but the current hotel day is over.")
            print("Next Step    : Start a new practice day (or final run) on the assessment page,")
            print("               delete hotel_agent.db, then run: python main.py\n")
            return 0
        rooms_resp = api.get_rooms()
        bookings_resp = api.get_bookings()
        events_resp = api.get_events(after=0)
    except HotelAPIError as exc:
        if exc.status_code == 410:
            logger.info("API connection OK, but the hotel day is over (HTTP 410). Start a new day on the assessment page.")
            return 0
        logger.error("API health check failed: %s", exc)
        return 1

    rooms = _extract_list(rooms_resp, "rooms")
    bookings = _extract_list(bookings_resp, "bookings")
    events = _extract_list(events_resp, "events")

    free = sum(1 for r in rooms if not r.get("occupied_by") and r.get("clean"))
    occupied = sum(1 for r in rooms if r.get("occupied_by"))
    dirty = sum(1 for r in rooms if not r.get("clean") and not r.get("occupied_by"))
    cleaning = sum(1 for r in rooms if r.get("cleaner_inside"))

    print("\n=== Hotel API Check Summary ===")
    print(f"Base URL     : {config.api_base}")
    print(f"API Key      : {config.masked_api_key()}")
    print(f"Hotel Time   : {status.get('hotel_time', 'unknown')}")
    print(f"Day Finished : {status.get('finished', status.get('day_finished', False))}")
    print(f"Rooms        : {len(rooms)} total (free={free}, occupied={occupied}, dirty={dirty}, cleaning={cleaning})")
    print(f"Bookings     : {len(bookings)} in hourly report")
    print(f"Events       : {len(events)} returned from after=0 (next={events_resp.get('next')})")
    print("\nRoom Board:")
    for floor in (4, 3, 2, 1):
        row_items = []
        for num in range(1, 6):
            rid = f"{floor}0{num}"
            r = next((x for x in rooms if str(x.get("room")) == rid), None)
            if not r:
                row_items.append(f"{rid}:?")
            elif r.get("occupied_by"):
                row_items.append(f"{rid}:OCC")
            elif r.get("cleaner_inside"):
                row_items.append(f"{rid}:CLN")
            elif not r.get("clean"):
                row_items.append(f"{rid}:DIRTY")
            else:
                row_items.append(f"{rid}:FREE")
        print(f"  Floor {floor}: " + "  ".join(row_items))
    print()
    return 0


def run_once() -> int:
    config = load_config()
    logger = setup_logger(level=config.log_level, log_file=config.log_file)

    if not config.is_configured:
        logger.error(
            "HOTEL_API_KEY is not configured. Copy .env.example to .env and set your real API key."
        )
        return 1

    db = HotelDatabase(config.db_path)
    api = HotelAPIClient(config, logger=logger)
    try:
        api.health_check()
        scheduler = HotelScheduler(config=config, api=api, db=db, logger=logger)
        result = scheduler.run_once()
        logger.info("Single cycle completed: %s", result)
        return 0
    except HotelAPIError as exc:
        logger.error("API error: %s", exc)
        return 1
    finally:
        db.close()


def run_tests() -> int:
    import unittest

    tests_dir = Path(__file__).resolve().parent / "tests"
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir=str(tests_dir), pattern="test_*.py")
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


def run_continuous() -> int:
    config = load_config()
    logger = setup_logger(level=config.log_level, log_file=config.log_file)

    if not config.is_configured:
        logger.error(
            "HOTEL_API_KEY is not configured. Copy .env.example to .env and set your real API key."
        )
        return 1

    db = HotelDatabase(config.db_path)
    api = HotelAPIClient(config, logger=logger)
    try:
        scheduler = HotelScheduler(config=config, api=api, db=db, logger=logger)
        scheduler.run_forever()
        return 0
    except HotelAPIError as exc:
        logger.error("Stopped safely due to API error: %s", exc)
        return 1
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Autonomous Hotel Operations AI Agent (CBIT Assessment)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--check",
        action="store_true",
        help="Test API connectivity and display room/booking status without making changes.",
    )
    group.add_argument(
        "--once",
        action="store_true",
        help="Run a single operational polling cycle.",
    )
    group.add_argument(
        "--test",
        action="store_true",
        help="Run local unit & integration tests without touching the live hotel API.",
    )
    args = parser.parse_args()

    if args.check:
        return run_check()
    if args.once:
        return run_once()
    if args.test:
        return run_tests()
    return run_continuous()


if __name__ == "__main__":
    sys.exit(main())
