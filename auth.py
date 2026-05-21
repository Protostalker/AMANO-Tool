"""
Authentication.

Two parallel mechanisms:

  * Session cookies (itsdangerous-signed) — for human users in the browser.
  * Bearer tokens — for HQ-to-secondary API calls.

API routes accept either. Browser routes only accept session cookies.
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets
from typing import Optional

from fastapi import Cookie, HTTPException, Request, status
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

import sites

log = logging.getLogger("tg.auth")

SECRET_KEY = os.getenv("SECRET_KEY", "")
if not SECRET_KEY or SECRET_KEY == "CHANGE-ME-TO-A-LONG-RANDOM-STRING":
    SECRET_KEY = secrets.token_urlsafe(64)
    log.warning(
        "SECRET_KEY env var is missing or default - generated a random one "
        "for this process. Sessions will not survive restarts. "
        "Set SECRET_KEY in .env."
    )

DASH_USER = os.getenv("DASH_USER", "admin")
DASH_PASSWORD = os.getenv("DASH_PASSWORD", "changeme")

SESSION_COOKIE = "tg_session"
SESSION_MAX_AGE = 8 * 60 * 60

_serializer = URLSafeTimedSerializer(SECRET_KEY, salt="tg-dashboard-session")


def verify_credentials(username: str, password: str) -> bool:
    u_ok = hmac.compare_digest(username.encode("utf-8"), DASH_USER.encode("utf-8"))
    p_ok = hmac.compare_digest(password.encode("utf-8"), DASH_PASSWORD.encode("utf-8"))
    return u_ok and p_ok


def make_session_token(username: str) -> str:
    return _serializer.dumps({"u": username})


def read_session_token(token: str) -> Optional[str]:
    try:
        data = _serializer.loads(token, max_age=SESSION_MAX_AGE)
        return data.get("u")
    except SignatureExpired:
        log.debug("session expired")
    except BadSignature:
        log.warning("bad session signature")
    return None


def current_user(request: Request) -> Optional[str]:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    return read_session_token(token)


def require_user(request: Request, tg_session: Optional[str] = Cookie(default=None)) -> str:
    """Browser dependency. Redirects to /login if no session."""
    user = current_user(request)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            detail="login_required",
            headers={"Location": "/login"},
        )
    return user


def verify_api_token(token: str) -> bool:
    """Constant-time compare against the configured API_TOKEN."""
    if not sites.API_TOKEN or sites.API_TOKEN.startswith("CHANGE-ME"):
        return False
    return hmac.compare_digest(token.encode("utf-8"),
                               sites.API_TOKEN.encode("utf-8"))


def _extract_bearer(request: Request) -> Optional[str]:
    auth_h = request.headers.get("authorization", "")
    if not auth_h.lower().startswith("bearer "):
        return None
    return auth_h[7:].strip()


def require_user_or_token(request: Request) -> str:
    """API dependency. Accepts either a valid session cookie OR a valid
    Bearer token. Returns a caller-identifier string."""
    user = current_user(request)
    if user:
        return user
    bearer = _extract_bearer(request)
    if bearer and verify_api_token(bearer):
        return f"api:{sites.SITE_NAME}"
    raise HTTPException(status_code=401, detail="not authenticated")


# Back-compat alias
require_user_json = require_user_or_token
