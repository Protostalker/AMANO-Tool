"""
Simple append-only audit log of dashboard access events.

Stored as JSON Lines in /app/data/audit.log so it survives container restarts
(the data/ folder is bind-mounted via docker-compose). Cap on disk size is
enforced lazily — we rotate when the file passes ~5MB.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from fastapi import Request

log = logging.getLogger("tg.audit")

DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
AUDIT_PATH = DATA_DIR / "audit.log"
ROTATE_AT_BYTES = 5 * 1024 * 1024  # 5 MB

_lock = threading.Lock()


def init() -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        AUDIT_PATH.touch(exist_ok=True)
    except Exception:
        log.exception("audit.init failed — events will be best-effort only")


def _rotate_if_needed() -> None:
    try:
        if AUDIT_PATH.exists() and AUDIT_PATH.stat().st_size > ROTATE_AT_BYTES:
            backup = AUDIT_PATH.with_suffix(".log.1")
            if backup.exists():
                backup.unlink()
            AUDIT_PATH.rename(backup)
            AUDIT_PATH.touch()
    except Exception:
        log.exception("audit rotation failed")


def log_event(event: str, request: Optional[Request] = None, *,
              user: Optional[str] = None, detail: Optional[str] = None) -> None:
    entry: dict[str, Any] = {
        "ts":    datetime.now().isoformat(timespec="seconds"),
        "event": event,
        "user":  user,
    }
    if request is not None:
        # X-Forwarded-For when behind a reverse proxy, else direct peer
        fwd = request.headers.get("x-forwarded-for")
        client = (fwd.split(",")[0].strip() if fwd
                  else (request.client.host if request.client else None))
        entry["ip"] = client
        entry["path"] = str(request.url.path)
    if detail:
        entry["detail"] = detail

    line = json.dumps(entry, default=str)
    with _lock:
        _rotate_if_needed()
        try:
            with open(AUDIT_PATH, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            log.exception("audit write failed")


def recent(limit: int = 100) -> list[dict[str, Any]]:
    """Return the last `limit` audit entries (most recent first)."""
    if not AUDIT_PATH.exists():
        return []
    try:
        # Read all lines — file is bounded by rotation. Cheap enough.
        with open(AUDIT_PATH, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except Exception:
        log.exception("audit read failed")
        return []

    out: list[dict[str, Any]] = []
    for line in reversed(lines[-limit:]):
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out
