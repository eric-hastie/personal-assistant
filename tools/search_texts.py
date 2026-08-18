"""Tool: search Eric's complete text-message history (SMS + iMessage + Google Voice)."""
import os
import re
import sqlite3

DB = os.path.join(os.path.dirname(__file__), "..", "data", "all_texts.sqlite")

TOOL = {
    "name": "search_texts",
    "description": (
        "Search Eric's complete personal text-message history: SMS, iMessage, and Google Voice — "
        "~500,000 messages from Feb 2011 to the present. Use this for ANY question about who he texted, "
        "what was said, when something was mentioned, or finding plans/events/people/places in his messages "
        "(e.g. 'when is Alex's show', 'what did Mom say about the trip', 'who did I text most in 2015'). "
        "Full-text keyword search over message bodies, with optional contact-name filter and date range."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Key terms to search for in message text. Multiple words are ANDed together. Keep it to essential keywords (e.g. 'Alex show'). OPTIONAL if 'contact' is given — omit it to just browse that contact's recent messages (useful for finding an address/phone or skimming a thread).",
            },
            "contact": {
                "type": "string",
                "description": "Optional: limit to a contact whose name contains this string (e.g. 'Alex', 'Mom', 'Jordan').",
            },
            "after": {"type": "string", "description": "Optional ISO date lower bound, YYYY-MM-DD."},
            "before": {"type": "string", "description": "Optional ISO date upper bound, YYYY-MM-DD."},
            "limit": {"type": "integer", "description": "Max messages to return (default 50, max 300)."},
        },
        "required": [],
    },
}


def run(args):
    query = (args.get("query") or "").strip()
    contact = (args.get("contact") or "").strip()
    if not query and not contact:
        return {"error": "provide a query, a contact, or both"}
    limit = max(1, min(int(args.get("limit") or 20), 120))

    if query:
        # full-text path: crash-proof FTS5 expression = AND of quoted tokens
        tokens = [t for t in query.replace('"', " ").split() if t]
        fts = " ".join(f'"{t}"' for t in tokens) if tokens else '""'
        sql = (
            "select m.date_iso, m.direction, m.contact, m.body, m.source "
            "from msg_fts j join messages m on j.rowid = m.rowid where msg_fts match ?"
        )
        params = [fts]
        order = "order by m.ts_ms"
    else:
        # browse path: no keywords, just a contact's messages (most recent first)
        sql = "select m.date_iso, m.direction, m.contact, m.body, m.source from messages m where 1=1"
        params = []
        order = "order by m.ts_ms desc"
    if contact:
        # Alias-aware: find every phone number used by any contact matching this name, then include
        # all messages using those numbers — so re-labeled threads of the SAME person (e.g. "Alex"
        # and "Al" sharing one number) get searched together, automatically.
        con0 = sqlite3.connect(DB)
        try:
            raw = [a for (a,) in con0.execute(
                "select distinct address from messages where contact like ? and address != ''",
                (f"%{contact}%",)).fetchall()]
        finally:
            con0.close()
        last10 = {re.sub(r"\D", "", a)[-10:] for a in raw if len(re.sub(r"\D", "", a)) >= 10}
        clauses = ["m.contact like ?"]
        params.append(f"%{contact}%")
        for n10 in last10:
            # match the thread as well as the sender: on a SENT message the counterparty lives in
            # chat_id, so matching address alone would return only the other person's half.
            clauses.append("m.address like ?")
            params.append(f"%{n10}")
            clauses.append("m.chat_id like ?")
            params.append(f"%{n10}")
        sql += " and (" + " or ".join(clauses) + ")"
    if args.get("after"):
        sql += " and m.date_iso >= ?"
        params.append(args["after"])
    if args.get("before"):
        sql += " and m.date_iso <= ?"
        params.append(args["before"] + " 23:59:59")
    sql += f" {order} limit ?"
    params.append(limit)

    con = sqlite3.connect(DB)
    try:
        rows = con.execute(sql, params).fetchall()
    finally:
        con.close()

    if not rows:
        return {
            "count": 0,
            "messages": [],
            "hint": (
                "No message contained ALL of those words together. Try again with FEWER / broader keywords, "
                "synonyms or abbreviations (e.g. 'WA' vs 'Washington', a city name instead of a state, a nickname), "
                "or search a likely contact who may have mentioned it (events are often mentioned by someone other "
                "than the subject)."
            ),
        }
    sent_n = sum(1 for r in rows if r[1] == "sent")
    out = {
        "count": len(rows),
        "returned_sent": sent_n,
        "returned_received": len(rows) - sent_n,
        "messages": [
            {"date": d[:10], "who": ("Me" if dr == "sent" else (c or "?")), "text": (b or "")[:240]}
            for d, dr, c, b, s in rows
        ],
    }
    # A thread that comes back entirely one-way is the signature of a broken join, not a quiet
    # friend. Say so in the result rather than letting half a conversation read as the whole one.
    if len(rows) >= 20 and (sent_n == 0 or sent_n == len(rows)):
        missing = "sent (Eric's own)" if sent_n == 0 else "received"
        out["warning"] = (
            f"All {len(rows)} matches are one direction; no {missing} messages came back. "
            "If this is a normal two-way thread, the archive may be mis-attributing messages: "
            "run ingest/verify_archive.py before relying on this result."
        )
    return out
