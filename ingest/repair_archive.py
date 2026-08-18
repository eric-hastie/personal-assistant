"""One-time (idempotent) repairs that make every message attributable to a thread.

Background: message.handle_id is 0 on every SENT iMessage before 2026, so the original
handle-based join left 94% of sent iMessages with no contact and no address. Any per-person
query then returned only the other person's half of the conversation and looked complete.

Three repairs, all safe to re-run:
  1. sent iMessages get their address from the chat they belong to (chat_message_join)
  2. every iMessage gets chat_id + is_group, so a thread (group chats included) is
     reconstructable in BOTH directions instead of only the direction that carried a handle
  3. google_voice rows missing an address get it from the contact's own number, but only
     when that contact resolves to exactly one number

Matching to chat.db is by (unix second, direction, body[:200]); keys that are not unique
are skipped rather than guessed. Run with --apply; without it this is a dry run.

Usage:  python ingest/repair_archive.py [--apply] [--chatdb PATH]
"""
import os
import re
import sys
import sqlite3
import collections

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "..", "data", "all_texts.sqlite")
APPLE = 978307200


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
            n, st = int.from_bytes(s[1:3], "little"), 3
        elif f == 0x82:
            n, st = int.from_bytes(s[1:5], "little"), 5
        elif f == 0x83:
            n, st = int.from_bytes(s[1:9], "little"), 9
        else:
            n, st = f, 1
        return s[st:st + n].decode("utf-8", "replace")
    except Exception:
        return None


def last10(a):
    a = a or ""
    if a.startswith("chat"):
        return a.lower()
    d = re.sub(r"\D", "", a)
    return d[-10:] if len(d) >= 10 else a.lower()


def main():
    apply = "--apply" in sys.argv
    chatdb = "/tmp/_chat_sync.db"
    if "--chatdb" in sys.argv:
        chatdb = sys.argv[sys.argv.index("--chatdb") + 1]
    if not os.path.exists(chatdb):
        print(f"chat.db not staged at {chatdb}; stage it first (update.sh does this)")
        return 1

    # index chat.db once: (second, direction, body[:200]) -> (chat_identifier, style)
    src = sqlite3.connect(chatdb)
    keys = collections.defaultdict(set)
    for date, is_me, text, ab, ident, style in src.execute(
        "select m.date, m.is_from_me, m.text, m.attributedBody, c.chat_identifier, c.style "
        "from message m join chat_message_join cmj on cmj.message_id=m.ROWID "
        "join chat c on c.ROWID=cmj.chat_id where m.date is not null"
    ):
        ts_ms = int((date / 1e9 + APPLE if date > 1e11 else date + APPLE) * 1000)
        if not (1.2e12 < ts_ms < 1.9e12):
            continue
        body = text if (text and text.strip()) else decode_ab(ab)
        if not body:
            continue
        d = "sent" if is_me == 1 else "received"
        keys[(ts_ms // 1000, d, body.strip()[:200])].add((ident, style))
    src.close()
    uniq = {k: next(iter(v)) for k, v in keys.items() if len(v) == 1}
    print(f"chat.db keys {len(keys)}, unambiguous {len(uniq)}, skipped {len(keys) - len(uniq)}")

    con = sqlite3.connect(DB)
    cols = [r[1] for r in con.execute("pragma table_info(messages)")]
    for col, decl in (("chat_id", "text default ''"), ("is_group", "int default 0")):
        if col not in cols:
            print(f"{'add' if apply else 'would add'} column {col}")
            if apply:
                con.execute(f"alter table messages add column {col} {decl}")
    if "chat_id" not in cols and not apply:
        con.close()
        return 0

    # name votes, used to label a newly-resolved address
    namemap = collections.defaultdict(collections.Counter)
    for a, c in con.execute("select address, contact from messages where contact!='' and address!=''"):
        if a:
            namemap[last10(a)][c] += 1

    def name(a):
        nm = namemap.get(last10(a))
        return nm.most_common(1)[0][0] if nm else ""

    # 1 + 2. address (sent only) and chat_id/is_group (all iMessage)
    addr_ups, thread_ups, unresolved = [], [], 0
    for rid, ts_ms, d, body, addr in con.execute(
        "select rowid, ts_ms, direction, body, address from messages where source='imessage'"
    ).fetchall():
        hit = uniq.get((ts_ms // 1000, d, (body or "").strip()[:200]))
        if not hit:
            unresolved += 1
            continue
        ident, style = hit
        thread_ups.append((ident, 1 if style == 43 else 0, rid))
        if d == "sent" and not (addr or "").strip():
            addr_ups.append((ident, name(ident), rid))
    print(f"sent iMessages needing an address: {len(addr_ups)}")
    print(f"iMessages resolved to a thread: {len(thread_ups)} (unresolved {unresolved})")

    # 3. google_voice, only when the contact maps to exactly one number
    by_contact = collections.defaultdict(set)
    for c, a in con.execute("select contact, address from messages where contact!='' and address!=''"):
        by_contact[c].add(last10(a))
    gv_ups, gv_skip = [], 0
    for rid, c in con.execute(
        "select rowid, contact from messages where source='google_voice' and (address is null or address='') and contact!=''"
    ).fetchall():
        nums = by_contact.get(c, set())
        if len(nums) == 1:
            gv_ups.append((next(iter(nums)), rid))
        else:
            gv_skip += 1
    print(f"google_voice addresses recoverable: {len(gv_ups)} (ambiguous contact, left blank: {gv_skip})")

    if apply:
        con.executemany("update messages set address=?, contact=? where rowid=?", addr_ups)
        con.executemany("update messages set chat_id=?, is_group=? where rowid=?", thread_ups)
        con.executemany("update messages set address=? where rowid=?", gv_ups)
        con.commit()
        print("APPLIED")
    else:
        print("dry run, nothing written (pass --apply)")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
