"""
Background polling + in-memory cache.

A single APScheduler BackgroundScheduler refreshes the cache every POLL_INTERVAL
seconds. The cache holds today's shifts and a "currently clocked in" list so
the dashboard renders instantly without waiting on Firebird.

Routes that need a longer date range (e.g. CSV export, weekly summary) query
db.py directly — those happen rarely and a fresh connection is cheap.
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import date, datetime, timedelta
from typing import Any, Optional

from apscheduler.schedulers.background import BackgroundScheduler

import db

log = logging.getLogger("tg.scheduler")

POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "60"))


class Cache:
    """Thread-safe snapshot of the most recent poll."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.last_poll_at: Optional[datetime] = None
        self.last_poll_ok: bool = False
        self.last_error: Optional[str] = None
        self.last_punch_at: Optional[datetime] = None   # most recent PCHACTUALDATE in DB
        self.todays_shifts: list[dict[str, Any]] = []
        self.currently_in: list[dict[str, Any]] = []
        self.missed_yesterday: list[dict[str, Any]] = []
        self.employees: list[dict[str, Any]] = []
        self.poll_count: int = 0

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "last_poll_at":     self.last_poll_at.isoformat() if self.last_poll_at else None,
                "last_poll_ok":     self.last_poll_ok,
                "last_error":       self.last_error,
                "last_punch_at":    self.last_punch_at.isoformat() if self.last_punch_at else None,
                "todays_shifts":    list(self.todays_shifts),
                "currently_in":     list(self.currently_in),
                "missed_yesterday": list(self.missed_yesterday),
                "employees":        list(self.employees),
                "poll_count":       self.poll_count,
            }

    def update(self, **kwargs: Any) -> None:
        with self._lock:
            for k, v in kwargs.items():
                setattr(self, k, v)


cache = Cache()


def refresh_now() -> dict[str, Any]:
    """Run one poll cycle synchronously. Returns the new cache snapshot."""
    started = datetime.now()
    try:
        today = date.today()
        todays = db.shifts_for_day(today)
        currently = [s for s in todays if s["status"] == "open"]
        missed = db.missed_punches_yesterday(today)

        # Refresh the employee list periodically. Cheap.
        try:
            emps = db.list_employees()
        except Exception:
            log.exception("employee list refresh failed (continuing with old list)")
            emps = cache.snapshot()["employees"]

        # Most recent punch in the DB — independent of "today" filtering, so
        # users see if the DB is receiving fresh data at all.
        try:
            last_punch = db.last_punch_at()
        except Exception:
            log.exception("last_punch_at query failed")
            last_punch = cache.last_punch_at

        cache.update(
            last_poll_at=started,
            last_poll_ok=True,
            last_error=None,
            last_punch_at=last_punch,
            todays_shifts=todays,
            currently_in=currently,
            missed_yesterday=missed,
            employees=emps,
            poll_count=cache.poll_count + 1,
        )
        log.info(
            "poll ok in %.2fs — %d shifts today, %d currently in, %d missed yesterday, last punch %s",
            (datetime.now() - started).total_seconds(),
            len(todays), len(currently), len(missed),
            last_punch.isoformat() if last_punch else "none",
        )
    except Exception as e:
        log.exception("poll failed")
        cache.update(
            last_poll_at=started,
            last_poll_ok=False,
            last_error=f"{type(e).__name__}: {e}",
            poll_count=cache.poll_count + 1,
        )
    return cache.snapshot()


_scheduler: Optional[BackgroundScheduler] = None


def start() -> None:
    """Start the background scheduler. Safe to call multiple times."""
    global _scheduler
    if _scheduler is not None:
        return

    s = BackgroundScheduler(daemon=True, timezone="UTC")
    s.add_job(
        refresh_now,
        trigger="interval",
        seconds=POLL_INTERVAL,
        id="tg-poll",
        max_instances=1,
        coalesce=True,
        # Kick off the first run immediately
        next_run_time=datetime.now() + timedelta(seconds=1),
    )
    s.start()
    _scheduler = s
    log.info("scheduler started, polling every %ds", POLL_INTERVAL)


def stop() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
