"""
Multi-site layer.

Modes (set via the MODE env var):

    SECONDARY  — this install only shows its own dashboard. /hq returns 404.
    HQ         — additionally renders the site picker at /hq and proxies
                 dashboard views for any site listed in the SITES env var.

Configuration:

    SITE_NAME           short name of THIS install (e.g. "office-la")
    SITE_DISPLAY_NAME   human label for THIS install
    API_TOKEN           bearer token THIS install requires on /api/* calls
    SITES               (HQ only) JSON list of every site HQ should know about,
                        INCLUDING the HQ install itself

The HQ install talks to secondaries by calling their existing /api/* endpoints
over HTTPS with the per-site bearer token. The user's browser only ever talks
to HQ — never directly to a secondary. This means:

  * Each secondary only needs to be reachable from HQ (not from end users).
  * Bearer tokens never reach the browser.
  * Adding HTTPS in front of each secondary is sufficient for transport security.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Optional

import httpx

log = logging.getLogger("tg.sites")


# ---------------------------------------------------------------------------
# Env config
# ---------------------------------------------------------------------------

MODE = os.getenv("MODE", "SECONDARY").upper().strip()
SITE_NAME = os.getenv("SITE_NAME", "office-1").strip()
SITE_DISPLAY_NAME = os.getenv("SITE_DISPLAY_NAME", "Office 1").strip()
API_TOKEN = os.getenv("API_TOKEN", "").strip()
REMOTE_TIMEOUT = float(os.getenv("REMOTE_TIMEOUT", "10"))

if MODE not in ("HQ", "SECONDARY"):
    log.warning("MODE=%s unrecognized, defaulting to SECONDARY", MODE)
    MODE = "SECONDARY"

if not API_TOKEN or API_TOKEN.startswith("CHANGE-ME"):
    log.warning("API_TOKEN is unset or default — inbound /api/* token auth "
                "will refuse all bearer-token requests. Set API_TOKEN in .env.")


def is_hq_mode() -> bool:
    return MODE == "HQ"


# ---------------------------------------------------------------------------
# Site config + remote client
# ---------------------------------------------------------------------------

@dataclass
class SiteConfig:
    name: str
    display_name: str
    base_url: str         # e.g. "https://phx.example.com:8080"
    api_token: str        # token this site expects on its /api/*

    @property
    def is_local(self) -> bool:
        """True if base_url points at this same install (loopback)."""
        bu = self.base_url.lower()
        return ("localhost" in bu) or ("127.0.0.1" in bu) or ("://0.0.0.0" in bu)


def _load_sites_from_env() -> list[SiteConfig]:
    raw = os.getenv("SITES", "").strip()
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as e:
        log.error("SITES env var is not valid JSON: %s", e)
        return []
    if not isinstance(items, list):
        log.error("SITES env var must be a JSON array, got %s", type(items).__name__)
        return []
    out: list[SiteConfig] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            log.warning("SITES[%d] is not an object, skipping: %r", i, item)
            continue
        try:
            out.append(SiteConfig(
                name=str(item["name"]).strip(),
                display_name=str(item.get("display_name") or item["name"]).strip(),
                base_url=str(item["base_url"]).rstrip("/"),
                api_token=str(item["api_token"]),
            ))
        except KeyError as e:
            log.warning("SITES[%d] missing key %s, skipping", i, e)
    return out


_sites_cache: Optional[list[SiteConfig]] = None
_sites_lock = threading.Lock()


def all_sites() -> list[SiteConfig]:
    """Return every site HQ knows about. Empty for secondary installs."""
    global _sites_cache
    with _sites_lock:
        if _sites_cache is None:
            _sites_cache = _load_sites_from_env() if is_hq_mode() else []
            if is_hq_mode():
                log.info("HQ mode: loaded %d sites — %s",
                         len(_sites_cache), [s.name for s in _sites_cache])
        return list(_sites_cache)


def get_site(name: str) -> Optional[SiteConfig]:
    for s in all_sites():
        if s.name == name:
            return s
    return None


# ---------------------------------------------------------------------------
# Per-site cached client
# ---------------------------------------------------------------------------

class RemoteSite:
    """Thin HTTP client for one site's /api/* endpoints.

    Per-instance 60-second cache on the /state response, since the dashboard
    will re-render it on every page load. Per-call POST/refresh and range
    queries bypass the cache.
    """

    CACHE_TTL = 60.0

    def __init__(self, config: SiteConfig) -> None:
        self.config = config
        self._state_cache: tuple[float, dict] | None = None
        self._lock = threading.Lock()

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.config.api_token}"}

    def _url(self, path: str) -> str:
        return f"{self.config.base_url}{path}"

    def _get(self, path: str, params: Optional[dict] = None) -> Any:
        with httpx.Client(timeout=REMOTE_TIMEOUT) as c:
            r = c.get(self._url(path), params=params, headers=self._headers())
            r.raise_for_status()
            return r.json()

    def _post(self, path: str, params: Optional[dict] = None) -> Any:
        with httpx.Client(timeout=REMOTE_TIMEOUT) as c:
            r = c.post(self._url(path), params=params, headers=self._headers())
            r.raise_for_status()
            return r.json()

    def state(self, force: bool = False) -> dict:
        now = time.time()
        with self._lock:
            cached = self._state_cache
        if not force and cached is not None and (now - cached[0]) < self.CACHE_TTL:
            return cached[1]
        data = self._get("/api/state")
        with self._lock:
            self._state_cache = (now, data)
        return data

    def refresh(self) -> dict:
        data = self._post("/api/refresh")
        with self._lock:
            self._state_cache = (time.time(), data)
        return data

    def punches(self, start: str, end: str, emp_id: Optional[int] = None) -> dict:
        params = {"start": start, "end": end}
        if emp_id is not None:
            params["emp_id"] = emp_id
        return self._get("/api/punches", params=params)

    def weekly(self, start: Optional[str] = None, end: Optional[str] = None) -> dict:
        params = {}
        if start: params["start"] = start
        if end:   params["end"] = end
        return self._get("/api/weekly", params=params)

    def schema(self) -> dict:
        return self._get("/api/schema")

    def export_csv_stream(self, start: str, end: str,
                          emp_id: Optional[int] = None) -> bytes:
        """Fetch the CSV bytes from the remote site for proxy-streaming."""
        params = {"start": start, "end": end}
        if emp_id is not None:
            params["emp_id"] = emp_id
        with httpx.Client(timeout=REMOTE_TIMEOUT) as c:
            r = c.get(self._url("/export.csv"),
                      params=params, headers=self._headers())
            r.raise_for_status()
            return r.content


# Singleton-per-site cache so the 60s state cache actually persists across requests.
_remote_clients: dict[str, RemoteSite] = {}
_remote_lock = threading.Lock()


def get_remote(site: SiteConfig) -> RemoteSite:
    with _remote_lock:
        cli = _remote_clients.get(site.name)
        if cli is None:
            cli = RemoteSite(site)
            _remote_clients[site.name] = cli
        return cli
