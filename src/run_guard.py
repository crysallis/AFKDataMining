"""Per-run safety for scraper.py: one log file per scan, one scan at a time,
and a record of which mode a watchdog stopped. Kept apart from scraper.py so
tests can use it without importing the OCR engine."""
import atexit
import json
import logging
import os
import re
import sqlite3
import sys
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import psutil

LOG_KEEP = 30
BUSY_EXIT_CODE = 4

_current = {"mode": None, "started": None, "run_started_at": None}

RESULT_PREFIXES = ("DREAM_REALM", "AFK_STAGES", "ARENA", "SUPREME_ARENA", "HONOR_DUEL", "ARCANE_LAB",
                   "CLASHFRONTS", "GUILD_DUEL", "GUILD_DUEL_DAMAGE", "HORN_RALLY", "MODE_FAILED")
_RESULT_RE = re.compile(rf"^({'|'.join(RESULT_PREFIXES)}):")
_SNAPSHOT_RE = re.compile(r"Saved to DB as snapshot #(\d+)")
_DONE_RE = re.compile(r"Done\. Captured (\d+) members")
TAIL_LINES = 15
WRITE_ATTEMPTS = 4
WRITE_BACKOFF = 2.0

_run = {"id": None, "finished": False, "snapshot_id": None, "member_count": None, "review_names": [],
        "mode_results": [], "modes_finished": 0, "aborted": None, "tail": deque(maxlen=TAIL_LINES)}


class _LineObserver:
    """A Tee sink that hands each complete printed line to observe_line."""
    def __init__(self): self._buf = ""
    def write(self, data):
        self._buf += data
        *lines, self._buf = self._buf.split("\n")
        for line in lines:
            observe_line(line)
    def flush(self): pass


class _Tee:
    def __init__(self, *streams): self.streams = streams
    def write(self, data):
        for s in self.streams: s.write(data)
    def flush(self):
        for s in self.streams: s.flush()
    def fileno(self): return self.streams[0].fileno()


def prune_logs(log_dir: Path, keep: int = LOG_KEEP) -> list[Path]:
    """Delete the oldest scan-*.log files beyond `keep`. Other files are never touched."""
    logs = sorted(Path(log_dir).glob("scan-*.log"))
    doomed = logs[:-keep] if keep > 0 else logs
    for p in doomed:
        try:
            p.unlink()
        except OSError:
            pass
    return doomed


def setup_run_logging(log_dir: Path, now: datetime | None = None) -> Path:
    """Send stdout, stderr and logging to a new logs/scan-YYYYMMDD-HHMMSS.log
    (UTC) as well as the console, after pruning old logs. Prints LOG_FILE: first."""
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    prune_logs(log_dir, LOG_KEEP - 1)
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M%S")
    path = log_dir / f"scan-{stamp}.log"
    fh = open(path, "a", encoding="utf-8", buffering=1)
    sys.stdout = _Tee(sys.__stdout__, fh, _LineObserver())
    sys.stderr = _Tee(sys.__stderr__, fh)
    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
        handlers=[logging.StreamHandler(sys.__stdout__), logging.StreamHandler(fh)],
        force=True,
    )
    print(f"LOG_FILE: {path.name}")
    return path


def _is_scraper(pid: int) -> bool:
    try:
        return any("scraper.py" in part for part in psutil.Process(pid).cmdline())
    except (psutil.Error, OSError):
        return False


def acquire_scan_lock(lock_path: Path, pid: int | None = None, is_scraper=_is_scraper) -> dict | None:
    """Take the lock. Returns None when acquired, or the holder's info when a
    live scraper already holds it. A dead or unrelated PID is a stale lock and
    is replaced. Never probe a PID with os.kill(pid, 0): on Windows it kills it."""
    lock_path = Path(lock_path)
    pid = pid or os.getpid()
    if lock_path.exists():
        try:
            holder = json.loads(lock_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            holder = None
        if holder and holder.get("pid") != pid and psutil.pid_exists(holder.get("pid", -1)) and is_scraper(holder["pid"]):
            return holder
    lock_path.write_text(json.dumps({"pid": pid, "started": datetime.now(timezone.utc).isoformat(timespec="seconds")}),
                         encoding="utf-8")
    return None


def release_scan_lock(lock_path: Path, pid: int | None = None) -> None:
    """Remove the lock only if this process holds it."""
    lock_path = Path(lock_path)
    try:
        holder = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if holder.get("pid") == (pid or os.getpid()):
        try:
            lock_path.unlink()
        except OSError:
            pass


def set_current_mode(mode: str | None, run_started_at: str | None = None) -> None:
    _current["mode"] = mode
    _current["started"] = time.time() if mode else None
    if run_started_at is not None:
        _current["run_started_at"] = run_started_at


def record_abort(reason: str) -> str:
    """Called by a watchdog just before it exits: print MODE_ABORTED and write
    an 'aborted' scan_timings row for whatever was running. Returns the line."""
    mode = _current["mode"] or "guild"
    started = _current["started"]
    elapsed_ms = round((time.time() - started) * 1000) if started else 0
    line = f"MODE_ABORTED: {mode} ({reason})"
    print(line, flush=True)
    if _current["run_started_at"]:
        try:
            from db import log_scan_timing
            log_scan_timing(mode, "aborted", elapsed_ms, _current["run_started_at"])
        except Exception:
            logging.exception("Could not record the aborted mode")
    finish_run(exit_code=1)
    return line


def observe_line(line: str) -> None:
    """Collect what the bot needs from one printed line. Never raises."""
    try:
        line = line.rstrip("\r")
        if not line.strip():
            return
        _run["tail"].append(line)
        if m := _SNAPSHOT_RE.search(line):
            _run["snapshot_id"] = int(m.group(1))
        elif m := _DONE_RE.search(line):
            _run["member_count"] = int(m.group(1))
        elif line.startswith("REVIEW_NAMES:"):
            for name in (n.strip() for n in line[len("REVIEW_NAMES:"):].split(",")):
                if name and name not in _run["review_names"]:
                    _run["review_names"].append(name)
        elif line.startswith("MODE_ABORTED:"):
            _run["aborted"] = line[len("MODE_ABORTED:"):].strip()
        elif _RESULT_RE.match(line):
            _run["mode_results"].append(line.strip())
    except Exception:
        pass


def mode_finished() -> None:
    _run["modes_finished"] += 1


def run_status(snapshot_saved: bool, modes_finished: int, stopped: bool) -> str:
    if not stopped:
        return "complete"
    return "partial" if snapshot_saved or modes_finished else "failed"


def modes_from_argv(argv: list[str]) -> list[str]:
    skip_next = False
    modes = []
    for a in argv[1:]:
        if skip_next:
            skip_next = False
            continue
        if a == "--run-id":
            skip_next = True
            continue
        if a.startswith("--") and not a.startswith("--force"):
            modes.append(a[2:].replace("-", "_"))
    return modes or ["guild"]


def run_id_from_argv(argv: list[str]) -> int | None:
    try:
        return int(argv[argv.index("--run-id") + 1])
    except (ValueError, IndexError):
        return None


def _utc_naive_iso() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def _db_write(fn):
    """Run fn(conn) and commit, retrying while another writer holds the DB lock."""
    import db
    for attempt in range(WRITE_ATTEMPTS):
        try:
            with db._connect() as conn:
                result = fn(conn)
                conn.commit()
                return result
        except sqlite3.OperationalError as e:
            if attempt == WRITE_ATTEMPTS - 1 or not any(w in str(e) for w in ("locked", "busy")):
                raise
            time.sleep(WRITE_BACKOFF)


def start_run(run_id: int | None, modes: list[str], log_file: str | None, pid: int, run_started_at: str) -> int | None:
    """Adopt the bot's row (run_id) or insert a terminal row. Returns the id, or None on a DB error."""
    if run_id is not None:
        _run["id"] = run_id
    try:
        if run_id is not None:
            _db_write(lambda conn: conn.execute(
                "UPDATE scan_runs SET status = 'running', pid = ?, log_file = ?, run_started_at = ? "
                "WHERE id = ? AND ended_at IS NULL", (pid, log_file, run_started_at, run_id)))
            return run_id
        _run["id"] = _db_write(lambda conn: conn.execute(
            "INSERT INTO scan_runs (run_started_at, pid, origin, modes, status, log_file) "
            "VALUES (?, ?, 'terminal', ?, 'running', ?)",
            (run_started_at, pid, json.dumps(modes), log_file)).lastrowid)
        return _run["id"]
    except Exception:
        logging.exception("Could not record the scan run")
        return None


def finish_run(status: str | None = None, exit_code: int | None = None, error: str | None = None) -> None:
    """Write the run's outcome once (the first call wins). Never raises."""
    if _run["finished"] or _run["id"] is None:
        return
    _run["finished"] = True
    try:
        stopped = exit_code not in (None, 0)
        final = status or run_status(_run["snapshot_id"] is not None, _run["modes_finished"], stopped)
        values = (_utc_naive_iso(), final, exit_code if exit_code is not None else 0, _run["snapshot_id"],
                  _run["member_count"], json.dumps(_run["review_names"]), json.dumps(_run["mode_results"]),
                  _run["modes_finished"], _run["aborted"], (error or None) and str(error)[:1000],
                  "\n".join(_run["tail"]), _run["id"])
        _db_write(lambda conn: conn.execute(
            "UPDATE scan_runs SET ended_at = ?, status = ?, exit_code = ?, snapshot_id = ?, member_count = ?, "
            "review_names = ?, mode_results = ?, modes_finished = ?, aborted = ?, error = ?, output_tail = ? "
            "WHERE id = ? AND ended_at IS NULL", values))
    except Exception:
        try:
            logging.exception("Could not finish the scan run record")
        except Exception:
            pass


@contextmanager
def record_system_exit():
    """sys.exit skips sys.excepthook, so record its code before the atexit hook would call it complete."""
    try:
        yield
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        finish_run(exit_code=code, error=None if code == 0 else f"exited with code {code}")
        raise


def _install_excepthook() -> None:
    previous = sys.excepthook
    def hook(exc_type, exc, tb):
        finish_run(exit_code=1, error=f"{exc_type.__name__}: {exc}")
        previous(exc_type, exc, tb)
    sys.excepthook = hook


def begin_run(argv: list[str], lock_path: Path, log_dir: Path) -> str:
    """Everything a real scraper run does before scanning: the lock (or a busy
    exit), the run's log file and its scan_runs row, and the exit hooks that
    finish the row. Returns run_started_at, shared with scan_timings."""
    run_id = run_id_from_argv(argv)
    modes = modes_from_argv(argv)
    run_started_at = _utc_naive_iso()
    holder = acquire_scan_lock(lock_path, is_scraper=_is_scraper)
    if holder:
        reason = f"another scan (pid {holder.get('pid')}) started {holder.get('started')}"
        print(f"SCAN_BUSY: {reason}", flush=True)
        start_run(run_id, modes, None, os.getpid(), run_started_at)
        finish_run(status="busy", exit_code=BUSY_EXIT_CODE, error=reason)
        sys.exit(BUSY_EXIT_CODE)
    atexit.register(release_scan_lock, lock_path)
    path = setup_run_logging(log_dir)
    start_run(run_id, modes, path.name, os.getpid(), run_started_at)
    atexit.register(finish_run)
    _install_excepthook()
    set_current_mode(None, run_started_at)
    return run_started_at
