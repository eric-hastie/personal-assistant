"""Extract geotagged-photo locations from the macOS Photos library into a small local
table (data/photo_locations.sqlite) that the where_was_i tool queries fast.

Re-runnable: rebuilds the table each run. (Later this becomes a scheduled ingest.)
Photo GPS covers roughly the iPhone era (~2018 onward); older Android/Nikon shots
mostly lack location.
"""
import os
import sqlite3
import shutil
import datetime

APPLE = 978307200  # seconds between 1970 and the Apple/Core Data 2001 epoch
LIB = os.path.expanduser("~/Pictures/Photos Library.photoslibrary/database/Photos.sqlite")
OUT = os.path.join(os.path.dirname(__file__), "..", "data", "photo_locations.sqlite")
TMP = "/tmp/_photos_loc_copy.sqlite"


def main():
    # Under launchd, update.sh (running as the Full-Disk-Access-granted bash) pre-stages
    # Photos.sqlite into TMP for us, because the FDA grant is on bash, not this python binary.
    # PHOTOS_PRESTAGED=1 means TMP is already populated, so skip our own (blocked) copy.
    prestaged = os.environ.get("PHOTOS_PRESTAGED") == "1"
    if prestaged:
        if not os.path.exists(TMP):
            print("prestaged Photos.sqlite copy missing at", TMP)
            return
    elif not os.path.exists(LIB):
        print("Photos library not found:", LIB)
        return
    if not prestaged:
        # copy (with WAL/SHM) so we read a consistent snapshot without locking the live DB
        shutil.copy(LIB, TMP)
        for ext in ("-wal", "-shm"):
            if os.path.exists(LIB + ext):
                shutil.copy(LIB + ext, TMP + ext)

    src = sqlite3.connect(TMP)
    rows = src.execute(
        "select ZDATECREATED, ZLATITUDE, ZLONGITUDE from ZASSET "
        "where ZLATITUDE is not null and ZLATITUDE > -90 and ZLATITUDE < 90 "
        "and ZLONGITUDE is not null and ZDATECREATED is not null"
    ).fetchall()
    src.close()

    out = sqlite3.connect(OUT)
    out.execute("drop table if exists photos")
    out.execute("create table photos(ts_ms int, date text, lat real, lon real)")
    batch = []
    for dc, la, lo in rows:
        ts = dc + APPLE
        if not (1.0e9 < ts < 1.9e9):
            continue
        dt = datetime.datetime.fromtimestamp(ts)
        batch.append((int(ts * 1000), dt.strftime("%Y-%m-%d %H:%M"), round(la, 5), round(lo, 5)))
    out.executemany("insert into photos values (?,?,?,?)", batch)
    out.execute("create index idx_date on photos(date)")
    out.commit()
    lo_hi = out.execute("select min(date), max(date), count(*) from photos").fetchone()
    out.close()
    print(f"photo_locations.sqlite: {lo_hi[2]} geotagged photos, {lo_hi[0]} -> {lo_hi[1]}")

    os.remove(TMP)
    for ext in ("-wal", "-shm"):
        if os.path.exists(TMP + ext):
            os.remove(TMP + ext)


if __name__ == "__main__":
    main()
