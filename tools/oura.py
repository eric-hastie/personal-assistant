"""Tool: Eric's Oura Ring health data — sleep, readiness, activity, heart rate, and more."""
import os
import json
import sqlite3
import datetime

HERE = os.path.dirname(__file__)
DB = os.path.join(HERE, "..", "data", "oura.sqlite")


TOOL = {
    "name": "oura",
    "description": (
        "Query Eric's Oura Ring health data (from his Oura Ring 4): nightly SLEEP (duration, "
        "REM/deep/light, efficiency, HRV, resting/avg heart rate, respiration), daily READINESS "
        "score, daily ACTIVITY (steps, calories, activity score), daily STRESS, SpO2, resilience, "
        "cardiovascular age, plus WORKOUTS, SESSIONS, tags, and optional high-resolution HEART RATE "
        "time series. Use for 'how did I sleep', 'my readiness this week', 'HRV trend', 'resting heart "
        "rate over time', 'how active was I', 'best/worst sleep', workouts, and any health/recovery "
        "question. Returns per-day summaries plus simple averages over the range so you can spot trends. "
        "Durations are returned in minutes. If the DB is empty, tell Eric the Oura sync hasn't run yet."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "start_date": {"type": "string", "description": "Range start, YYYY-MM-DD."},
            "end_date": {"type": "string", "description": "Range end (inclusive), YYYY-MM-DD. Defaults to today."},
            "metrics": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": ["sleep", "readiness", "activity", "stress", "spo2",
                             "resilience", "cardio_age", "workouts", "heartrate"],
                },
                "description": (
                    "Which metrics to return. Omit for the common set (sleep, readiness, activity). "
                    "Only include 'heartrate' when the question truly needs the raw high-resolution "
                    "series — it's large; a daily-resting-HR trend comes from 'sleep' instead."
                ),
            },
        },
        "required": ["start_date"],
    },
}

DAILY_KIND = {
    "readiness": "daily_readiness",
    "activity": "daily_activity",
    "stress": "daily_stress",
    "spo2": "daily_spo2",
    "resilience": "daily_resilience",
    "cardio_age": "daily_cardiovascular_age",
}


def _con():
    if not os.path.exists(DB):
        return None
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


def _mins(sec):
    return round(sec / 60) if sec is not None else None


def _avg(vals):
    vals = [v for v in vals if v is not None]
    return round(sum(vals) / len(vals), 1) if vals else None


def _sleep(con, start, end):
    rows = con.execute(
        "SELECT * FROM sleep WHERE day >= ? AND day <= ? AND type != 'deleted' ORDER BY day, bedtime_start",
        (start, end),
    ).fetchall()
    def _item(r):
        return {
            "day": r["day"],
            "type": r["type"],
            "in_bed": (r["bedtime_start"] or "")[11:16],
            "out_bed": (r["bedtime_end"] or "")[11:16],
            "sleep_min": _mins(r["total_sleep_sec"]),
            "rem_min": _mins(r["rem_sec"]),
            "deep_min": _mins(r["deep_sec"]),
            "light_min": _mins(r["light_sec"]),
            "awake_min": _mins(r["awake_sec"]),
            "efficiency": r["efficiency"],
            "avg_hr": r["avg_hr"],
            "resting_hr": r["lowest_hr"],
            "avg_hrv": r["avg_hrv"],
            "resp_rate": r["resp_rate"],
        }
    # Oura logs several sleep sessions per day. The "main" night = the longest non-nap session
    # that day (usually type 'long_sleep', but on fragmented nights it may be type 'sleep').
    # Everything else that day (naps, short fragments) goes to 'naps'.
    by_day = {}
    for r in rows:
        by_day.setdefault(r["day"], []).append(r)
    nights, naps = [], []
    for day in sorted(by_day):
        day_rows = by_day[day]
        main_candidates = [r for r in day_rows if r["type"] != "late_nap"]
        primary = max(main_candidates or day_rows,
                      key=lambda r: r["total_sleep_sec"] or 0)
        for r in day_rows:
            (nights if r is primary else naps).append(_item(r))
    # summary reflects MAIN nightly sleep only, so naps/fragments don't skew the averages
    summary = {
        "avg_sleep_min": _avg([n["sleep_min"] for n in nights]),
        "avg_efficiency": _avg([n["efficiency"] for n in nights]),
        "avg_resting_hr": _avg([n["resting_hr"] for n in nights]),
        "avg_hrv": _avg([n["avg_hrv"] for n in nights]),
        "main_sleep_nights": len(nights),
        "note": "summary/nights = main nightly sleep only; naps and short rests are in 'naps'.",
    }
    return {"summary": summary, "nights": nights, "naps": naps}


def _daily(con, start, end, kind):
    rows = con.execute(
        "SELECT day, score, data FROM daily WHERE kind=? AND day >= ? AND day <= ? ORDER BY day",
        (kind, start, end),
    ).fetchall()
    out = []
    for r in rows:
        d = json.loads(r["data"])
        item = {"day": r["day"], "score": r["score"]}
        # surface a few of the most useful contributor/aggregate fields when present
        for k in ("steps", "total_calories", "active_calories", "equivalent_walking_distance",
                  "average_hrv", "resting_time", "high_activity_time"):
            if k in d and d[k] is not None:
                item[k] = d[k]
        out.append(item)
    return {"avg_score": _avg([o["score"] for o in out]), "days": out}


def _workouts(con, start, end):
    rows = con.execute(
        "SELECT day, start, label, data FROM event WHERE kind IN ('workout','session') "
        "AND day >= ? AND day <= ? ORDER BY day",
        (start, end),
    ).fetchall()
    out = []
    for r in rows:
        d = json.loads(r["data"])
        out.append({
            "day": r["day"], "start": (r["start"] or "")[11:16], "activity": r["label"],
            "intensity": d.get("intensity"), "calories": d.get("calories"),
            "distance_m": d.get("distance"),
        })
    return out


def _heartrate(con, start, end):
    # cap the payload; the agent gets a downsampled view + daily min/mean/max
    rows = con.execute(
        "SELECT ts, bpm FROM heartrate WHERE ts >= ? AND ts <= ? ORDER BY ts",
        (start + "T00:00:00+00:00", end + "T23:59:59+00:00"),
    ).fetchall()
    by_day = {}
    for r in rows:
        day = r["ts"][:10]
        by_day.setdefault(day, []).append(r["bpm"])
    daily = [{"day": d, "min": min(v), "mean": round(sum(v) / len(v)), "max": max(v), "n": len(v)}
             for d, v in sorted(by_day.items())]
    return {"note": "daily min/mean/max of raw heart-rate samples", "daily": daily, "total_samples": len(rows)}


def run(args):
    con = _con()
    if con is None:
        return {"error": "Oura DB not found — the Oura sync hasn't run yet.",
                "fix": "Run ingest/oura_auth.py once, then ingest/sync_oura.py."}
    start = args["start_date"][:10]
    end = (args.get("end_date") or datetime.date.today().isoformat())[:10]
    metrics = args.get("metrics") or ["sleep", "readiness", "activity"]

    # empty-DB guard so the agent can say so plainly
    if con.execute("SELECT 1 FROM sleep LIMIT 1").fetchone() is None and \
       con.execute("SELECT 1 FROM daily LIMIT 1").fetchone() is None:
        con.close()
        return {"error": "Oura DB exists but has no data yet — the first sync may not have completed."}

    result = {"date_range": [start, end]}
    if "sleep" in metrics:
        result["sleep"] = _sleep(con, start, end)
    for m, kind in DAILY_KIND.items():
        if m in metrics:
            result[m] = _daily(con, start, end, kind)
    if "workouts" in metrics:
        result["workouts"] = _workouts(con, start, end)
    if "heartrate" in metrics:
        result["heartrate"] = _heartrate(con, start, end)
    con.close()
    return result
