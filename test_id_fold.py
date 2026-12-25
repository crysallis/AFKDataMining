"""Crown-badge misreads and the ID fold.
Run: venv/Scripts/python.exe test_id_fold.py
Plain-script convention (no pytest in this repo). DB-backed cases use a temp
database file, never the real guild.db. Misread names are real ones from
name_corrections / REVIEW_NAMES (2026-12-24, after the guild list gained a
crown badge right after every name).
"""
import sys
sys.path.insert(0, "src")
sys.stdout.reconfigure(encoding="utf-8")

import tempfile
import time
from pathlib import Path

import db
from parser import Member

failures = 0
total = 0


def check(desc, actual, expected):
    global failures, total
    total += 1
    ok = actual == expected
    print(f"[{'PASS' if ok else 'FAIL'}] {desc}: got {actual!r}, expected {expected!r}")
    if not ok:
        failures += 1


core = db._normalize_core
check("trailing badge glyph is dropped", core("Ash谐"), "ash")
check("a different glyph on the next read gives the same core", core("Ash逝"), core("Ash谐"))
check("tag prefix and badge glyph both go", core("ψ」Killaut坳"), "killaut")
check("kana badge glyph is dropped", core("TashaaMareeぜ"), "tashaamaree")
check("pure CJK name is untouched", core("谢霆锋"), "谢霆锋")
check("Cyrillic name is untouched", core("Найхэ"), "найхэ")
check("Cyrillic name with a badge glyph is cleaned", core("Йона谢"), "йона")
check("a single letter before the glyph is not enough to strip it", core("A谐"), "a谐")

_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
db.DB_PATH = Path(_tmp.name) / "test_guild.db"
db.init_db()
with db._connect() as _c:
    _c.execute("CREATE TABLE IF NOT EXISTS warbands (id INTEGER PRIMARY KEY, name TEXT)")
    _c.execute("CREATE TABLE IF NOT EXISTS ally_seasons (id INTEGER PRIMARY KEY, name TEXT, active INTEGER)")


def m(name, power="100M"):
    return Member(name=name, last_active="1h ago", combat_power=power, activeness=1000)


def member(name):
    with db._connect() as c:
        return c.execute("SELECT * FROM members WHERE ingame_name = ?", (name,)).fetchone()


def snap_rows(sid):
    with db._connect() as c:
        return {r["name"]: r["combat_power"] for r in c.execute(
            "SELECT ms.combat_power, m.ingame_name AS name FROM member_snapshots ms "
            "JOIN members m ON m.id = ms.member_id WHERE ms.snapshot_id = ?", (sid,))}


db.save_snapshot([m("Ash", "90M"), m("Eixo"), m("MonkeyAFK"), m("Bob")])
db.set_ingame_id(member("Ash")["id"], 18593634)

resolve = db.make_roster_resolver()
check("resolver maps a badge misread to the member", resolve("Ash谐"), "Ash")
check("resolver maps another real misread", resolve("Eixo谢"), "Eixo")
check("resolver keeps case-insensitive match through the strip", resolve("monkeyafk节"), "MonkeyAFK")

time.sleep(0.01)
sid, _ = db.save_snapshot([m("Ash谐", "95M"), m("Bob")], pending_names={"Ash谐"})
dup = member("Ash谐")
check("misread first lands as a pending row", dup["pending"], 1)
check("ID lookup prefers the real member", db.member_by_ingame_id(18593634), member("Ash")["id"])
check("fold returns the owner's name", db.fold_new_pending_into(dup["id"], member("Ash")["id"]), "Ash")
check("duplicate row is gone", member("Ash谐"), None)
check("fresh read replaces the owner's older row this week", snap_rows(sid).get("Ash"), "95M")
check("owner is active again", member("Ash")["active"], 1)
check("misread saved as an ID correction", db.get_corrections().get("ash谐"), "Ash")
check("member count is unique members", db.snapshot_member_count(sid), 4)

time.sleep(0.01)
sid, _ = db.save_snapshot([m("Ash", "96M"), m("Ash协", "1M"), m("Bob")], pending_names={"Ash协"})
db.fold_new_pending_into(member("Ash协")["id"], member("Ash")["id"])
check("owner read this scan keeps its own row", snap_rows(sid).get("Ash"), "96M")
check("count drops the double read", db.snapshot_member_count(sid), 4)

time.sleep(0.01)
db.save_snapshot([m("Ghost谐"), m("Bob")], pending_names={"Ghost谐"})
time.sleep(0.01)
db.save_snapshot([m("Ghost谐"), m("Bob")], pending_names={"Ghost谐"})
check("a pending row from an earlier scan is not folded",
      db.fold_new_pending_into(member("Ghost谐")["id"], member("Bob")["id"]), None)
check("a non-pending row is never folded",
      db.fold_new_pending_into(member("Bob")["id"], member("Ash")["id"]), None)

print(f"\n{'All' if not failures else failures} {'cases passed' if not failures else 'FAILED'} of {total}.")
sys.exit(1 if failures else 0)
