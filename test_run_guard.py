"""Per-run logs, the one-scan-at-a-time lock and watchdog abort records.
Run: venv/Scripts/python.exe test_run_guard.py
Plain-script convention (no pytest in this repo). Uses temp folders and a temp
database file, never the real logs or guild.db.
"""
import sys
sys.path.insert(0, "src")
sys.stdout.reconfigure(encoding="utf-8")

import io
import json
import os
import sqlite3
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import db
import run_guard

failures = 0
total = 0


def check(desc, actual, expected):
    global failures, total
    total += 1
    ok = actual == expected
    print(f"[{'PASS' if ok else 'FAIL'}] {desc}: got {actual!r}, expected {expected!r}")
    if not ok:
        failures += 1


ROOT = Path(__file__).parent

# --- prune_logs ---------------------------------------------------------------
with tempfile.TemporaryDirectory() as d:
    d = Path(d)
    for i in range(35):
        (d / f"scan-20261201-{i:06d}.log").write_text("x")
    (d / "notes.txt").write_text("keep me")
    removed = run_guard.prune_logs(d, keep=30)
    left = sorted(p.name for p in d.glob("scan-*.log"))
    check("prune_logs removes the 5 oldest", len(removed), 5)
    check("prune_logs keeps the newest 30", len(left), 30)
    check("prune_logs keeps the newest file", left[-1], "scan-20261201-000034.log")
    check("prune_logs never touches other files", (d / "notes.txt").exists(), True)

# --- setup_run_logging ----------------------------------------------------------
with tempfile.TemporaryDirectory() as d:
    log_dir = Path(d) / "logs"
    saved_out, saved_err = sys.stdout, sys.stderr
    captured = io.StringIO()
    real_dunder = sys.__stdout__
    try:
        sys.__stdout__ = captured
        path = run_guard.setup_run_logging(log_dir, now=datetime(2026, 12, 25, 6, 30, 5, tzinfo=timezone.utc))
        print("hello from the scan")
        sys.stdout.flush()
    finally:
        import logging
        tee = sys.stdout
        for h in list(logging.getLogger().handlers):
            h.close()
            logging.getLogger().removeHandler(h)
        sys.stdout, sys.stderr = saved_out, saved_err
        sys.__stdout__ = real_dunder
        if isinstance(tee, run_guard._Tee):
            tee.streams[1].close()
    check("setup_run_logging creates the folder", log_dir.is_dir(), True)
    check("setup_run_logging names the file by UTC time", path.name, "scan-20261225-063005.log")
    text = path.read_text(encoding="utf-8")
    check("the log starts with LOG_FILE", text.splitlines()[0], "LOG_FILE: scan-20261225-063005.log")
    check("printed output lands in the log", "hello from the scan" in text, True)
    check("printed output still reaches the console", "hello from the scan" in captured.getvalue(), True)

# --- acquire / release ----------------------------------------------------------
with tempfile.TemporaryDirectory() as d:
    lock = Path(d) / "scan.lock"
    check("a free lock is acquired", run_guard.acquire_scan_lock(lock, pid=111, is_scraper=lambda p: True), None)
    check("the lock records the pid", json.loads(lock.read_text())["pid"], 111)

    me = os.getpid()
    lock.write_text(json.dumps({"pid": me, "started": "2026-12-25T06:00:00+00:00"}))
    holder = run_guard.acquire_scan_lock(lock, pid=222, is_scraper=lambda p: True)
    check("a lock held by a live scraper is refused", (holder or {}).get("pid"), me)

    lock.write_text(json.dumps({"pid": me, "started": "x"}))
    check("a live pid that is not a scraper is stale",
          run_guard.acquire_scan_lock(lock, pid=333, is_scraper=lambda p: False), None)
    check("the stale lock now belongs to the new run", json.loads(lock.read_text())["pid"], 333)

    dead = 999_999_9
    lock.write_text(json.dumps({"pid": dead, "started": "x"}))
    check("a dead pid is stale", run_guard.acquire_scan_lock(lock, pid=444, is_scraper=lambda p: True), None)

    lock.write_text("not json")
    check("an unreadable lock is stale", run_guard.acquire_scan_lock(lock, pid=555, is_scraper=lambda p: True), None)

    run_guard.release_scan_lock(lock, pid=999)
    check("release by another pid leaves the lock", lock.exists(), True)
    run_guard.release_scan_lock(lock, pid=555)
    check("release by the holder removes the lock", lock.exists(), False)

check("this test process is not seen as a scraper", run_guard._is_scraper(os.getpid()), False)

# --- record_abort ---------------------------------------------------------------
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
    db.DB_PATH = Path(d) / "t.db"
    with sqlite3.connect(db.DB_PATH) as c:
        c.execute("""CREATE TABLE scan_timings (id INTEGER PRIMARY KEY AUTOINCREMENT, mode TEXT NOT NULL,
                     status TEXT NOT NULL, duration_ms INTEGER NOT NULL, run_started_at TEXT NOT NULL,
                     scanned_at TEXT NOT NULL DEFAULT (datetime('now')))""")
    run_guard.set_current_mode("horn_rally", "2026-12-25T06:00:00")
    time.sleep(0.05)
    line = run_guard.record_abort("no game progress for 300s")
    check("record_abort prints the mode and reason", line, "MODE_ABORTED: horn_rally (no game progress for 300s)")
    with sqlite3.connect(db.DB_PATH) as c:
        rows = c.execute("SELECT mode, status, duration_ms, run_started_at FROM scan_timings").fetchall()
    check("record_abort writes one row", len(rows), 1)
    check("the row is an aborted horn_rally row", rows[0][:2], ("horn_rally", "aborted"))
    check("the row carries a duration", rows[0][2] > 0, True)
    check("the row keeps the run start", rows[0][3], "2026-12-25T06:00:00")

    run_guard.set_current_mode(None)
    check("with no mode set the abort is the guild scan",
          run_guard.record_abort("no ADB progress for 120s"), "MODE_ABORTED: guild (no ADB progress for 120s)")

# --- a watchdog abort from a thread, piped, then a hard exit --------------------
WATCHDOG_CHILD = r"""
import os, sys, threading, sqlite3
from pathlib import Path
sys.path.insert(0, 'src')
for _std in (sys.__stdout__, sys.__stderr__):
    _std.reconfigure(encoding='utf-8', errors='replace')
import db, run_guard
tmp = Path(sys.argv[1])
db.DB_PATH = tmp / 't.db'
if sys.argv[2] == 'ok':
    with sqlite3.connect(db.DB_PATH) as c:
        c.execute('CREATE TABLE scan_timings (mode TEXT, status TEXT, duration_ms INTEGER, run_started_at TEXT)')
run_guard.setup_run_logging(tmp / 'logs')
print('Saved to DB as snapshot #7')
print('REVIEW_NAMES: Ash\u8c10, \u0410\u043b\u0435\u043a\u0441')
run_guard.set_current_mode('horn_rally', '2026-12-25T06:00:00')
def watchdog():
    run_guard.record_abort('no game progress for 300s')
    sys.stdout.flush()
    os._exit(1)
threading.Thread(target=watchdog).start()
threading.Event().wait(30)
"""
for case in ("ok", "db_raises"):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        r = subprocess.run([sys.executable, "-c", WATCHDOG_CHILD, d, case], cwd=ROOT,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        out = r.stdout.decode("utf-8", errors="replace")
        check(f"[{case}] the watchdog thread hard-exits with 1", r.returncode, 1)
        check(f"[{case}] the snapshot line reaches the piped parent", "Saved to DB as snapshot #7" in out, True)
        check(f"[{case}] non-Latin names survive the pipe", "Ash\u8c10, \u0410\u043b\u0435\u043a\u0441" in out, True)
        check(f"[{case}] MODE_ABORTED reaches the piped parent",
              "MODE_ABORTED: horn_rally (no game progress for 300s)" in out, True)
        if case == "ok":
            with sqlite3.connect(Path(d) / "t.db") as c:
                rows = c.execute("SELECT mode, status FROM scan_timings").fetchall()
            check("[ok] the aborted row is written from the watchdog thread", rows, [("horn_rally", "aborted")])

# --- scan_runs recorder -------------------------------------------------------------
SCAN_RUNS_SQL = """CREATE TABLE scan_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_started_at TEXT NOT NULL, ended_at TEXT, pid INTEGER,
    origin TEXT NOT NULL, channel_id TEXT, requested_by TEXT, modes TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL, exit_code INTEGER, snapshot_id INTEGER, member_count INTEGER,
    review_names TEXT NOT NULL DEFAULT '[]', mode_results TEXT NOT NULL DEFAULT '[]',
    modes_finished INTEGER NOT NULL DEFAULT 0, aborted TEXT, error TEXT, output_tail TEXT,
    log_file TEXT, reported_at TEXT)"""

check("run_status: no stop is complete", run_guard.run_status(True, 0, False), "complete")
check("run_status: snapshot then stop is partial", run_guard.run_status(True, 0, True), "partial")
check("run_status: modes then stop is partial", run_guard.run_status(False, 2, True), "partial")
check("run_status: nothing saved then stop is failed", run_guard.run_status(False, 0, True), "failed")

import importlib
rg = importlib.reload(run_guard)
for line in ["LOG_FILE: scan-x.log", "Saved to DB as snapshot #7.", "", "Done. Captured 87 members.",
             "REVIEW_NAMES: Foo, Bar", "ARENA: saved 30 entries.", "REVIEW_NAMES: Bar, Baz",
             "  progress chatter", "MODE_FAILED: dream_realm - boom", "MODE_ABORTED: horn_rally (stuck)"]:
    rg.observe_line(line)
check("observe_line: snapshot id", rg._run["snapshot_id"], 7)
check("observe_line: member count", rg._run["member_count"], 87)
check("observe_line: review names deduped in order", rg._run["review_names"], ["Foo", "Bar", "Baz"])
check("observe_line: mode results in order", rg._run["mode_results"],
      ["ARENA: saved 30 entries.", "MODE_FAILED: dream_realm - boom"])
check("observe_line: aborted text", rg._run["aborted"], "horn_rally (stuck)")
for i in range(20):
    rg.observe_line(f"line {i}")
check("observe_line: keeps the last 15 non-empty lines", list(rg._run["tail"])[0], "line 5")
check("RESULT_PREFIXES mirrors the bot's MODE_OUTPUT_RE list",
      rg.RESULT_PREFIXES, ("DREAM_REALM", "AFK_STAGES", "ARENA", "SUPREME_ARENA", "HONOR_DUEL", "ARCANE_LAB",
                           "CLASHFRONTS", "GUILD_DUEL", "GUILD_DUEL_DAMAGE", "HORN_RALLY", "MODE_FAILED"))
check("modes_from_argv: flags become modes", rg.modes_from_argv(["s.py", "--guild", "--horn-rally", "--run-id", "5"]),
      ["guild", "horn_rally"])
check("modes_from_argv: no mode flags means the roster scan", rg.modes_from_argv(["s.py", "--force-rescan"]), ["guild"])
check("run_id_from_argv reads the id", rg.run_id_from_argv(["s.py", "--guild", "--run-id", "12"]), 12)
check("run_id_from_argv is None for a terminal run", rg.run_id_from_argv(["s.py", "--guild"]), None)

RUN_CHILD = r"""
import os, sys, threading, sqlite3
from pathlib import Path
sys.path.insert(0, 'src')
for _std in (sys.__stdout__, sys.__stderr__):
    _std.reconfigure(encoding='utf-8', errors='replace')
import db, run_guard
tmp = Path(sys.argv[1]); scenario = sys.argv[2]; extra = sys.argv[3:]
db.DB_PATH = tmp / 't.db'
if scenario == 'busy':
    run_guard._is_scraper = lambda p: True
    (tmp / 'scan.lock').write_text('{"pid": %d, "started": "earlier"}' % os.getppid())
def hold_lock(seconds, ready):
    c = sqlite3.connect(tmp / 't.db', isolation_level=None)
    c.execute('BEGIN IMMEDIATE')
    ready.set()
    threading.Event().wait(seconds)
    c.execute('COMMIT')
if scenario == 'locked_start':
    ready = threading.Event()
    threading.Thread(target=hold_lock, args=(7, ready), daemon=True).start()
    ready.wait()
rs = run_guard.begin_run(['scraper.py', *extra], tmp / 'scan.lock', tmp / 'logs')
print('RUN_STARTED_AT ' + rs)
if scenario == 'sysexit':
    with run_guard.record_system_exit():
        sys.exit(2)
if scenario == 'locked_finish':
    ready = threading.Event()
    threading.Thread(target=hold_lock, args=(7, ready), daemon=True).start()
    ready.wait()
if scenario in ('ok', 'dberr', 'locked_finish', 'locked_start'):
    print('Saved to DB as snapshot #7.')
    print('Done. Captured 87 members.')
    print('ARENA: saved 30 entries.')
    run_guard.mode_finished()
elif scenario == 'raise':
    print('Saved to DB as snapshot #7.')
    raise RuntimeError('boom in the guild scan')
elif scenario == 'abort':
    run_guard.set_current_mode('arena', rs)
    print('ARENA: saved 30 entries.')
    run_guard.mode_finished()
    run_guard.set_current_mode('horn_rally', rs)
    def wd():
        run_guard.record_abort('no game progress for 300s')
        sys.stdout.flush()
        os._exit(1)
    threading.Thread(target=wd).start()
    threading.Event().wait(30)
"""

def run_child(scenario, *extra, schema=True, launching=False, ended=False):
    d = tempfile.mkdtemp()
    with sqlite3.connect(Path(d) / "t.db") as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("CREATE TABLE scan_timings (id INTEGER PRIMARY KEY, mode TEXT, status TEXT, duration_ms INTEGER, run_started_at TEXT)")
        if schema:
            c.execute(SCAN_RUNS_SQL)
            if launching:
                c.execute("INSERT INTO scan_runs (run_started_at, origin, channel_id, modes, status) "
                          "VALUES ('2026-12-25T00:00:00.000Z', 'discord', '111', '[\"guild\"]', 'launching')")
                if ended:
                    c.execute("UPDATE scan_runs SET status = 'lost', ended_at = '2026-12-25T00:05:00.000Z', "
                              "error = 'never started', reported_at = '2026-12-25T00:05:01.000Z'")
    r = subprocess.run([sys.executable, "-c", RUN_CHILD, d, scenario, *extra], cwd=ROOT,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    rows = []
    if schema:
        with sqlite3.connect(Path(d) / "t.db") as c:
            c.row_factory = sqlite3.Row
            rows = [dict(x) for x in c.execute("SELECT * FROM scan_runs ORDER BY id")]
    return r, r.stdout.decode("utf-8", errors="replace"), rows, Path(d)

r, out, rows, d = run_child("ok", "--guild", "--arena", "--run-id", "1", launching=True)
row = rows[0] if rows else {}
check("[discord ok] exits 0", r.returncode, 0)
check("[discord ok] adopts the bot's row, no second row", len(rows), 1)
check("[discord ok] status complete", row.get("status"), "complete")
check("[discord ok] pid recorded", bool(row.get("pid")), True)
check("[discord ok] ended_at set", bool(row.get("ended_at")), True)
check("[discord ok] snapshot and member count", (row.get("snapshot_id"), row.get("member_count")), (7, 87))
check("[discord ok] mode results", row.get("mode_results"), '["ARENA: saved 30 entries."]')
check("[discord ok] log file recorded", (row.get("log_file") or "").startswith("scan-"), True)
check("[discord ok] run_started_at shared with the run", "RUN_STARTED_AT " + str(row.get("run_started_at")) in out, True)
check("[discord ok] channel kept", row.get("channel_id"), "111")
check("[discord ok] output lines unchanged", "Saved to DB as snapshot #7." in out and "LOG_FILE: scan-" in out, True)
check("[discord ok] lock released", (d / "scan.lock").exists(), False)

r, out, rows, d = run_child("ok", "--horn-rally")
check("[terminal] one terminal row", [(x["origin"], x["status"], x["modes"]) for x in rows],
      [("terminal", "complete", '["horn_rally"]')])
check("[terminal] channel empty", rows[0]["channel_id"] if rows else "missing", None)

r, out, rows, d = run_child("raise", "--guild")
check("[raise] exits non-zero", r.returncode != 0, True)
check("[raise] snapshot then crash is partial", rows[0]["status"] if rows else None, "partial")
check("[raise] error holds the exception", "boom in the guild scan" in (rows[0]["error"] or "") if rows else False, True)

r, out, rows, d = run_child("abort", "--arena", "--horn-rally")
check("[abort] exits 1", r.returncode, 1)
check("[abort] a finished mode then a watchdog stop is partial", rows[0]["status"] if rows else None, "partial")
check("[abort] modes_finished 1", rows[0]["modes_finished"] if rows else None, 1)
check("[abort] aborted text recorded", rows[0]["aborted"] if rows else None, "horn_rally (no game progress for 300s)")

r, out, rows, d = run_child("busy", "--guild", "--run-id", "1", launching=True)
check("[busy] exits 4", r.returncode, 4)
check("[busy] SCAN_BUSY still printed", "SCAN_BUSY:" in out, True)
check("[busy] the bot's row is finished as busy", (rows[0]["status"], rows[0]["exit_code"]) if rows else None, ("busy", 4))
check("[busy] the reason names the holder", "earlier" in (rows[0]["error"] or "") if rows else False, True)

r, out, rows, d = run_child("dberr", "--guild", schema=False)
check("finish_run swallows a DB error: exit 0", r.returncode, 0)
check("finish_run swallows a DB error: lines still printed", "Done. Captured 87 members." in out, True)

r, out, rows, d = run_child("locked_finish", "--guild", "--run-id", "1", launching=True)
check("[locked finish] exits 0", r.returncode, 0)
check("[locked finish] the row is still finished once the lock clears",
      (rows[0]["status"], rows[0]["snapshot_id"]) if rows else None, ("complete", 7))

r, out, rows, d = run_child("locked_start", "--guild", "--run-id", "1", launching=True)
check("[locked start] exits 0", r.returncode, 0)
check("[locked start] the bot's row is adopted and finished",
      (rows[0]["status"], bool(rows[0]["pid"]), rows[0]["snapshot_id"]) if rows else None, ("complete", True, 7))

r, out, rows, d = run_child("ok", "--guild", "--run-id", "1", launching=True, ended=True)
check("[already lost] a row the bot already ended is left as it was",
      (rows[0]["status"], rows[0]["error"]) if rows else None, ("lost", "never started"))

r, out, rows, d = run_child("sysexit", "--guild", "--run-id", "1", launching=True)
check("[sys.exit] exits 2", r.returncode, 2)
check("[sys.exit] a nonzero exit is recorded as failed, not complete",
      (rows[0]["status"], rows[0]["exit_code"]) if rows else None, ("failed", 2))

# --- importing scraper touches no log or lock -------------------------------------
logs_dir = ROOT / "logs"
before = sorted(p.name for p in logs_dir.glob("*")) if logs_dir.exists() else []
old_log = ROOT / "scraper.log"
old_stat = old_log.stat().st_mtime if old_log.exists() else None
lock_before = (ROOT / "scan.lock").exists()
r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, 'src'); import scraper"],
                   cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
check("importing scraper succeeds", r.returncode, 0)
after = sorted(p.name for p in logs_dir.glob("*")) if logs_dir.exists() else []
check("importing scraper creates no log file", after, before)
check("importing scraper leaves scraper.log alone",
      old_log.stat().st_mtime if old_log.exists() else None, old_stat)
check("importing scraper takes no lock", (ROOT / "scan.lock").exists(), lock_before)

print(f"\n{'All' if not failures else total - failures} of {total} cases passed." if failures else f"\nAll {total} cases passed.")
sys.exit(1 if failures else 0)
