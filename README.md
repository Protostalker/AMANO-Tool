# TimeGuardian Dashboard

A Dockerized, read-only web dashboard for the TimeGuardian (TG) punch-clock
system. It connects to the Firebird 2.5 database (`TG.FDB`) on the Windows
host that runs TG, polls every 60 seconds, and presents the punches through
a simple session-authenticated UI.

Supports multi-site deployments out of the box. Each office runs the same
container in either **SECONDARY** mode (its own dashboard, nothing else) or
**HQ** mode (also renders a site picker that aggregates other offices). HQ
talks to secondaries over HTTPS with per-site bearer tokens — Firebird stays
LAN-only at every site.

The TG application and its `AutoProcess` service are never modified. This
app is a passive read-only consumer.

---

## What the dashboard shows

- **Last punch in DB** — timestamp of the most recent punch in `PUNCH`.
  Lets you tell at a glance whether the clock + AutoProcess pipeline is alive.
- **Currently clocked in** — employees with an IN today and no matching OUT,
  with a live elapsed-time counter.
- **Today's punches** — paired into shifts (IN → OUT, hours worked).
- **Missed punches from yesterday** — open shifts the worker forgot to close.
- **Hours this week** — per-employee totals, Mon through today.
- **Filters** by date range and by employee, with a one-click CSV export of
  any filtered view.
- **Manual refresh** button that forces an immediate Firebird poll.
- **Audit log** of dashboard access events.

The page does NOT auto-refresh by design — the backend's in-memory cache
refreshes every 60 seconds, and a "Data as of" timestamp tells you how stale
the view is.

---

## Quick start — single site

### 1. Open the Firebird port on the Windows server

Run on the Windows server (e.g. `192.168.0.3`) as Administrator:

```cmd
netsh advfirewall firewall add rule name="Firebird TG Remote" protocol=TCP dir=in localport=3051 action=allow
```

### 2. Confirm Firebird binds on all interfaces

Open `C:\Program Files (x86)\Firebird\Firebird_2_5\firebird.conf`. Find
`RemoteBindAddress`:

- Commented out (`#RemoteBindAddress = ...`) or blank: fine.
- `RemoteBindAddress = 127.0.0.1`: change it to blank, then restart Firebird:
  ```cmd
  net stop FirebirdServerDefaultInstance
  net start FirebirdServerDefaultInstance
  ```

### 3. Confirm reachability from the Docker host

```bash
nc -zv 192.168.0.3 3051
```

If this fails, nothing else will work — fix the firewall / bind config
first.

### 4. Configure `.env`

```bash
cp .env.example .env
nano .env
```

Generate two random secrets (one for `SECRET_KEY`, one for `API_TOKEN`):

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(64))"
```

Minimum fields to change before going live:

- `SECRET_KEY` — signs session cookies. Anything random and long.
- `API_TOKEN` — bearer token for HTTP API calls (used by HQ→secondary).
- `DASH_PASSWORD` — pick something non-default.
- `TZ` — must match the Windows server's timezone. PDT is `America/Los_Angeles`.

### 5. Bring it up

```bash
docker compose up -d --build
docker compose logs -f tg-dashboard
```

A healthy boot logs (in order):

```
tg.main:      starting up - MODE=SECONDARY SITE=hq (Headquarters) Firebird=192.168.0.3:3051 db=C:\TimeGuardian\db\TG.FDB
tg.db:        Schema resolved. punch_ts=PCHACTUALDATE (epoch_ms=True), punch_emp=EMPID, ...
tg.scheduler: scheduler started, polling every 60s
tg.scheduler: poll ok in 0.XXs — N shifts today, N currently in, N missed yesterday, last punch ...
```

Open `http://<docker-host-ip>:8080` and log in. After login you'll land on
`/dashboard` (SECONDARY) or `/hq` (HQ).

### 6. Verify schema discovery

Visit `http://<host>:8080/api/schema` once. You should see
`"punch_ts_col": "PCHACTUALDATE"`, `"punch_ts_is_epoch_ms": true`, and the
EMP* / PCH* fields all filled in. Any `null` means the discovery didn't find
that column — extend the candidate lists in `db.py::_discover_schema`.

---

## Verified TG schema (FB 2.5, ODS 11.2)

`db.py` is built against the real TG schema. Two non-obvious things it
handles automatically:

1. **Timestamps are BIGINT milliseconds-since-Unix-epoch (UTC)**, not native
   TIMESTAMP/DATE/TIME. `db.py` detects this from `RDB$FIELDS.RDB$FIELD_TYPE
   = 16` and converts via `ms_to_dt()` / `dt_to_ms()`.
2. **`PCHTYPE` is always 0 in TG** — it does NOT identify IN vs OUT. Shifts
   are paired chronologically (1st = IN, 2nd = OUT, ...). A PCHTYPE-based
   path is kept as a fallback for any TG installation where PCHTYPE actually
   varies.

Columns the dashboard reads:

| Table    | Column           | Used as                                       |
| -------- | ---------------- | --------------------------------------------- |
| PUNCH    | `PCHID`          | primary key                                   |
| PUNCH    | `EMPID`          | foreign key to EMPLOYEE                       |
| PUNCH    | `PCHACTUALDATE`  | actual punch instant, Unix ms (UTC)           |
| PUNCH    | `PCHCALCDATE`    | TG-assigned work-day bucket, Unix ms (UTC)    |
| PUNCH    | `LOCATIONNAME`   | denormalized terminal name (no join needed)   |
| EMPLOYEE | `EMPID`          | primary key                                   |
| EMPLOYEE | `EMPFIRSTNAME`   | first name                                    |
| EMPLOYEE | `EMPLASTNAME`    | last name                                     |
| EMPLOYEE | `EMPBADGENUMBER` | badge swipe code                              |

Validation note: on the test DB used during development, the dashboard's
computed weekly total matched the TG-computed `HOURS.HRSHUNDREDTHS` to two
decimal places (2.49h vs 2.4833h). The chronological pairing logic
produces totals consistent with TG itself.

---

## Multi-site deployment

### How the pieces talk

```
                              Manager's browser
                                     |
                                     v
                        +------------------------+
                        |  HQ install (e.g. LA)  |  MODE=HQ
                        |    /hq                 |
                        |    /site/<name>        |
                        +-----+-----------+------+
                              |           |
            Bearer-token /api/* over HTTPS
                              |           |
                              v           v
              +------------------+ +------------------+
              | Phoenix install  | | Warehouse        |  MODE=SECONDARY
              |   /dashboard     | |   /dashboard     |
              |   /api/* (token) | |   /api/* (token) |
              +--------+---------+ +--------+---------+
                       |                    |
                       v                    v
                TG Firebird (LAN)    TG Firebird (LAN)
```

A user only ever talks to the HQ install. HQ talks to each secondary's
`/api/*`. Each secondary's Firebird stays on its office LAN — no Firebird
traffic ever leaves the building.

### Env vars per install

| Var                 | Required | Meaning                                                  |
| ------------------- | -------- | -------------------------------------------------------- |
| `MODE`              | yes      | `HQ` or `SECONDARY` (default SECONDARY)                  |
| `SITE_NAME`         | yes      | short canonical name of THIS site, e.g. `office-la`      |
| `SITE_DISPLAY_NAME` | yes      | human label                                              |
| `API_TOKEN`         | yes      | bearer token THIS install requires on its `/api/*`       |
| `SITES`             | HQ only  | JSON array listing all sites HQ should aggregate         |

Each install needs **its own distinct API_TOKEN**. Don't reuse a token
across sites — if one leaks, only that site is exposed.

### HQ's `SITES` env var (CRITICAL: single line)

`.env` parsers do NOT allow newlines inside values. The `SITES` JSON must
be on **one physical line**, starting at column 0, with no indentation.
Pretty-printed JSON across multiple lines will break parsing.

Include the HQ install itself as one of the entries, with
`"base_url":"http://localhost:8080"` and the same `API_TOKEN` you set for
HQ. The HQ install shows up on `/hq` like any other site.

One-line single-site format (HQ knows only about itself):

```
SITES=[{"name":"hq","display_name":"Headquarters","base_url":"http://localhost:8080","api_token":"YOUR-HQ-API-TOKEN"}]
```

Multi-site format (HQ knows about itself + a Phoenix branch):

```
SITES=[{"name":"hq","display_name":"Headquarters","base_url":"http://localhost:8080","api_token":"YOUR-HQ-API-TOKEN"},{"name":"phoenix","display_name":"Phoenix","base_url":"https://phx.example.com:8443","api_token":"PHOENIX-OWN-API-TOKEN"}]
```

Sanity-check after editing `.env`:

```bash
grep -n "^SITES=" /path/to/.env    # should print exactly one line
cat -A .env | grep -A1 SITES        # $ marks line ends — no breaks inside
```

### Routes by mode

| Path                      | SECONDARY | HQ      |
| ------------------------- | --------- | ------- |
| `/`                       | → /dashboard | → /hq |
| `/dashboard`              | local view | local view |
| `/api/*`                  | session OR bearer | session OR bearer |
| `/export.csv`             | session   | session |
| `/hq`                     | **404**   | site picker |
| `/site/{name}`            | **404**   | remote dashboard |
| `/site/{name}/api/*`      | **404**   | proxy to remote |
| `/site/{name}/export.csv` | **404**   | proxy to remote |

Anyone working from a SECONDARY office who tries `/hq` gets a 404 — that
install literally has no concept of "other sites."

### HTTPS is mandatory for multi-site

Bearer tokens in HTTP headers across the public internet are equivalent to
sending passwords in cleartext. **Each secondary must have TLS in front of
port 8080.** Caddy is the simplest option — one-line `Caddyfile`:

```
phx.example.com {
    reverse_proxy localhost:8080
}
```

Caddy auto-fetches a Let's Encrypt cert. Repeat per site. After that, flip
`secure=True` on the session cookie in `main.py`'s `/login` handler.

Defense-in-depth tip: lock each secondary's port 8080 to HQ's outbound IP
at the firewall, on top of HTTPS. That single rule does more for your
security posture than anything cryptographic — even a leaked token is
useless without coming from HQ's IP.

### Adding a secondary site later

1. On the new site's Docker host, follow the single-site quick start with
   `MODE=SECONDARY`, its own `SITE_NAME`, and its own fresh `API_TOKEN`.
2. Put HTTPS in front (Caddy + Let's Encrypt).
3. Confirm HQ can reach it: from the HQ box,
   `curl -H "Authorization: Bearer <site-token>" https://newsite.example.com:8443/api/state`
   should return a JSON state blob.
4. On HQ, edit `SITES` in `.env` to add the new entry alongside the HQ self
   entry. Keep it on one line.
5. `docker compose restart tg-dashboard` on HQ. The new site appears on
   `/hq`.

---

## Firebird MVCC — why we don't pool connections

Firebird's MVCC means a connection that never commits sees the snapshot it
opened with — it does NOT see new rows inserted by other clients (like TG's
AutoProcess). `db.py` opens and closes a fresh connection per query, via
the `connection()` context manager. Every query uses it. Do NOT switch to
a persistent pool without wiring in explicit commits.

---

## Architecture & file layout

```
[MTX-30F clock] → [AutoProcess service] → [Firebird TG.FDB @ 192.168.0.3:3051]
                                                    ↑
                                         read-only via fdb driver
                                                    |
                              +---------------------+---------------------+
                              |          Docker container                 |
                              |                                           |
                              |   scheduler.py (every 60s)                |
                              |        |                                  |
                              |        v                                  |
                              |   db.py (open/query/close, BIGINT→dt)     |
                              |        |                                  |
                              |        v                                  |
                              |   in-memory cache snapshot                |
                              |        |                                  |
                              |        v                                  |
                              |   main.py (FastAPI)                       |
                              |     - templates/ (Jinja2)                 |
                              |     - static/                             |
                              |     - /api/* + /export.csv                |
                              |   sites.py (HQ→secondary HTTP client)     |
                              |                                           |
                              +-----------------|-------------------------+
                                                v
                                          browser
```

### Files

```
.
├── docker-compose.yml       # service definition + env wiring
├── Dockerfile               # python:3.11-slim + Firebird client libs
├── requirements.txt         # FastAPI, fdb, apscheduler, httpx, ...
├── .env.example             # copy to .env and edit
├── .gitignore               # excludes .env, db/, *.fdb, data/
├── main.py                  # FastAPI routes
├── db.py                    # Firebird data layer (read-only)
├── scheduler.py             # APScheduler + in-memory cache
├── auth.py                  # session cookies + bearer-token auth
├── audit.py                 # access log → ./data/audit.log
├── sites.py                 # multi-site config + RemoteSite client
├── templates/
│   ├── login.html
│   ├── dashboard.html       # also used for /site/{name} remote view
│   └── hq_index.html        # HQ portal site picker
└── static/
    └── style.css
```

---

## Troubleshooting

**`failed to read .env: line N: unexpected character "{" in variable name`**
The `SITES=` value has a newline inside the JSON, or there's leading
whitespace before `SITES=`. Collapse it to a single line starting at
column 0.

**HQ portal shows "unreachable / ReadTimeout" for the local site**
You're running an older build that pre-dates the self-call deadlock fix.
Rebuild: `docker compose up -d --build`.

**`last_poll_ok = error` in `/healthz`**
Firewall or `RemoteBindAddress`. See pre-flight steps. From inside the
container:
`docker compose exec tg-dashboard nc -zv 192.168.0.3 3051`

**Cache never updates with new punches**
MVCC. Confirm `db.py::connection()` still opens/closes per call. If you
changed it to reuse a connection, revert.

**Punch times look wrong by exactly N hours**
`TZ` env var doesn't match the Windows server's timezone. Firebird stores
BIGINT timestamps as UTC ms; the dashboard converts to local for display.

**`/api/schema` shows `null` for a critical field**
Add the real column name to the candidate list in
`db.py::_discover_schema`. Restart the container.

---

## Security notes

- The session cookie is signed (HMAC via `itsdangerous`) but transmitted
  cleartext over plain HTTP. For anything beyond localhost dev, put HTTPS
  in front and flip `secure=True` on the session cookie in `/login`.
- Default credentials in `.env.example` (`admin` / `changeme`) are
  placeholders. The app starts with them; change them.
- The Firebird user is `SYSDBA` (full DB privileges). This app issues
  only `SELECT` queries — no INSERT/UPDATE/DELETE anywhere in `db.py`.
  If you want defense-in-depth at the DB level, create a read-only
  Firebird user and use that in `.env`.
- API bearer tokens are a single secret per site. If one leaks, anyone
  with it can call that site's `/api/*`. Mitigations: rotate tokens
  periodically, restrict secondary port 8080 to HQ's IP at the firewall,
  never commit `.env` to git.

---

## Preparing for GitHub

Before pushing this repo to GitHub for the first time, scrub anything
that shouldn't be public:

```bash
# Delete any database snapshots you used during development
rm -rf db/                                  # includes TG.FDB, TG_Backup.FDB

# Delete the runtime audit log (it has IP addresses and usernames)
rm -rf data/

# Confirm .env exists only as the template, not the real one
ls -la .env                                 # if present, this will be ignored by .gitignore — verify before pushing
ls -la .env.example                         # this is the template, OK to commit
```

Sanity check before the first commit:

```bash
git init
git status                                  # should NOT list .env, db/, data/, *.fdb, *.log
git add .
git commit -m "Initial commit"
```

If `git status` shows anything sensitive, stop and fix `.gitignore` before
committing.

After the first push, treat token rotation as routine: re-generate
`SECRET_KEY`, `API_TOKEN`, and `DASH_PASSWORD` on each install with fresh
values from `python3 -c "import secrets; print(secrets.token_urlsafe(64))"`,
update each site's `.env`, restart containers.

---

## What this app deliberately does NOT do

- Modify the TG database in any way.
- Manage employees, schedules, pay rates, or holiday calendars (use the TG
  client for that).
- Push notifications, email digests, or alerts.
- Multi-user auth — it's a single admin account per install.

That keeps the surface area small and the failure modes obvious. Adding
any of those things means widening the SQL footprint or wiring in external
services; both should be a conscious decision.
