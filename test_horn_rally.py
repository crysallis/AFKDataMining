"""Horn Rally attendance: row parsing and per-date saves.
Run: venv/Scripts/python.exe test_horn_rally.py
Plain-script convention (no pytest in this repo). DB-backed cases use a temp
database file, never the real guild.db. Parse cases use OCR blocks captured
live from the Member Damage Rankings screen (2026-11-06).
"""
import sys
sys.path.insert(0, "src")
sys.stdout.reconfigure(encoding="utf-8")

import tempfile
from pathlib import Path

import db
from datetime import datetime

from modes.horn_rally import _parse, event_date_for

_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
db.DB_PATH = Path(_tmp.name) / "test_guild.db"
db.init_db()

failures = 0
total = 0


def check(desc, actual, expected):
    global failures, total
    total += 1
    ok = actual == expected
    print(f"[{'PASS' if ok else 'FAIL'}] {desc}: got {actual!r}, expected {expected!r}")
    if not ok:
        failures += 1


def block(cx, cy, text):
    return ([(cx - 20, cy - 10), (cx + 20, cy - 10), (cx + 20, cy + 10), (cx - 20, cy + 10)], text, 0.99)


LIVE = [
    block(262, 66, "Member Damage"), block(164, 141, "Rankings"),
    block(554, 488, "Jinbei"), block(243, 521, "Caernafon"), block(865, 532, "Ekkateryna"),
    block(945, 773, "Total Damage"), block(369, 785, "Jinbei"), block(947, 826, "231B"),
    block(945, 959, "Total Damage"), block(408, 970, "Caernafon"), block(101, 989, "2"),
    block(947, 1012, "217B"),
    block(945, 1144, "Total Damage"), block(421, 1159, "Ekkateryna"), block(946, 1197, "192B"),
    block(946, 1330, "Total Damage"), block(392, 1344, "Crysallis"), block(100, 1367, "4"),
    block(945, 1516, "Total Damage"), block(366, 1528, "Vantaj"), block(102, 1547, "5"),
    block(944, 1701, "Total Damage"), block(357, 1713, "Mizu"),
]
names = [r["name"] for r in _parse(None, LIVE)]
check("rank 1 row is read even though its rank glyph is not", "Jinbei" in names, True)
check("podium names above the list are not read twice", names.count("Jinbei"), 1)
check("rows in the list, in order, clipped last row left for the next stop",
      names, ["Jinbei", "Caernafon", "Ekkateryna", "Crysallis", "Vantaj"])
check("no damage values or ranks leak in as names", any(n in ("231B", "2", "4", "5") for n in names), False)
check("empty frame yields nothing", _parse(None, []), [])
check("a row whose label is under the podium edge is not read",
      _parse(None, [block(945, 720, "Total Damage"), block(369, 732, "Halfcut")]), [])

check("a scan during the Friday horn counts for that Friday",
      event_date_for(datetime(2026, 11, 6, 22, 30)), "2026-11-06")
check("a scan just after midnight UTC Saturday still counts for Friday",
      event_date_for(datetime(2026, 11, 7, 0, 5)), "2026-11-06")
check("a Sunday scan counts for the Friday before",
      event_date_for(datetime(2026, 11, 8, 12, 0)), "2026-11-06")
check("a Thursday scan counts for the previous Friday, not the coming one",
      event_date_for(datetime(2026, 11, 12, 9, 0)), "2026-11-06")
check("the next Friday starts a new date",
      event_date_for(datetime(2026, 11, 13, 20, 0)), "2026-11-13")

with db._connect() as conn:
    conn.execute("CREATE TABLE IF NOT EXISTS warbands (id INTEGER PRIMARY KEY, name TEXT)")
    for i, n in enumerate(["Alpha", "Bravo", "Charlie"], start=1):
        conn.execute("INSERT INTO members (id, ingame_name, first_seen) VALUES (?, ?, '2026-01-01')", (i, n))
    conn.commit()


def attendance():
    with db._connect() as conn:
        return [(r["member_id"], r["event_date"]) for r in
                conn.execute("SELECT member_id, event_date FROM horn_rally_attendance "
                             "ORDER BY event_date, member_id")]


check("first scan records each attendee for the date",
      db.save_horn_rally_attendance([{"member_id": 1}, {"member_id": 2}], "2026-11-06"), 2)
check("rows stored", attendance(), [(1, "2026-11-06"), (2, "2026-11-06")])

db.save_horn_rally_attendance([{"member_id": 2}, {"member_id": 3}], "2026-11-06")
check("same-day re-scan adds newcomers and keeps earlier attendees, no duplicates",
      attendance(), [(1, "2026-11-06"), (2, "2026-11-06"), (3, "2026-11-06")])

db.save_horn_rally_attendance([{"member_id": 1}], "2026-11-13")
check("a later date is new history, earlier dates untouched",
      attendance(), [(1, "2026-11-06"), (2, "2026-11-06"), (3, "2026-11-06"), (1, "2026-11-13")])

print(f"\n{total - failures}/{total} passed")
sys.exit(1 if failures else 0)
