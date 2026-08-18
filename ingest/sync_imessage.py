"""Incrementally pull NEW iMessages from the Mac's chat.db into all_texts.sqlite.

Runs on the Mac (needs Full Disk Access to read ~/Library/Messages/chat.db). Only adds messages
newer than what's already in the DB, decodes the attributedBody blob, resolves contact names from
the existing name map, and keeps the FTS index in sync. Cheap to re-run.
"""
import os
import re
import shutil
import sqlite3
import datetime
import collections

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "..", "data", "all_texts.sqlite")
CHAT = os.path.expanduser("~/Library/Messages/chat.db")
TMP = "/tmp/_chat_sync.db"
APPLE = 978307200  # seconds between 1970 and the Apple/Core Data 2001 epoch


def decode_ab(blob):
    if not blob:
        return None
    try:
        i = blob.find(b"NSString")
        if i == -1:
            return None
        p = blob.find(b"+", i)
        if p == -1:
            return None
        s = blob[p + 1:]
        f = s[0]
        if f == 0x81:
            length, start = int.from_bytes(s[1:3], "little"), 3
        elif f == 0x82:
            length, start = int.from_bytes(s[1:5], "little"), 5
        elif f == 0x83:
            length, start = int.from_bytes(s[1:9], "little"), 9
        else:
            length, start = f, 1
        return s[start:start + length].decode("utf-8", "replace")
    except Exception:
        return None


def last10(a):
    a = a or ""
    if a.startswith("chat"):  # group-chat id, not a phone number
        return a.lower()
    d = re.sub(r"\D", "", a)
    return d[-10:] if len(d) >= 10 else a.lower()


def main():
    # When run from update.sh under launchd, bash (which holds Full Disk Access) pre-copies
    # chat.db into TMP for us, because the TCC grant applies to bash, not this python binary.
    # IMSG_PRESTAGED=1 tells us TMP is already populated so we skip our own (blocked) copy.
    prestaged = os.environ.get("IMSG_PRESTAGED") == "1"
    if prestaged:
        if not os.path.exists(TMP):
            print("prestaged chat.db copy missing at", TMP)
            return
    elif not os.path.exists(CHAT):
        print("chat.db not found (Full Disk Access needed?)")
        return
    con = sqlite3.connect(DB)
    watermark = con.execute("select max(ts_ms) from messages where source='imessage'").fetchone()[0] or 0

    namemap = collections.defaultdict(collections.Counter)
    for addr, contact in con.execute("select address, contact from messages where contact!='' and address!=''"):
        k = last10(addr)
        if k:
            namemap[k][contact] += 1

    def name(hid):
        nm = namemap.get(last10(hid))
        return nm.most_common(1)[0][0] if nm else ""

    existing = set()
    for ts, dr, ad, bd in con.execute(
        "select ts_ms,direction,address,body from messages where ts_ms >= ?", (watermark - 10000,)
    ):
        existing.add((ts // 1000, dr, last10(ad), (bd or "")[:200]))

    if not prestaged:
        shutil.copy(CHAT, TMP)
        for ext in ("-wal", "-shm"):
            if os.path.exists(CHAT + ext):
                shutil.copy(CHAT + ext, TMP + ext)
    src = sqlite3.connect(TMP)
    wm_apple_ns = (watermark / 1000 - APPLE) * 1e9 if watermark else 0
    # handle_id is 0 on every sent message before 2026, so the counterparty for a sent
    # message has to come from the chat it belongs to, not from message.handle_id.
    # Received keeps the handle (in a group chat that is the actual sender).
    rows = src.execute(
        "select m.date, m.is_from_me, h.id, c.chat_identifier, c.style, m.text, m.attributedBody "
        "from message m "
        "left join handle h on m.handle_id=h.ROWID "
        "left join chat_message_join cmj on cmj.message_id=m.ROWID "
        "left join chat c on c.ROWID=cmj.chat_id "
        "where m.date > ? group by m.ROWID order by m.date",
        (wm_apple_ns,),
    ).fetchall()
    src.close()

    added = 0
    for date, is_me, hid, chat_id, style, text, ab in rows:
        if date is None:
            continue
        ts = date / 1e9 + APPLE if date > 1e11 else date + APPLE
        ts_ms = int(ts * 1000)
        if not (1.2e12 < ts_ms < 1.9e12):
            continue
        body = text if (text and text.strip()) else decode_ab(ab)
        if not body:
            continue
        body = body.strip()
        direction = "sent" if is_me == 1 else "received"
        addr = (chat_id or hid) if is_me == 1 else (hid or chat_id)
        addr = addr or ""
        key = (ts_ms // 1000, direction, last10(addr), body[:200])
        if key in existing:
            continue
        existing.add(key)
        dt = datetime.datetime.fromtimestamp(ts_ms / 1000)
        cur = con.execute(
            "insert into messages(ts_ms,date_iso,year,direction,contact,address,body,source,service,chat_id,is_group) "
            "values (?,?,?,?,?,?,?,?,?,?,?)",
            (ts_ms, dt.strftime("%Y-%m-%d %H:%M:%S"), dt.year, direction, name(addr), addr, body, "imessage", "iMessage",
             chat_id or "", 1 if style == 43 else 0),
        )
        con.execute("insert into msg_fts(rowid, body) values (?, ?)", (cur.lastrowid, body))
        added += 1

    con.commit()
    mx = con.execute("select max(date_iso) from messages").fetchone()[0]
    con.close()
    # If the caller staged chat.db for us (update.sh does, to use its Full Disk Access grant),
    # leave it in place: verify_archive.py reconciles against it right after this, and the
    # caller removes it. Only clean up the copy we made ourselves.
    if not prestaged:
        for f in (TMP, TMP + "-wal", TMP + "-shm"):
            if os.path.exists(f):
                os.remove(f)
    print(f"synced {added} new iMessages. DB now current to {mx}")


if __name__ == "__main__":
    main()
