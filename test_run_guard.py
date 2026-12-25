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
