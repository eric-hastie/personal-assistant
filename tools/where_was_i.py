"""Tool: where was Eric on a given date — from Google Timeline + geotagged photos."""
import os
import json
import sqlite3

HERE = os.path.dirname(__file__)
TIMELINE = os.path.join(HERE, "..", "data", "location-history.json")
PHOTOS = os.path.join(HERE, "..", "data", "photo_locations.sqlite")
TIMELINE_START = "2025-05-04"  # Google Timeline data begins here

_timeline = None


def _load_timeline():
    global _timeline
    if _timeline is None:
        with open(TIMELINE) as f:
            _timeline = json.load(f)
    return _timeline


def _geo(s):
    try:
        lat, lon = s.replace("geo:", "").split(",")
        return round(float(lat), 5), round(float(lon), 5)
    except Exception:
        return None


TOOL = {
    "name": "where_was_i",
    "description": (
        "Find where Eric was on a date (or short date range) from his Google Maps Timeline (continuous, "
        "precise location — May 2025 to present) and his geotagged photos (Oct 2017 to present). Use for "
        "'where was I on <date>', 'what city was I in', 'was I traveling', and trip/location questions. "
        "Returns places he visited as coordinates (lat,lon), movement/activities, and photo locations. "
        "IMPORTANT: coordinates are raw 'lat,lon' — interpret them into real place names (city/neighborhood) "
        "with your own geographic knowledge, and use the UTC offset in the timestamps as a region hint. "
        "Timeline starts 2025-05-04; before that only photo locations exist (and only on days he took "
        "geotagged photos)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "date": {"type": "string", "description": "Date to look up, YYYY-MM-DD."},
            "end_date": {"type": "string", "description": "Optional inclusive end of a range, YYYY-MM-DD."},
        },
        "required": ["date"],
    },
}


def run(args):
    start = args["date"][:10]
    end = (args.get("end_date") or start)[:10]

    visits, activities = [], []
    for seg in _load_timeline():
        st, et = seg.get("startTime", ""), seg.get("endTime", "")
        if not (start <= st[:10] <= end) and not (start <= et[:10] <= end):
            continue
        if "visit" in seg:
            tc = seg["visit"].get("topCandidate", {})
            g = _geo(tc.get("placeLocation", ""))
            if g:
                visits.append({"start": st[:16], "end": et[:16], "lat": g[0], "lon": g[1],
                               "kind": tc.get("semanticType", "")})
        elif "activity" in seg:
            a = seg["activity"]
            visits_from, visits_to = _geo(a.get("start", "")), _geo(a.get("end", ""))
            activities.append({"start": st[:16], "mode": a.get("topCandidate", {}).get("type", ""),
                               "km": round(float(a.get("distanceMeters", 0)) / 1000, 1),
                               "from": visits_from, "to": visits_to})

    photos = []
    if os.path.exists(PHOTOS):
        con = sqlite3.connect(PHOTOS)
        rows = con.execute(
            "select date, lat, lon from photos where date >= ? and date <= ? order by date",
            (start + " 00:00", end + " 23:59"),
        ).fetchall()
        con.close()
        seen = set()
        for dt, la, lo in rows:
            k = (round(la, 2), round(lo, 2))  # cluster nearby shots
            if k in seen:
                continue
            seen.add(k)
            photos.append({"time": dt, "lat": la, "lon": lo})

    has_timeline = end >= TIMELINE_START
    thin = (not has_timeline) or (not visits and len(photos) <= 2)
    result = {
        "date_range": [start, end],
        "timeline_visits": visits,
        "timeline_activities": activities[:20],
        "photo_locations": photos[:30],
        "note": None if has_timeline else (
            f"Timeline has no data before {TIMELINE_START}; these results are photo-only "
            "(only days Eric took geotagged photos)."
        ),
    }
    if thin:
        result["also_search_texts"] = (
            "Location data is sparse/absent for this date. ALSO use search_texts to look for location "
            "clues around this date — place names, 'just got to <place>', 'in <city>', 'heading to', "
            "'made it to', travel/check-in messages — and triangulate before answering."
        )
    return result
