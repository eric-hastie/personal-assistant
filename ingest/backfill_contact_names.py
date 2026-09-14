"""Fill blank contact names in all_texts.sqlite from the Mac's Contacts app.

Names in the archive originally came only from the Android backups' contact_name field, so any
number first seen on the iPhone had no name at all: 194,681 rows across 230 numbers that ARE
saved in Contacts, including Grace. A per-person search by name then missed those threads, and
a sender showed up as a bare number even though the name was saved.

Rules:
  - only a blank (or "(Unknown)", or a bare phone number) contact is filled; an existing name is
    never overwritten, because search_texts.py looks up every number used by a matching name,
    so an old name and the Contacts name both keep working
  - a number or email that maps to more than one Contacts name is skipped, not guessed
  - exits non-zero when it read zero Contacts entries, so a permissions failure is loud rather
    than a quiet "filled 0"

Usage:  python ingest/backfill_contact_names.py            dry run, prints what would change
        --apply          write the changes
        --abdir PATH     read a staged copy of ~/Library/Application Support/AddressBook
        --db PATH        a different archive file (used by the test)
"""
import collections
import glob
import os
import re
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "..", "data", "all_texts.sqlite")
ABDIR = os.path.expanduser("~/Library/Application Support/AddressBook")


def key(a):
    a = (a or "").strip()
    if "@" in a:
        return a.lower()
    # a group chat id can be a hex GUID whose digits would otherwise read as a phone number
    if not re.fullmatch(r"[+\d\s().-]+", a):
        return ""
    d = re.sub(r"\D", "", a)
    return d[-10:] if len(d) >= 10 else ""


def is_blank(name):
    n = (name or "").strip()
    return n == "" or n == "(Unknown)" or re.fullmatch(r"[+\d\s().-]+", n) is not None


def contacts(abdir):
    dbs = glob.glob(os.path.join(abdir, "AddressBook-v22.abcddb")) + glob.glob(
        os.path.join(abdir, "Sources", "*", "AddressBook-v22.abcddb"))
    names = collections.defaultdict(set)
    for path in dbs:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        for table, col in (("ZABCDPHONENUMBER", "ZFULLNUMBER"), ("ZABCDEMAILADDRESS", "ZADDRESS")):
            for first, last, org, handle in con.execute(
                f"select r.ZFIRSTNAME, r.ZLASTNAME, r.ZORGANIZATION, t.{col} "
                f"from {table} t join ZABCDRECORD r on t.ZOWNER = r.Z_PK"
            ):
                name = " ".join(x.strip() for x in (first, last) if x and x.strip()) or (org or "").strip()
                k = key(handle)
                if name and k:
                    names[k].add(name)
        con.close()
    return dbs, names


def main():
    apply = "--apply" in sys.argv
    abdir = sys.argv[sys.argv.index("--abdir") + 1] if "--abdir" in sys.argv else ABDIR
    db = sys.argv[sys.argv.index("--db") + 1] if "--db" in sys.argv else DB

    dbs, names = contacts(abdir)
    ambiguous = {k for k, v in names.items() if len(v) > 1}
    print(f"read {len(dbs)} Contacts database(s), {len(names)} numbers/emails, {len(ambiguous)} ambiguous (skipped)")
    if not names:
        print("FAIL: zero Contacts entries read (no access to the AddressBook folder?). Nothing changed.", file=sys.stderr)
        return 2

    con = sqlite3.connect(db)
    ups, handles = [], set()
    scanned = 0
    for rowid, address, contact in con.execute("select rowid, address, contact from messages where address != ''"):
        scanned += 1
        if not is_blank(contact):
            continue
        k = key(address)
        if not k or k in ambiguous or k not in names:
            continue
        ups.append((next(iter(names[k])), rowid))
        handles.add(k)
    print(f"scanned {scanned} rows with an address; {len(ups)} blank names fillable across {len(handles)} numbers/emails")
    if scanned == 0:
        print("FAIL: the archive returned zero rows", file=sys.stderr)
        return 2
    if apply and ups:
        with con:
            con.executemany("update messages set contact = ? where rowid = ?", ups)
        print(f"applied {len(ups)} updates")
    elif not apply:
        print("dry run: pass --apply to write")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
