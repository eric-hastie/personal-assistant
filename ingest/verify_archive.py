"""Health check for all_texts.sqlite. Exits non-zero if the archive is not trustworthy.

Runs after every sync, before anything queries or ships the DB. Each check exists because a
silent failure here reads as a complete, confident answer: the query returns rows, they look
fine, and half the conversation is missing.

The check that matters most is attributability. message.handle_id is 0 on every SENT iMessage
before 2026, so a handle-based join once left 94% of sent iMessages with no address. Nothing
crashed, nothing looked wrong, and every per-person question got back only the other person's
half of the thread. Checks 1 and 2 encode that invariant directly.

Usage:  python ingest/verify_archive.py
        --chatdb PATH   also reconcile row counts against a staged chat.db
        --db PATH       check a different archive file (used by the regression test)
"""
import os
import sys
import sqlite3
import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "..", "data", "all_texts.sqlite")
APPLE = 978307200
FAILURES, NOTES = [], []


def check(ok, label, detail):
    print(f"  {'PASS' if ok else 'FAIL'}  {label}: {detail}")
    if not ok:
        FAILURES.append(f"{label}: {detail}")


def note(label, detail):
    print(f"  note  {label}: {detail}")
    NOTES.append(f"{label}: {detail}")


def main():
    chatdb = sys.argv[sys.argv.index("--chatdb") + 1] if "--chatdb" in sys.argv else "/tmp/_chat_sync.db"
    db = sys.argv[sys.argv.index("--db") + 1] if "--db" in sys.argv else DB
    con = sqlite3.connect(db)
    q = lambda s, p=(): con.execute(s, p).fetchall()
    one = lambda s, p=(): con.execute(s, p).fetchone()[0]
    print("archive health check")

    # 1. Every message must name its counterparty, or per-person queries silently drop it.
    for (src,) in q("select distinct source from messages"):
        tot = one("select count(*) from messages where source=?", (src,))
        blank = one("select count(*) from messages where source=? and (address is null or address='')", (src,))
        pct = 100.0 * blank / tot if tot else 0
        check(pct <= 1.0, f"{src}: rows with no address", f"{blank}/{tot} ({pct:.2f}%), limit 1.00%")

    # 2. Every iMessage must name its thread. chat_id is what makes a GROUP thread readable in
    #    both directions; without it, sent rows carry the group id and received rows carry the
    #    individual sender, so the two halves never join up.
    tot = one("select count(*) from messages where source='imessage'")
    nothread = one("select count(*) from messages where source='imessage' and (chat_id is null or chat_id='')")
    pct = 100.0 * nothread / tot if tot else 0
    check(pct <= 1.0, "imessage: rows with no chat_id", f"{nothread}/{tot} ({pct:.2f}%), limit 1.00%")

    # 3. A real two-way corpus is never wildly lopsided. Catches a whole direction failing to import.
    for src, sent, recv in q(
        "select source, sum(direction='sent'), sum(direction='received') from messages group by source"
    ):
        t = sent + recv
        share = 100.0 * max(sent, recv) / t if t else 0
        check(share <= 90.0, f"{src}: direction balance",
              f"{sent} sent / {recv} received, majority {share:.1f}%, limit 90.0%")

    # 4. Per-thread form of check 3. A 1:1 thread with hundreds of messages and ZERO in one
    #    direction is structurally impossible, so it means attribution broke for that thread.
    #    Group threads are excluded: lurking in a busy group is normal and not a defect.
    dead = q("""
        select chat_id, sum(direction='sent') s, sum(direction='received') r
        from messages where chat_id != '' and is_group = 0
        group by chat_id having (s + r) >= 200 and (s = 0 or r = 0) order by (s + r) desc""")
    check(not dead, "1:1 threads with a missing direction",
          "none" if not dead else "; ".join(f"{c}: {s} sent/{r} received" for c, s, r in dead[:5]))

    # 5. Informational: lopsided but not empty. Usually a business or notification sender, which
    #    is why this reports instead of failing. Worth an eyeball if a name you know shows up.
    skew = q("""
        select chat_id, sum(direction='sent') s, sum(direction='received') r
        from messages where chat_id != '' and is_group = 0
        group by chat_id having (s + r) >= 200 and 100.0 * max(s, r) / (s + r) > 97.0
        order by (s + r) desc""")
    note("lopsided 1:1 threads (>97% one way)",
         "none" if not skew else "; ".join(f"{c}: {s}/{r}" for c, s, r in skew[:5]))

    # 6. FTS must cover everything or keyword search silently misses messages.
    m_ct, f_ct = one("select count(*) from messages"), one("select count(*) from msg_fts")
    check(m_ct == f_ct, "FTS index coverage", f"{f_ct} indexed / {m_ct} messages")

    # 7. The dedup key includes address, so an address change can resurrect duplicates.
    dupes = one("""select count(*) from (
        select ts_ms/1000 s, direction, address, substr(body,1,200) b, count(*) c
        from messages group by s, direction, address, b having c > 1)""")
    check(dupes == 0, "duplicate messages", f"{dupes}")

    # 8. A sync that quietly stopped working looks exactly like a quiet week.
    mx = one("select max(date_iso) from messages")
    age = (datetime.datetime.now() - datetime.datetime.strptime(mx, "%Y-%m-%d %H:%M:%S")).days
    check(age <= 14, "freshness", f"newest message {mx} ({age}d old), limit 14d")

    # 9. Count at both ends. A transfer that drops rows is invisible from one side.
    if os.path.exists(chatdb):
        s = sqlite3.connect(chatdb)
        lo = (one("select min(ts_ms) from messages where source='imessage'") / 1000 - APPLE) * 1e9
        for label, where in (("sent", "and is_from_me=1"), ("received", "and is_from_me=0")):
            src_ct = s.execute(
                f"select count(*) from message where date > ? {where} "
                "and (text is not null or attributedBody is not null)", (lo,)).fetchone()[0]
            a_ct = one("select count(*) from messages where source='imessage' and direction=?", (label,))
            pct = 100.0 * a_ct / src_ct if src_ct else 0
            check(pct >= 90.0, f"archive vs chat.db ({label})",
                  f"{a_ct} archived / {src_ct} in chat.db ({pct:.1f}%), floor 90.0%")
        s.close()
    else:
        note("archive vs chat.db row counts", f"skipped, no staged chat.db at {chatdb}")

    con.close()
    print()
    if FAILURES:
        print(f"ARCHIVE CHECK FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print(f"  - {f}")
        print("\nDo not trust query results from this DB until these are resolved.")
        return 1
    print(f"archive OK: {m_ct} messages, current to {mx}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
