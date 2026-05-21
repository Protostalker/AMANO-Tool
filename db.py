"""
Firebird data layer for TimeGuardian TG.FDB.

This module talks to the real TG schema, which deviates from the handoff
document in two important ways (both confirmed by inspecting a live TG.FDB):

  1. Timestamps are stored as BIGINT milliseconds-since-Unix-epoch (UTC),
     not as native TIMESTAMP / DATE / TIME columns.

  2. Column names use TG's own prefixes: PCH* on PUNCH, EMP* on EMPLOYEE.
     There is no PUNCHID / PUNCHDATE / PUNCHTIME / PUNCHTYPE / EMPNUM.

The code is structured so a future TG release that renames columns won't
break us — we keep the candidate lists from the handoff as fallbacks. But
when the verified TG names are present we use them.

Design rules:

  * Read-only. No INSERT / UPDATE / DELETE statements anywhere in this file.
  * Connections open and close per query — Firebird's MVCC means a persistent
    connection would freeze on a stale snapshot and miss new punches.
  * PCHTYPE on the real TG schema is always 0; it does NOT identify IN vs OUT.
    Shifts are paired chronologically (1st = IN, 2nd = OUT, ...). The
    TYPE-based path is retained for installations where PCHTYPE is reliable.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, time as dtime
from typing import Any, Iterable, Optional

import fdb

log = logging.getLogger("tg.db")


# ---------------------------------------------------------------------------
# Connection configuration (read once from env on import).
# ---------------------------------------------------------------------------

FB_HOST = os.getenv("FB_HOST", "192.168.0.3")
FB_PORT = int(os.getenv("FB_PORT", "3051"))
FB_DATABASE = os.getenv("FB_DATABASE", r"C:\TimeGuardian\db\TG.FDB")
FB_USER = os.getenv("FB_USER", "SYSDBA")
FB_PASSWORD = os.getenv("FB_PASSWORD", "masterkey")
FB_CHARSET = os.getenv("FB_CHARSET", "WIN1252")


# ---------------------------------------------------------------------------
# BIGINT epoch-ms <-> Python datetime helpers.
# ---------------------------------------------------------------------------

def ms_to_dt(ms: Any) -> Optional[datetime]:
    """Convert a BIGINT epoch-ms (or None) to a naive local datetime."""
    if ms is None:
        return None
    try:
        ms_int = int(ms)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(ms_int / 1000.0)


def dt_to_ms(dt: datetime) -> int:
    """Convert a naive local datetime to BIGINT epoch ms."""
    return int(dt.timestamp() * 1000)


# ---------------------------------------------------------------------------
# Schema discovery — cached for the process lifetime.
# ---------------------------------------------------------------------------

@dataclass
class Schema:
    # PUNCH
    punch_id: Optional[str] = None
    punch_emp: Optional[str] = None
    punch_loc_name: Optional[str] = None
    punch_loc_id: Optional[str] = None
    punch_type: Optional[str] = None
    punch_ts_col: Optional[str] = None
    punch_calc_col: Optional[str] = None
    punch_date: Optional[str] = None
    punch_time: Optional[str] = None
    punch_ts_is_epoch_ms: bool = False

    # EMPLOYEE
    emp_id: Optional[str] = None
    emp_fname: Optional[str] = None
    emp_lname: Optional[str] = None
    emp_badge: Optional[str] = None
    emp_active: Optional[str] = None

    # Raw column lists
    punch_cols: list = field(default_factory=list)
    employee_cols: list = field(default_factory=list)


FB_TYPE_SMALLINT = 7
FB_TYPE_INTEGER = 8
FB_TYPE_DATE = 12
FB_TYPE_TIME = 13
FB_TYPE_BIGINT = 16
FB_TYPE_TIMESTAMP = 35


_schema_cache: Optional[Schema] = None


def _first_present(candidates, available):
    for c in candidates:
        if c in available:
            return c
    return None


def _discover_schema(con):
    cur = con.cursor()

    def cols_for(table):
        cur.execute(
            "SELECT TRIM(rf.RDB$FIELD_NAME), f.RDB$FIELD_TYPE "
            "FROM RDB$RELATION_FIELDS rf "
            "JOIN RDB$FIELDS f ON f.RDB$FIELD_NAME = rf.RDB$FIELD_SOURCE "
            "WHERE rf.RDB$RELATION_NAME = ? "
            "ORDER BY rf.RDB$FIELD_POSITION",
            (table,),
        )
        return [(row[0], int(row[1])) for row in cur.fetchall()]

    punch_cols = cols_for("PUNCH")
    emp_cols = cols_for("EMPLOYEE")

    if not punch_cols:
        raise RuntimeError("PUNCH table not found in TG.FDB")
    if not emp_cols:
        raise RuntimeError("EMPLOYEE table not found in TG.FDB")

    punch_names = {n for n, _ in punch_cols}
    punch_types = dict(punch_cols)
    emp_names = {n for n, _ in emp_cols}

    s = Schema(
        punch_id=_first_present(["PCHID", "PUNCHID", "ID", "PUNCH_ID"], punch_names),
        punch_emp=_first_present(["EMPID", "EMP_ID", "EMPLOYEEID"], punch_names),
        punch_loc_name=_first_present(["LOCATIONNAME", "LOC_NAME"], punch_names),
        punch_loc_id=_first_present(["LOCID", "LOC_ID", "LOCATIONID"], punch_names),
        punch_type=_first_present(
            ["PCHTYPE", "PUNCHTYPE", "PUNCH_TYPE", "INOUT", "IO", "DIRECTION", "TYPE"],
            punch_names,
        ),
        punch_ts_col=_first_present(
            ["PCHACTUALDATE", "PCHROUNDDATE",
             "PUNCHTIMESTAMP", "PUNCH_TIMESTAMP", "PUNCHDATETIME", "PUNCHTS", "TSTAMP"],
            punch_names,
        ),
        punch_calc_col=_first_present(["PCHCALCDATE", "PUNCHCALCDATE"], punch_names),
        punch_date=_first_present(["PUNCHDATE", "PUNCH_DATE", "PDATE"], punch_names),
        punch_time=_first_present(["PUNCHTIME", "PUNCH_TIME", "PTIME"], punch_names),
        emp_id=_first_present(["EMPID", "EMP_ID", "ID", "EMPLOYEEID"], emp_names),
        emp_fname=_first_present(
            ["EMPFIRSTNAME", "EMPFNAME", "EMP_FNAME", "FIRSTNAME", "FIRST_NAME", "FNAME"],
            emp_names,
        ),
        emp_lname=_first_present(
            ["EMPLASTNAME", "EMPLNAME", "EMP_LNAME", "LASTNAME", "LAST_NAME", "LNAME"],
            emp_names,
        ),
        emp_badge=_first_present(
            ["EMPBADGENUMBER", "EMPBADGE", "EMPNUMBER",
             "EMPNUM", "BADGE", "BADGENUM", "NUMBER"],
            emp_names,
        ),
        emp_active=_first_present(["EMPACTIVEFLAG", "ACTIVEFLAG", "ACTIVE"], emp_names),
        punch_cols=punch_cols,
        employee_cols=emp_cols,
    )

    if s.punch_ts_col:
        ts_type = punch_types.get(s.punch_ts_col)
        s.punch_ts_is_epoch_ms = ts_type in (FB_TYPE_BIGINT, FB_TYPE_INTEGER)

    log.info("Schema resolved. punch_ts=%s (epoch_ms=%s), punch_emp=%s, punch_type=%s, "
             "emp_fname=%s, emp_lname=%s, emp_badge=%s",
             s.punch_ts_col, s.punch_ts_is_epoch_ms, s.punch_emp, s.punch_type,
             s.emp_fname, s.emp_lname, s.emp_badge)
    return s


@contextmanager
def connection():
    con = fdb.connect(
        host=FB_HOST,
        port=FB_PORT,
        database=FB_DATABASE,
        user=FB_USER,
        password=FB_PASSWORD,
        charset=FB_CHARSET,
    )
    try:
        yield con
    finally:
        try:
            con.close()
        except Exception:
            log.exception("error closing Firebird connection")


def get_schema(force_refresh=False):
    global _schema_cache
    if _schema_cache is not None and not force_refresh:
        return _schema_cache
    with connection() as con:
        _schema_cache = _discover_schema(con)
    return _schema_cache


# ---------------------------------------------------------------------------
# Public read-only queries
# ---------------------------------------------------------------------------

def last_punch_at():
    """Return the timestamp of the most recent punch, or None if empty.

    Cheap single-row read: ORDER BY the timestamp column DESC, FETCH FIRST 1.
    Firebird will use an index on that column if one exists; otherwise it's
    still a fast scan for any reasonable TG dataset size.
    """
    s = get_schema()
    if not s.punch_ts_col:
        return None
    col = s.punch_ts_col
    sql = f"SELECT FIRST 1 {col} FROM PUNCH ORDER BY {col} DESC"
    try:
        with connection() as con:
            cur = con.cursor()
            cur.execute(sql)
            row = cur.fetchone()
    except Exception:
        log.exception("last_punch_at query failed")
        return None
    if not row or row[0] is None:
        return None
    raw = row[0]
    if s.punch_ts_is_epoch_ms:
        return ms_to_dt(raw)
    if isinstance(raw, datetime):
        return raw
    return None


def ping():
    info = {"ok": False}
    try:
        with connection() as con:
            cur = con.cursor()
            cur.execute("SELECT CURRENT_TIMESTAMP FROM RDB$DATABASE")
            (ts,) = cur.fetchone()
            info["server_time"] = ts.isoformat() if hasattr(ts, "isoformat") else str(ts)
            info["ods"] = getattr(con, "ods", None)
            info["ok"] = True
    except Exception as e:
        info["error"] = f"{type(e).__name__}: {e}"
    return info


def list_employees():
    s = get_schema()
    if not s.emp_id:
        log.error("EMPLOYEE table has no recognizable id column")
        return []

    select_cols = [s.emp_id]
    if s.emp_fname:  select_cols.append(s.emp_fname)
    if s.emp_lname:  select_cols.append(s.emp_lname)
    if s.emp_badge:  select_cols.append(s.emp_badge)
    if s.emp_active: select_cols.append(s.emp_active)

    order_by = []
    if s.emp_lname: order_by.append(s.emp_lname)
    if s.emp_fname: order_by.append(s.emp_fname)
    order_clause = f" ORDER BY {', '.join(order_by)}" if order_by else ""

    sql = f"SELECT {', '.join(select_cols)} FROM EMPLOYEE{order_clause}"

    rows = []
    with connection() as con:
        cur = con.cursor()
        cur.execute(sql)
        for r in cur.fetchall():
            d = dict(zip(select_cols, r))
            rows.append({
                "emp_id":  d.get(s.emp_id),
                "fname":   (d.get(s.emp_fname) or "").strip() if s.emp_fname else "",
                "lname":   (d.get(s.emp_lname) or "").strip() if s.emp_lname else "",
                "badge":   (str(d.get(s.emp_badge)).strip() if s.emp_badge and d.get(s.emp_badge) is not None else ""),
                "active":  d.get(s.emp_active) if s.emp_active else None,
            })
    return rows


def _build_ts_filter(s, start_dt, end_dt):
    if not s.punch_ts_col:
        raise RuntimeError("PUNCH table has no recognizable timestamp column")
    col = f"P.{s.punch_ts_col}"
    if s.punch_ts_is_epoch_ms:
        return f"{col} >= ? AND {col} < ?", [dt_to_ms(start_dt), dt_to_ms(end_dt)]
    if s.punch_date and s.punch_time:
        expr = f"CAST(P.{s.punch_date} || ' ' || P.{s.punch_time} AS TIMESTAMP)"
        return f"{expr} >= ? AND {expr} < ?", [start_dt, end_dt]
    return f"{col} >= ? AND {col} < ?", [start_dt, end_dt]


def fetch_punches(start_dt, end_dt, emp_id=None):
    s = get_schema()
    if not s.punch_emp:
        log.error("PUNCH table has no recognizable employee column")
        return []

    cols = [f"P.{s.punch_ts_col} AS PTS",
            f"P.{s.punch_emp} AS PEMP"]
    if s.punch_id:        cols.append(f"P.{s.punch_id} AS PID")
    if s.punch_type:      cols.append(f"P.{s.punch_type} AS PTYPE")
    if s.punch_loc_name:  cols.append(f"P.{s.punch_loc_name} AS PLOCNAME")
    if s.punch_loc_id:    cols.append(f"P.{s.punch_loc_id} AS PLOCID")
    if s.punch_calc_col:  cols.append(f"P.{s.punch_calc_col} AS PCALC")
    if s.emp_fname:       cols.append(f"E.{s.emp_fname} AS EFNAME")
    if s.emp_lname:       cols.append(f"E.{s.emp_lname} AS ELNAME")
    if s.emp_badge:       cols.append(f"E.{s.emp_badge} AS EBADGE")

    join = ""
    if s.emp_id:
        join = f" LEFT JOIN EMPLOYEE E ON E.{s.emp_id} = P.{s.punch_emp}"

    where_sql, params = _build_ts_filter(s, start_dt, end_dt)
    if emp_id is not None:
        where_sql += f" AND P.{s.punch_emp} = ?"
        params.append(emp_id)

    sql = (
        f"SELECT {', '.join(cols)} FROM PUNCH P{join} "
        f"WHERE {where_sql} "
        f"ORDER BY P.{s.punch_ts_col} ASC"
    )

    out = []
    with connection() as con:
        cur = con.cursor()
        cur.execute(sql, params)
        rows = cur.fetchall()
        col_names = [d[0] for d in cur.description]

    for r in rows:
        d = dict(zip(col_names, r))
        raw_ts = d.get("PTS")
        ts = ms_to_dt(raw_ts) if s.punch_ts_is_epoch_ms else (raw_ts if isinstance(raw_ts, datetime) else None)
        raw_calc = d.get("PCALC")
        calc_ts = ms_to_dt(raw_calc) if s.punch_ts_is_epoch_ms else (raw_calc if isinstance(raw_calc, datetime) else None)
        out.append({
            "punch_id":   int(d["PID"]) if d.get("PID") is not None else None,
            "emp_id":     int(d["PEMP"]) if d.get("PEMP") is not None else None,
            "ts":         ts,
            "calc_ts":    calc_ts,
            "ptype_raw":  d.get("PTYPE"),
            "loc_id":     d.get("PLOCID"),
            "loc_name":   (d.get("PLOCNAME") or "").strip() if d.get("PLOCNAME") else "",
            "fname":      (d.get("EFNAME") or "").strip() if d.get("EFNAME") else "",
            "lname":      (d.get("ELNAME") or "").strip() if d.get("ELNAME") else "",
            "badge":      (str(d.get("EBADGE")).strip() if d.get("EBADGE") is not None else ""),
        })
    return out


# ---------------------------------------------------------------------------
# IN/OUT pairing
# ---------------------------------------------------------------------------

def _classify_punch_type(raw):
    """Best-effort PUNCHTYPE -> 'IN' / 'OUT' / None.

    In TG, PCHTYPE is always 0 — every row classifies as 'IN' here, and
    pair_punches falls back to chronological alternation as a result.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        return "OUT" if raw else "IN"
    try:
        n = int(raw)
        if n == 0: return "IN"
        if n == 1: return "OUT"
        return None
    except (TypeError, ValueError):
        pass
    sv = str(raw).strip().upper()
    if sv in ("I", "IN"):  return "IN"
    if sv in ("O", "OUT"): return "OUT"
    return None


def pair_punches(rows):
    """Pair IN/OUT punches per employee per work-day.

    Day bucket: prefer PCHCALCDATE (TG's own work-day assignment, which
    handles overnight shifts). Fall back to date(ts).

    Pairing strategy: use PUNCHTYPE only if at least one row classifies as
    'OUT'. In TG every PCHTYPE is 0, so chronological alternation is what
    actually drives pairing.
    """
    groups = {}
    for r in rows:
        if r.get("ts") is None:
            continue
        bucket_dt = r.get("calc_ts") or r["ts"]
        d = bucket_dt.date() if hasattr(bucket_dt, "date") else bucket_dt
        groups.setdefault((r["emp_id"], d), []).append(r)

    paired = []
    for (emp_id, d), grp in groups.items():
        grp.sort(key=lambda x: x["ts"])
        types = [_classify_punch_type(r.get("ptype_raw")) for r in grp]
        use_type = any(t == "OUT" for t in types)

        sample = grp[0]
        common = {
            "emp_id":   emp_id,
            "fname":    sample.get("fname", ""),
            "lname":    sample.get("lname", ""),
            "badge":    sample.get("badge", ""),
            "loc_name": sample.get("loc_name", ""),
            "date":     d,
        }

        if use_type:
            open_in = None
            for r, t in zip(grp, types):
                if t == "IN":
                    if open_in is not None:
                        paired.append({**common, "in_ts": open_in["ts"], "out_ts": None,
                                       "hours": None, "status": "open"})
                    open_in = r
                else:
                    if open_in is None:
                        paired.append({**common, "in_ts": None, "out_ts": r["ts"],
                                       "hours": None, "status": "orphan_out"})
                    else:
                        hours = (r["ts"] - open_in["ts"]).total_seconds() / 3600.0
                        paired.append({**common, "in_ts": open_in["ts"], "out_ts": r["ts"],
                                       "hours": round(hours, 2), "status": "complete"})
                        open_in = None
            if open_in is not None:
                paired.append({**common, "in_ts": open_in["ts"], "out_ts": None,
                               "hours": None, "status": "open"})
        else:
            i = 0
            while i < len(grp):
                in_row = grp[i]
                out_row = grp[i + 1] if i + 1 < len(grp) else None
                if out_row is not None:
                    hours = (out_row["ts"] - in_row["ts"]).total_seconds() / 3600.0
                    paired.append({**common, "in_ts": in_row["ts"], "out_ts": out_row["ts"],
                                   "hours": round(hours, 2), "status": "complete"})
                    i += 2
                else:
                    paired.append({**common, "in_ts": in_row["ts"], "out_ts": None,
                                   "hours": None, "status": "open"})
                    i += 1

    paired.sort(
        key=lambda p: (p["date"], p.get("in_ts") or p.get("out_ts") or datetime.min),
        reverse=True,
    )
    return paired


# ---------------------------------------------------------------------------
# High-level helpers
# ---------------------------------------------------------------------------

def _day_bounds(d):
    start = datetime.combine(d, dtime.min)
    end = start + timedelta(days=1)
    return start, end


def punches_for_day(d, emp_id=None):
    start, end = _day_bounds(d)
    return fetch_punches(start, end, emp_id=emp_id)


def punches_for_range(start_d, end_d, emp_id=None):
    start = datetime.combine(start_d, dtime.min)
    end = datetime.combine(end_d, dtime.min) + timedelta(days=1)
    return fetch_punches(start, end, emp_id=emp_id)


def shifts_for_day(d, emp_id=None):
    return pair_punches(punches_for_day(d, emp_id))


def shifts_for_range(start_d, end_d, emp_id=None):
    return pair_punches(punches_for_range(start_d, end_d, emp_id))


def currently_clocked_in(today=None):
    if today is None:
        today = date.today()
    return [s for s in shifts_for_day(today) if s["status"] == "open"]



def missed_punches_yesterday(today=None):
    if today is None:
        today = date.today()
    y = today - timedelta(days=1)
    return [s for s in shifts_for_day(y) if s["status"] in ("open", "orphan_out")]


def weekly_hours(start_d, end_d):
    shifts = shifts_for_range(start_d, end_d)
    totals = {}
    for sh in shifts:
        if sh["hours"] is None:
            continue
        emp = sh["emp_id"]
        bucket = totals.setdefault(emp, {
            "emp_id": emp,
            "fname":  sh["fname"],
            "lname":  sh["lname"],
            "badge":  sh["badge"],
            "hours":  0.0,
            "shifts": 0,
        })
        bucket["hours"] += sh["hours"]
        bucket["shifts"] += 1

    out = list(totals.values())
    for r in out:
        r["hours"] = round(r["hours"], 2)
    out.sort(key=lambda r: ((r["lname"] or "").lower(), (r["fname"] or "").lower()))
    return out
