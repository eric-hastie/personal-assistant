"""Pull Oura Ring data into data/oura.sqlite. Incremental + safe to run repeatedly.

Runs headless (no browser) using the refresh token saved by ingest/oura_auth.py.
Oura rotates the refresh token on every use, so we persist the new one each time.

On each run, for every dated endpoint we re-pull the last LOOKBACK days (to catch data
Oura backfills or edits after the fact) up through today, and upsert — so re-runs are cheap
and never duplicate. First run with no prior data walks all the way back to HISTORY_START.

Wire into update.sh to keep the archive fresh; or run by hand:
    venv/bin/python ingest/sync_oura.py
"""
import os
import json
import time
import sqlite3
import datetime
import urllib.parse
import urllib.request
import urllib.error

HERE = os.path.dirname(__file__)
TOKEN_PATH = os.path.join(HERE, "..", "config", "oura_token.json")
DB_PATH = os.path.join(HERE, "..", "data", "oura.sqlite")

TOKEN_URL = "https://moi.ouraring.com/oauth/v2/ext/oauth-token"  # new-portal OAuth backend
BASE = "https://api.ouraring.com/v2/usercollection"              # data API stays on api.ouraring.com

HISTORY_START = "2019-01-01"   # earliest date to backfill on a cold start
LOOKBACK_DAYS = 14             # re-pull recent days each run to absorb late/edited data
HR_LOOKBACK_DAYS = 7           # heart rate is high-volume; re-pull a shorter window

# Daily summary endpoints — one record per day, all share the (day, kind) table.
DAILY_ENDPOINTS = [
    "daily_sleep", "daily_readiness", "daily_activity",
    "daily_spo2", "daily_stress", "daily_resilience",
    "daily_cardiovascular_age",
]
# Event endpoints — id-keyed rows (workouts, sessions, tags).
EVENT_ENDPOINTS = ["workout", "session", "enhanced_tag"]


# ------------------------------------------------------------------ auth

def _load_token():
    with open(TOKEN_PATH) as f:
        return json.load(f)


def _save_token(store):
    with open(TOKEN_PATH, "w") as f:
        json.dump(store, f, indent=2)
    os.chmod(TOKEN_PATH, 0o600)


def _post_form(url, data, basic=None):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    if basic:
        import base64
        cred = base64.b64encode(f"{basic[0]}:{basic[1]}".encode()).decode()
        req.add_header("Authorization", f"Basic {cred}")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def _refresh(store):
    """Refresh the access token, trying body creds then HTTP Basic (whichever the endpoint wants)."""
    cid, secret = store["client_id"], store["client_secret"]
    base = {"grant_type": "refresh_token", "refresh_token": store["refresh_token"]}
    for payload, basic in (({**base, "client_id": cid, "client_secret": secret}, None),
                           ({**base, "client_id": cid}, (cid, secret))):
        try:
            return _post_form(TOKEN_URL, payload, basic=basic)
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}: {e.read().decode(errors='replace')}"
    raise RuntimeError("token refresh failed: " + last + "\nRe-run ingest/oura_auth.py to re-authorize.")


def get_access_token():
    """Return a valid access token, refreshing (and rotating) if needed."""
    store = _load_token()
    if store.get("access_token") and time.time() < store.get("expires_at", 0) - 120:
        return store["access_token"]
    tok = _refresh(store)
    store["access_token"] = tok["access_token"]
    store["expires_at"] = int(time.time()) + int(tok.get("expires_in", 0))
    if tok.get("refresh_token"):          # Oura rotates it — keep the new one or we're locked out
        store["refresh_token"] = tok["refresh_token"]
    _save_token(store)
    return store["access_token"]


# ------------------------------------------------------------------ http

def _get(path, token, params):
    """GET a page from an Oura endpoint. Returns the parsed JSON dict."""
    url = f"{BASE}/{path}?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Bearer {token}")
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:      # rate limited / transient
                time.sleep(2 * (attempt + 1))
                continue
            raise
    raise RuntimeError(f"repeated failures fetching {path}")


def fetch_range(path, token, params):
    """Fetch every page of a date/datetime range, following next_token. Yields records."""
    p = dict(params)
    while True:
        page = _get(path, token, p)
        for rec in page.get("data", []):
            yield rec
        nxt = page.get("next_token")
        if not nxt:
            break
        p["next_token"] = nxt


# ------------------------------------------------------------------ db

def init_db(con):
    con.executescript("""
    CREATE TABLE IF NOT EXISTS daily (
        day TEXT, kind TEXT, score INTEGER, data TEXT,
        PRIMARY KEY (day, kind)
    );
    CREATE TABLE IF NOT EXISTS sleep (
        id TEXT PRIMARY KEY, day TEXT, type TEXT,
        bedtime_start TEXT, bedtime_end TEXT,
        total_sleep_sec INTEGER, rem_sec INTEGER, deep_sec INTEGER,
        light_sec INTEGER, awake_sec INTEGER, efficiency INTEGER,
        avg_hr REAL, lowest_hr REAL, avg_hrv REAL, resp_rate REAL,
        data TEXT
    );
    CREATE INDEX IF NOT EXISTS sleep_day ON sleep(day);
    CREATE TABLE IF NOT EXISTS heartrate (
        ts TEXT PRIMARY KEY, bpm INTEGER, source TEXT
    );
    CREATE TABLE IF NOT EXISTS event (
        id TEXT PRIMARY KEY, kind TEXT, day TEXT, start TEXT, label TEXT, data TEXT
    );
    CREATE INDEX IF NOT EXISTS event_day ON event(kind, day);
    CREATE TABLE IF NOT EXISTS misc (
        kind TEXT PRIMARY KEY, data TEXT
    );
    CREATE TABLE IF NOT EXISTS sync_state (
        kind TEXT PRIMARY KEY, last_day TEXT
    );
    """)
    con.commit()


def _start_day(con, kind, lookback):
    row = con.execute("SELECT last_day FROM sync_state WHERE kind=?", (kind,)).fetchone()
    if not row:
        return HISTORY_START
    last = datetime.date.fromisoformat(row[0])
    start = last - datetime.timedelta(days=lookback)
    return start.isoformat()


def _mark(con, kind, day):
    con.execute(
        "INSERT INTO sync_state(kind,last_day) VALUES(?,?) "
        "ON CONFLICT(kind) DO UPDATE SET last_day=excluded.last_day",
        (kind, day),
    )


# ------------------------------------------------------------------ sync

def _skip(con, kind, e):
    """Log an endpoint we couldn't fetch (usually a scope the token wasn't granted) and move on."""
    con.rollback()
    hint = " — token lacks the scope for this metric" if e.code in (401, 403) else ""
    print(f"  {kind}: skipped (HTTP {e.code}{hint})")


def sync_daily(con, token, today):
    for kind in DAILY_ENDPOINTS:
        start = _start_day(con, kind, LOOKBACK_DAYS)
        try:
            n = 0
            for rec in fetch_range(kind, token, {"start_date": start, "end_date": today}):
                day = rec.get("day")
                con.execute(
                    "INSERT INTO daily(day,kind,score,data) VALUES(?,?,?,?) "
                    "ON CONFLICT(day,kind) DO UPDATE SET score=excluded.score, data=excluded.data",
                    (day, kind, rec.get("score"), json.dumps(rec)),
                )
                n += 1
            _mark(con, kind, today)
            con.commit()
            print(f"  {kind}: {n} records")
        except urllib.error.HTTPError as e:
            _skip(con, kind, e)


def sync_sleep(con, token, today):
    start = _start_day(con, "sleep", LOOKBACK_DAYS)
    try:
        n = 0
        for rec in fetch_range("sleep", token, {"start_date": start, "end_date": today}):
            con.execute(
                """INSERT INTO sleep(id,day,type,bedtime_start,bedtime_end,total_sleep_sec,
                     rem_sec,deep_sec,light_sec,awake_sec,efficiency,avg_hr,lowest_hr,
                     avg_hrv,resp_rate,data)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                     day=excluded.day, type=excluded.type,
                     bedtime_start=excluded.bedtime_start, bedtime_end=excluded.bedtime_end,
                     total_sleep_sec=excluded.total_sleep_sec, rem_sec=excluded.rem_sec,
                     deep_sec=excluded.deep_sec, light_sec=excluded.light_sec,
                     awake_sec=excluded.awake_sec, efficiency=excluded.efficiency,
                     avg_hr=excluded.avg_hr, lowest_hr=excluded.lowest_hr,
                     avg_hrv=excluded.avg_hrv, resp_rate=excluded.resp_rate, data=excluded.data""",
                (
                    rec.get("id"), rec.get("day"), rec.get("type"),
                    rec.get("bedtime_start"), rec.get("bedtime_end"),
                    rec.get("total_sleep_duration"), rec.get("rem_sleep_duration"),
                    rec.get("deep_sleep_duration"), rec.get("light_sleep_duration"),
                    rec.get("awake_time"), rec.get("efficiency"),
                    rec.get("average_heart_rate"), rec.get("lowest_heart_rate"),
                    rec.get("average_hrv"), rec.get("average_breath"),
                    json.dumps(rec),
                ),
            )
            n += 1
        _mark(con, "sleep", today)
        con.commit()
        print(f"  sleep (detailed): {n} periods")
    except urllib.error.HTTPError as e:
        _skip(con, "sleep", e)


def sync_events(con, token, today):
    for kind in EVENT_ENDPOINTS:
        start = _start_day(con, kind, LOOKBACK_DAYS)
        try:
            n = 0
            for rec in fetch_range(kind, token, {"start_date": start, "end_date": today}):
                day = rec.get("day")
                start_ts = rec.get("start_datetime") or rec.get("timestamp") or rec.get("start_day")
                label = rec.get("activity") or rec.get("tag_type_code") or rec.get("comment") or ""
                con.execute(
                    "INSERT INTO event(id,kind,day,start,label,data) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET day=excluded.day, start=excluded.start, "
                    "label=excluded.label, data=excluded.data",
                    (rec.get("id"), kind, day, start_ts, str(label), json.dumps(rec)),
                )
                n += 1
            _mark(con, kind, today)
            con.commit()
            print(f"  {kind}: {n} records")
        except urllib.error.HTTPError as e:
            _skip(con, kind, e)


def sync_heartrate(con, token, today):
    # Oura caps each heart-rate request at 30 days, so walk the range in 28-day windows.
    row = con.execute("SELECT last_day FROM sync_state WHERE kind='heartrate'").fetchone()
    if row:
        start_day = (datetime.date.fromisoformat(row[0])
                     - datetime.timedelta(days=HR_LOOKBACK_DAYS))
    else:
        # cold start: begin where real data actually exists (earliest day we've seen), not 2019
        floor = con.execute("SELECT min(day) FROM daily").fetchone()[0] or HISTORY_START
        start_day = datetime.date.fromisoformat(floor)
    end_day = datetime.date.fromisoformat(today)

    try:
        n = 0
        win_start = start_day
        while win_start <= end_day:
            win_end = min(win_start + datetime.timedelta(days=28), end_day)
            params = {
                "start_datetime": win_start.isoformat() + "T00:00:00+00:00",
                "end_datetime": win_end.isoformat() + "T23:59:59+00:00",
            }
            for rec in fetch_range("heartrate", token, params):
                con.execute(
                    "INSERT INTO heartrate(ts,bpm,source) VALUES(?,?,?) "
                    "ON CONFLICT(ts) DO UPDATE SET bpm=excluded.bpm, source=excluded.source",
                    (rec.get("timestamp"), rec.get("bpm"), rec.get("source")),
                )
                n += 1
            con.commit()          # commit each window so a late failure keeps earlier progress
            win_start = win_end + datetime.timedelta(days=1)
        _mark(con, "heartrate", today)
        con.commit()
        print(f"  heartrate: {n} samples")
    except urllib.error.HTTPError as e:
        _skip(con, "heartrate", e)


def sync_misc(con, token):
    for kind in ("personal_info", "vO2_max"):
        try:
            data = _get(kind, token, {})
        except urllib.error.HTTPError as e:
            print(f"  {kind}: skipped ({e.code})")
            continue
        con.execute(
            "INSERT INTO misc(kind,data) VALUES(?,?) "
            "ON CONFLICT(kind) DO UPDATE SET data=excluded.data",
            (kind, json.dumps(data)),
        )
    con.commit()


def main():
    if not os.path.exists(TOKEN_PATH):
        raise SystemExit(
            "No Oura credentials yet. Run first:  venv/bin/python ingest/oura_auth.py"
        )
    token = get_access_token()
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    con = sqlite3.connect(DB_PATH)
    init_db(con)
    print(f"Oura sync -> {os.path.relpath(DB_PATH)} (through {today})")
    sync_daily(con, token, today)
    sync_sleep(con, token, today)
    sync_events(con, token, today)
    sync_heartrate(con, token, today)
    sync_misc(con, token)
    con.close()
    print("Oura sync done.")


if __name__ == "__main__":
    main()
