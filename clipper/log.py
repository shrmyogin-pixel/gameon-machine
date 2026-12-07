"""Logging to console and data/logs/clipper.log."""
from __future__ import annotations

import logging
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path


class SafeRotatingFileHandler(RotatingFileHandler):
    """On Windows a log another process holds open (the review page, the pod watchdog) cannot be renamed, and the plain
    handler then lost every line after the 2 MB mark (11:22 to 13:23 on 7 Dec 2026). Here a failed rollover keeps writing
    to the same file and is tried again a minute later."""
    RETRY_SECONDS = 60.0
    _next_try = 0.0

    def shouldRollover(self, record) -> bool:
        if time.monotonic() < self._next_try:
            return False
        return super().shouldRollover(record)

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except OSError:
            self._next_try = time.monotonic() + self.RETRY_SECONDS
            if self.stream is None or getattr(self.stream, "closed", False):
                self.stream = self._open()


def setup_logging(log_file: Path) -> logging.Logger:
    logger = logging.getLogger("clipper")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = SafeRotatingFileHandler(log_file, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except OSError as exc:  # logging problems must never stop the tool
        print(f"Warning: cannot write log file: {exc}")
    return logger
