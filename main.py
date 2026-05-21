"""
FastAPI entry point for the TimeGuardian dashboard.
See README for the route map per MODE (HQ vs SECONDARY).
"""

from __future__ import annotations

import csv
import io
import logging
import os
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from typing import Optional

import httpx
from fastapi import FastAPI, Form, HTTPException, Query, Request, Response, status
from fastapi.responses import (HTMLResponse, JSONResponse, RedirectResponse,
                                StreamingResponse)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

import audit
import auth
import db
import scheduler
import sites

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
log = logging.getLogger("tg.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("starting up - MODE=%s SITE=%s (%s) Firebird=%s:%s db=%s",
             sites.MODE, sites.SITE_NAME, sites.SITE_DISPLAY_NAME,
             db.FB_HOST, db.FB_PORT, db.FB_DATABASE)
    if sites.is_hq_mode():
        site_count = len(sites.all_sites())
        log.info("HQ mode: %d sites configured", site_count)
        if site_count == 0:
            log.warning("HQ mode but SITES env var is empty - /hq will be empty.")
    audit.init()
    try:
        s = db.get_schema()
        log.info("startup schema probe ok. PUNCH cols=%d EMPLOYEE cols=%d",
                 len(s.punch_cols), len(s.employee_cols))
    except Exception as e:
        log.warning("startup schema probe failed (scheduler will retry): %s", e)
    scheduler.start()
    try:
        yield
    finally:
        scheduler.stop()


app = FastAPI(title="TimeGuardian Dashboard", lifespan=lifespan)
templates = Jinja2Templates(directory="templates")
app.mount("/static", StaticFiles(directory="static"), name="static")


# --- helpers --------------------------------------------------------------

def _fmt_dt(dt):
    if dt is None: return ""
    if isinstance(dt, datetime): return dt.strftime("%Y-%m-%d %H:%M:%S")
    return str(dt)

def _fmt_time(dt):
    if dt is None: return "-"
    if isinstance(dt, datetime): return dt.strftime("%H:%M:%S")
    return str(dt)

def _parse_date(s, default):
    if not s: return default
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return default

def _shifts_to_jsonable(shifts):
    out = []
    for sh in shifts:
        out.append({
            **sh,
            "in_ts":  _fmt_dt(sh.get("in_ts")),
            "out_ts": _fmt_dt(sh.get("out_ts")),
            "date":   sh["date"].isoformat() if hasattr(sh.get("date"), "isoformat") else str(sh.get("date")),
            "in_time":  _fmt_time(sh.get("in_ts")),
            "out_time": _fmt_time(sh.get("out_ts")),
        })
    return out

def _require_hq_mode():
    if not sites.is_hq_mode():
        raise HTTPException(status_code=404, detail="Not Found")


def _local_state_snapshot() -> dict:
    """Return the local cache in the same shape /api/state returns.

    Used wherever HQ needs the local site's state — bypasses an HTTP
    self-call (which would deadlock single-worker uvicorn).
    """
    snap = scheduler.cache.snapshot()
    snap["todays_shifts"]    = _shifts_to_jsonable(snap["todays_shifts"])
    snap["currently_in"]     = _shifts_to_jsonable(snap["currently_in"])
    snap["missed_yesterday"] = _shifts_to_jsonable(snap["missed_yesterday"])
    return snap


# --- exception handler ----------------------------------------------------

@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request, exc):
    if exc.status_code == status.HTTP_303_SEE_OTHER and exc.headers and exc.headers.get("Location"):
        return RedirectResponse(url=exc.headers["Location"], status_code=303)
    path = request.url.path
    if path.startswith("/api/") or "/export.csv" in path or (path.startswith("/site/") and "/api/" in path):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
    return HTMLResponse(f"<h1>{exc.status_code}</h1><p>{exc.detail}</p>", status_code=exc.status_code)


# --- liveness -------------------------------------------------------------

@app.get("/healthz")
async def healthz():
    snap = scheduler.cache.snapshot()
    return {"ok": True, "mode": sites.MODE, "site": sites.SITE_NAME,
            "last_poll_at": snap["last_poll_at"], "last_poll_ok": snap["last_poll_ok"],
            "last_error": snap["last_error"], "poll_count": snap["poll_count"]}


# --- auth routes ----------------------------------------------------------

@app.get("/login", response_class=HTMLResponse)
async def login_form(request: Request, next: str = "/"):
    if auth.current_user(request):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse("login.html",
        {"request": request, "error": None, "next": next})


@app.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request,
                       username: str = Form(...), password: str = Form(...),
                       next: str = Form("/")):
    if not auth.verify_credentials(username, password):
        audit.log_event("login_failed", request, user=username)
        return templates.TemplateResponse("login.html",
            {"request": request, "error": "Invalid username or password.", "next": next},
            status_code=401)
    token = auth.make_session_token(username)
    audit.log_event("login_ok", request, user=username)
    target = next if next.startswith("/") and not next.startswith("//") else "/"
    resp = RedirectResponse(target, status_code=303)
    resp.set_cookie(auth.SESSION_COOKIE, token,
                    max_age=auth.SESSION_MAX_AGE,
                    httponly=True, samesite="lax", secure=False)
    return resp


@app.post("/logout")
async def logout(request: Request):
    user = auth.current_user(request)
    if user:
        audit.log_event("logout", request, user=user)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(auth.SESSION_COOKIE)
    return resp


# --- smart root -----------------------------------------------------------

@app.get("/")
async def root_redirect(request: Request):
    if not auth.current_user(request):
        return RedirectResponse("/login", status_code=303)
    return RedirectResponse("/hq" if sites.is_hq_mode() else "/dashboard",
                            status_code=303)


# --- local dashboard ------------------------------------------------------

def _render_local_dashboard(request, user):
    snap = scheduler.cache.snapshot()
    today = date.today()
    week_start = today - timedelta(days=today.weekday())
    try:
        weekly = db.weekly_hours(week_start, today)
    except Exception:
        log.exception("weekly hours query failed")
        weekly = []
    return templates.TemplateResponse("dashboard.html", {
        "request": request, "user": user,
        "today": today, "week_start": week_start,
        "snap": snap,
        "todays_shifts": _shifts_to_jsonable(snap["todays_shifts"]),
        "currently_in":  _shifts_to_jsonable(snap["currently_in"]),
        "missed":        _shifts_to_jsonable(snap["missed_yesterday"]),
        "employees":     snap["employees"],
        "weekly":        weekly,
        "fb_host":       db.FB_HOST, "fb_port": db.FB_PORT,
        "api_base":      "", "is_remote_view": False,
        "site_display":  sites.SITE_DISPLAY_NAME,
        "site_name":     sites.SITE_NAME,
        "is_hq":         sites.is_hq_mode(),
    })


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard_local(request: Request):
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    audit.log_event("view_dashboard", request, user=user, detail=sites.SITE_NAME)
    return _render_local_dashboard(request, user)


# --- local API ------------------------------------------------------------

@app.get("/api/state")
async def api_state(request: Request):
    auth.require_user_or_token(request)
    return _local_state_snapshot()


@app.post("/api/refresh")
async def api_refresh(request: Request):
    caller = auth.require_user_or_token(request)
    audit.log_event("manual_refresh", request, user=caller)
    scheduler.refresh_now()
    return _local_state_snapshot()


@app.get("/api/punches")
async def api_punches(request: Request,
                       start: Optional[str] = Query(None),
                       end: Optional[str] = Query(None),
                       emp_id: Optional[int] = Query(None)):
    auth.require_user_or_token(request)
    today = date.today()
    s = _parse_date(start, today); e = _parse_date(end, today)
    if e < s:
        raise HTTPException(status_code=400, detail="end before start")
    if (e - s).days > 366:
        raise HTTPException(status_code=400, detail="range too large (max 366 days)")
    try:
        shifts = db.shifts_for_range(s, e, emp_id=emp_id)
    except Exception as ex:
        log.exception("punches query failed")
        raise HTTPException(status_code=500, detail=str(ex))
    return {"start": s.isoformat(), "end": e.isoformat(),
            "shifts": _shifts_to_jsonable(shifts)}


@app.get("/api/weekly")
async def api_weekly(request: Request,
                      start: Optional[str] = Query(None),
                      end: Optional[str] = Query(None)):
    auth.require_user_or_token(request)
    today = date.today()
    s = _parse_date(start, today - timedelta(days=today.weekday()))
    e = _parse_date(end, today)
    return {"start": s.isoformat(), "end": e.isoformat(),
            "rows": db.weekly_hours(s, e)}


@app.get("/api/schema")
async def api_schema(request: Request):
    auth.require_user_or_token(request)
    try:
        sc = db.get_schema()
    except Exception as ex:
        raise HTTPException(status_code=500, detail=str(ex))
    return {
        "punch_cols":    [list(c) for c in sc.punch_cols],
        "employee_cols": [list(c) for c in sc.employee_cols],
        "resolved": {
            "punch_id":             sc.punch_id,
            "punch_emp":            sc.punch_emp,
            "punch_loc_name":       sc.punch_loc_name,
            "punch_loc_id":         sc.punch_loc_id,
            "punch_type":           sc.punch_type,
            "punch_ts_col":         sc.punch_ts_col,
            "punch_ts_is_epoch_ms": sc.punch_ts_is_epoch_ms,
            "punch_calc_col":       sc.punch_calc_col,
            "punch_date":           sc.punch_date,
            "punch_time":           sc.punch_time,
            "emp_id":               sc.emp_id,
            "emp_fname":            sc.emp_fname,
            "emp_lname":            sc.emp_lname,
            "emp_badge":            sc.emp_badge,
            "emp_active":           sc.emp_active,
        },
    }


@app.get("/api/audit")
async def api_audit(request: Request, limit: int = Query(100, ge=1, le=1000)):
    user = auth.current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="not authenticated")
    return {"entries": audit.recent(limit)}


# --- local CSV export -----------------------------------------------------

@app.get("/export.csv")
async def export_csv(request: Request,
                      start: Optional[str] = Query(None),
                      end: Optional[str] = Query(None),
                      emp_id: Optional[int] = Query(None)):
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    today = date.today()
    s = _parse_date(start, today); e = _parse_date(end, today)
    if e < s:
        raise HTTPException(status_code=400, detail="end before start")
    audit.log_event("export_csv", request, user=user,
                    detail=f"{s.isoformat()}..{e.isoformat()} emp={emp_id}")
    shifts = db.shifts_for_range(s, e, emp_id=emp_id)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Employee", "Badge", "In", "Out", "Hours", "Status"])
    for sh in shifts:
        name = f"{sh.get('lname','')}, {sh.get('fname','')}".strip(", ")
        w.writerow([
            sh["date"].isoformat() if hasattr(sh["date"], "isoformat") else sh["date"],
            name, sh.get("badge", ""),
            _fmt_dt(sh.get("in_ts")), _fmt_dt(sh.get("out_ts")),
            "" if sh.get("hours") is None else f"{sh['hours']:.2f}",
            sh.get("status", ""),
        ])
    buf.seek(0)
    filename = f"timeguardian_{sites.SITE_NAME}_{s.isoformat()}_to_{e.isoformat()}.csv"
    return StreamingResponse(iter([buf.read()]), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})


# =========================================================================
# HQ-MODE ROUTES
# =========================================================================

@app.get("/hq", response_class=HTMLResponse)
async def hq_index(request: Request):
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/login?next=/hq", status_code=303)
    _require_hq_mode()
    audit.log_event("view_hq", request, user=user)
    site_cards = []
    for site in sites.all_sites():
        card = {
            "name": site.name, "display_name": site.display_name,
            "base_url": site.base_url, "is_local": site.is_local,
            "ok": False, "last_poll_at": None, "last_punch_at": None,
            "currently_in_count": 0, "todays_shifts_count": 0, "error": None,
        }
        try:
            if site.is_local:
                st = _local_state_snapshot()
            else:
                st = sites.get_remote(site).state()
            card["ok"] = bool(st.get("last_poll_ok"))
            card["last_poll_at"] = st.get("last_poll_at")
            card["last_punch_at"] = st.get("last_punch_at")
            card["currently_in_count"]  = len(st.get("currently_in", []))
            card["todays_shifts_count"] = len(st.get("todays_shifts", []))
        except httpx.HTTPError as e:
            card["error"] = f"{type(e).__name__}: {e}"
        except Exception as e:
            card["error"] = f"{type(e).__name__}: {e}"
        site_cards.append(card)
    return templates.TemplateResponse("hq_index.html", {
        "request": request, "user": user,
        "site_display": sites.SITE_DISPLAY_NAME,
        "site_name": sites.SITE_NAME, "is_hq": True,
        "sites": site_cards,
    })


def _render_remote_dashboard(request, user, site):
    # Local site: read in-process cache directly. Avoids an HTTP self-call
    # that would deadlock single-worker uvicorn.
    if site.is_local:
        snap = _local_state_snapshot()
        today = date.today()
        week_start = today - timedelta(days=today.weekday())
        try:
            weekly = db.weekly_hours(week_start, today)
        except Exception:
            log.exception("local weekly hours query failed")
            weekly = []
        employees = snap.get("employees", [])
    else:
        client = sites.get_remote(site)
        try:
            snap = client.state()
            weekly = client.weekly().get("rows", [])
            employees = snap.get("employees", [])
        except httpx.HTTPError as e:
            return HTMLResponse(
                f"<h1>503 - Site '{site.display_name}' unreachable</h1>"
                f"<p><code>{type(e).__name__}: {e}</code></p>"
                f"<p><a href='/hq'>Back to HQ</a></p>",
                status_code=503,
            )
    today = date.today()
    week_start = today - timedelta(days=today.weekday())
    api_base = f"/site/{site.name}"
    return templates.TemplateResponse("dashboard.html", {
        "request": request, "user": user,
        "today": today, "week_start": week_start,
        "snap": snap,
        "todays_shifts": snap.get("todays_shifts", []),
        "currently_in":  snap.get("currently_in", []),
        "missed":        snap.get("missed_yesterday", []),
        "employees":     employees, "weekly": weekly,
        "fb_host": "(local)" if site.is_local else "(remote)", "fb_port": "",
        "api_base": api_base, "is_remote_view": True,
        "site_display": site.display_name, "site_name": site.name,
        "is_hq": True,
    })


@app.get("/site/{name}", response_class=HTMLResponse)
async def site_dashboard(name: str, request: Request):
    user = auth.current_user(request)
    if not user:
        return RedirectResponse(f"/login?next=/site/{name}", status_code=303)
    _require_hq_mode()
    site = sites.get_site(name)
    if site is None:
        raise HTTPException(status_code=404, detail=f"Unknown site '{name}'")
    audit.log_event("view_site", request, user=user, detail=name)
    return _render_remote_dashboard(request, user, site)


def _proxy_lookup(name):
    _require_hq_mode()
    site = sites.get_site(name)
    if site is None:
        raise HTTPException(status_code=404, detail=f"Unknown site '{name}'")
    return site


def _proxy_user(request):
    user = auth.current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="not authenticated")
    return user


@app.get("/site/{name}/api/state")
async def proxy_state(name: str, request: Request):
    _proxy_user(request); site = _proxy_lookup(name)
    if site.is_local:
        return _local_state_snapshot()
    try:
        return sites.get_remote(site).state()
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"upstream: {e}")


@app.post("/site/{name}/api/refresh")
async def proxy_refresh(name: str, request: Request):
    user = _proxy_user(request); site = _proxy_lookup(name)
    audit.log_event("remote_refresh", request, user=user, detail=name)
    if site.is_local:
        scheduler.refresh_now()
        return _local_state_snapshot()
    try:
        return sites.get_remote(site).refresh()
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"upstream: {e}")


@app.get("/site/{name}/api/punches")
async def proxy_punches(name: str, request: Request,
                         start: Optional[str] = Query(None),
                         end: Optional[str] = Query(None),
                         emp_id: Optional[int] = Query(None)):
    _proxy_user(request); site = _proxy_lookup(name)
    today = date.today()
    s = _parse_date(start, today); e = _parse_date(end, today)
    if site.is_local:
        try:
            shifts = db.shifts_for_range(s, e, emp_id=emp_id)
        except Exception as ex:
            raise HTTPException(status_code=500, detail=str(ex))
        return {"start": s.isoformat(), "end": e.isoformat(),
                "shifts": _shifts_to_jsonable(shifts)}
    try:
        return sites.get_remote(site).punches(s.isoformat(), e.isoformat(), emp_id)
    except httpx.HTTPError as ex:
        raise HTTPException(status_code=502, detail=f"upstream: {ex}")


@app.get("/site/{name}/api/weekly")
async def proxy_weekly(name: str, request: Request,
                        start: Optional[str] = Query(None),
                        end: Optional[str] = Query(None)):
    _proxy_user(request); site = _proxy_lookup(name)
    today = date.today()
    s = _parse_date(start, today - timedelta(days=today.weekday()))
    e = _parse_date(end, today)
    if site.is_local:
        return {"start": s.isoformat(), "end": e.isoformat(),
                "rows": db.weekly_hours(s, e)}
    try:
        return sites.get_remote(site).weekly(start, end)
    except httpx.HTTPError as ex:
        raise HTTPException(status_code=502, detail=f"upstream: {ex}")


@app.get("/site/{name}/api/schema")
async def proxy_schema(name: str, request: Request):
    _proxy_user(request); site = _proxy_lookup(name)
    if site.is_local:
        try:
            sc = db.get_schema()
        except Exception as ex:
            raise HTTPException(status_code=500, detail=str(ex))
        return {"resolved": {"punch_ts_col": sc.punch_ts_col,
                              "punch_emp": sc.punch_emp,
                              "emp_fname": sc.emp_fname,
                              "emp_lname": sc.emp_lname,
                              "emp_badge": sc.emp_badge}}
    try:
        return sites.get_remote(site).schema()
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"upstream: {e}")


@app.get("/site/{name}/export.csv")
async def proxy_export(name: str, request: Request,
                        start: Optional[str] = Query(None),
                        end: Optional[str] = Query(None),
                        emp_id: Optional[int] = Query(None)):
    user = auth.current_user(request)
    if not user:
        return RedirectResponse(f"/login?next=/site/{name}", status_code=303)
    site = _proxy_lookup(name)
    today = date.today()
    s = _parse_date(start, today); e = _parse_date(end, today)
    audit.log_event("remote_export_csv", request, user=user,
                    detail=f"{name} {s.isoformat()}..{e.isoformat()} emp={emp_id}")

    if site.is_local:
        # Re-use the local exporter inline
        shifts = db.shifts_for_range(s, e, emp_id=emp_id)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Date", "Employee", "Badge", "In", "Out", "Hours", "Status"])
        for sh in shifts:
            nm = f"{sh.get('lname','')}, {sh.get('fname','')}".strip(", ")
            w.writerow([
                sh["date"].isoformat() if hasattr(sh["date"], "isoformat") else sh["date"],
                nm, sh.get("badge", ""),
                _fmt_dt(sh.get("in_ts")), _fmt_dt(sh.get("out_ts")),
                "" if sh.get("hours") is None else f"{sh['hours']:.2f}",
                sh.get("status", ""),
            ])
        buf.seek(0)
        body = buf.read().encode("utf-8")
    else:
        try:
            body = sites.get_remote(site).export_csv_stream(s.isoformat(), e.isoformat(), emp_id)
        except httpx.HTTPError as ex:
            raise HTTPException(status_code=502, detail=f"upstream: {ex}")
    filename = f"timeguardian_{site.name}_{s.isoformat()}_to_{e.isoformat()}.csv"
    return Response(content=body, media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})
