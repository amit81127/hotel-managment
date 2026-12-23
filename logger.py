from __future__ import annotations

import logging
import re
import sys
from pathlib import Path

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]|\x1b\[[0-9;]*[A-Za-z]")


def sanitize_log_text(value: object, max_len: int = 500) -> str:
    """Strip ANSI escape sequences and control characters to prevent log injection."""
    text = str(value if value is not None else "")
    text = _CONTROL_CHAR_RE.sub("", text)
    text = text.replace("\r", " ").replace("\n", " ")
    if len(text) > max_len:
        text = text[: max_len - 3] + "..."
    return text


def setup_logger(
    name: str = "hotel_agent",
    level: str = "INFO",
    log_file: str | None = None,
) -> logging.Logger:
    """Configure a structured console + optional file logger safe on Windows."""
    logger = logging.getLogger(name)
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logger.setLevel(numeric_level)

    if logger.handlers:
        return logger

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console_handler = logging.StreamHandler(stream=sys.stdout)
    console_handler.setLevel(numeric_level)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(path, encoding="utf-8")
        file_handler.setLevel(numeric_level)
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    logger.propagate = False
    return logger
