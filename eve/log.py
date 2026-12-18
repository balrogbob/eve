"""Logging for Eve: console, a rotating file, and a ring buffer the web GUI reads.

The ring buffer is what backs `GET /api/logs` and the SSE `log` event, so the page shows the same
lines the terminal does without anybody having to tail a file.
"""

from __future__ import annotations

import itertools
import logging
import sys
import threading
import time
from collections import deque
from logging.handlers import RotatingFileHandler

_RING: deque[dict] = deque(maxlen=2000)
_SEQ = itertools.count(1)
_LOCK = threading.RLock()
_LISTENERS: list = []
_READY = False

LEVELS = {"DEBUG": logging.DEBUG, "INFO": logging.INFO, "WARNING": logging.WARNING,
          "ERROR": logging.ERROR}


class RingHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:
            return
        entry = {"seq": next(_SEQ), "ts": round(record.created, 3), "level": record.levelname,
                 "logger": record.name.replace("eve.", ""), "msg": msg}
        with _LOCK:
            _RING.append(entry)
        for listener in list(_LISTENERS):
            try:
                listener(entry)
            except Exception:
                pass


def setup(level: str = "INFO", log_dir=None, quiet_console: bool = False) -> logging.Logger:
    """Configure the root eve logger once; safe to call again to change the level."""
    global _READY
    root = logging.getLogger("eve")
    root.setLevel(LEVELS.get(str(level).upper(), logging.INFO))
    if not _READY:
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)-12s %(message)s",
                                               "%H:%M:%S"))
        root.addHandler(console)
        root.addHandler(RingHandler())
        if log_dir is not None:
            try:
                file_handler = RotatingFileHandler(
                    str(log_dir / "eve.log") if hasattr(log_dir, "parent") else str(log_dir),
                    maxBytes=2_000_000, backupCount=3, encoding="utf-8")
                file_handler.setFormatter(logging.Formatter(
                    "%(asctime)s %(levelname)-7s %(name)-14s %(message)s"))
                root.addHandler(file_handler)
            except OSError:
                pass  # a log file is nice to have, not required
        root.propagate = False
        _READY = True
    if quiet_console:
        for handler in root.handlers:
            if isinstance(handler, logging.StreamHandler) and not isinstance(handler, RingHandler):
                handler.setLevel(logging.WARNING)
    return root


def get(name: str = "") -> logging.Logger:
    return logging.getLogger("eve" + (f".{name}" if name else ""))


def subscribe(callback) -> None:
    """Call `callback(entry)` for every new log record (used by the SSE hub)."""
    _LISTENERS.append(callback)


def recent(limit: int = 200, since: int = 0) -> list[dict]:
    with _LOCK:
        items = [e for e in _RING if e["seq"] > since]
    return items[-limit:]


def utc_stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime())
