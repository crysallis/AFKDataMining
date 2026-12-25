"""Per-run safety for scraper.py: one log file per scan, one scan at a time,
and a record of which mode a watchdog stopped. Kept apart from scraper.py so
tests can use it without importing the OCR engine."""
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import psutil

LOG_KEEP = 30
BUSY_EXIT_CODE = 4

_current = {"mode": None, "started": None, "run_started_at": None}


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
    sys.stdout = _Tee(sys.__stdout__, fh)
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
    return line
