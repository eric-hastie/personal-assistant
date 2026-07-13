"""Tool: aggregate statistics over Eric's text history — counts/rankings computed in SQL (cheap)."""
import os
import re
import sqlite3
import collections

DB = os.path.join(os.path.dirname(__file__), "..", "data", "all_texts.sqlite")

TOOL = {
    "name": "text_stats",
    "description": (
        "Aggregate statistics over Eric's complete text history, computed in the database — returns a SMALL "
        "summary, not raw messages, so it's very cheap. Use this (not search_texts) for any counting/ranking "
        "question: 'who did I text the most' (optionally in a given year), 'how many texts in 2015', 'my texting "
        "volume by year or by month', 'how many times have I texted X'. Contact ranking is alias-aware (unifies "
        "the same person across renamed threads / one phone number)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "metric": {
                "type": "string",
                "enum": ["top_contacts", "volume_by_year", "volume_by_month", "contact_total"],
                "description": "top_contacts = people ranked by message count; volume_by_year / volume_by_month = counts over time; contact_total = total messages with one person.",
            },
            "year": {"type": "integer", "description": "Optional: restrict to a year (e.g. 2015). For volume_by_month, limits to that year."},
            "contact": {"type": "string", "description": "For contact_total: the person's name (alias-aware)."},
            "after": {"type": "string", "description": "Optional ISO lower bound YYYY-MM-DD."},
            "before": {"type": "string", "description": "Optional ISO upper bound YYYY-MM-DD."},
            "limit": {"type": "integer", "description": "For top_contacts: how many to return (default 15)."},
        },
        "required": ["metric"],
    },
}


def _filters(args):
    wh, params = [], []
    if args.get("year"):
        wh.append("substr(date_iso,1,4)=?")
        params.append(str(int(args["year"])))
    if args.get("after"):
        wh.append("date_iso>=?")
        params.append(args["after"])
    if args.get("before"):
        wh.append("date_iso<=?")
        params.append(args["before"] + " 23:59:59")
    return wh, params


def _last10(a):
    d = re.sub(r"\D", "", a or "")
    return d[-10:] if len(d) >= 10 else (a or "")


def run(args):
    metric = args.get("metric", "top_contacts")
    wh, params = _filters(args)
    con = sqlite3.connect(DB)
    try:
        if metric == "volume_by_year":
            q = "select substr(date_iso,1,4) y, count(*) from messages"
            if wh:
                q += " where " + " and ".join(wh)
            q += " group by y order by y"
            return {"metric": metric, "by_year": {y: n for y, n in con.execute(q, params)}}

        if metric == "volume_by_month":
            q = "select substr(date_iso,1,7) m, count(*) from messages"
            if wh:
                q += " where " + " and ".join(wh)
            q += " group by m order by m"
            return {"metric": metric, "by_month": {m: n for m, n in con.execute(q, params)}}

        if metric == "contact_total":
            contact = (args.get("contact") or "").strip()
            if not contact:
                return {"error": "contact_total needs a 'contact' name"}
            raw = [a for (a,) in con.execute(
                "select distinct address from messages where contact like ? and address!=''",
                (f"%{contact}%",))]
            last10 = {_last10(a) for a in raw if len(re.sub(r"\D", "", a)) >= 10}
            cl, p = ["contact like ?"], [f"%{contact}%"]
            for n10 in last10:
                cl.append("address like ?")
                p.append(f"%{n10}")
            q = ("select count(*), sum(direction='sent'), sum(direction='received') "
                 "from messages where (" + " or ".join(cl) + ")")
            if wh:
                q += " and " + " and ".join(wh)
            tot, sent, recv = con.execute(q, p + params).fetchone()
            return {"metric": metric, "contact": contact, "total": tot, "sent": sent, "received": recv}

        # top_contacts — unify aliases/numbers
        limit = max(1, min(int(args.get("limit") or 15), 50))
        q = "select address, contact, count(*) from messages"
        if wh:
            q += " where " + " and ".join(wh)
        q += " group by address, contact"
        agg = collections.defaultdict(lambda: [0, collections.Counter()])
        for addr, contact, n in con.execute(q, params):
            key = _last10(addr) if addr else (contact or "?")
            agg[key][0] += n
            if contact and contact not in ("(Unknown)", ""):
                agg[key][1][contact] += n
        items = []
        for key, (total, names) in sorted(agg.items(), key=lambda kv: -kv[1][0])[:limit]:
            items.append({"name": names.most_common(1)[0][0] if names else key, "count": total})
        return {"metric": metric, "top_contacts": items,
                "filter": {k: args.get(k) for k in ("year", "after", "before") if args.get(k)}}
    finally:
        con.close()
