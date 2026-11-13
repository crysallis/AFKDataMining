"""Run one scan mode without saving, and record what its scroll pass produced.

Usage: venv/Scripts/python.exe ocr_lab/capture_entries.py <mode> [--force] [--src DIR] [--out FILE]

Replaces the mode's resolve_entries with a recorder and every save_* in the mode
module with a no-op, then runs scan() against the live emulator. The JSON holds the
entries the scroll pass returned (before name resolution) and the wall-clock seconds,
so two runs of the same mode on old and new code can be compared with diff_entries.py.
--src points at another checkout's src folder (default: this repo), which is how the
same harness drives the code from before a change. The real guild.db is always used
for roster lookups. Modes with an on_stop ID hook still write name corrections and
User IDs exactly as a normal scan does. Needs BlueStacks up and no scan running.
"""
import argparse
import importlib
import inspect
import json
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REAL_DB = Path(r"C:\vscode\AFKDataMining\guild.db")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--src", default=str(ROOT / "src"))
    ap.add_argument("--out")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", stream=sys.stdout)
    sys.path.insert(0, args.src)
    import db
    db.DB_PATH = REAL_DB
    from device import ensure_resolution, mark_activity

    mod = importlib.import_module(f"modes.{args.mode}")
    captures = []

    def record(entries, label):
        captures.append({"label": label, "entries": entries})
        return []

    mod.resolve_entries = record
    for name in dir(mod):
        if name.startswith("save_") and callable(getattr(mod, name)):
            setattr(mod, name, lambda *a, **k: 0)

    mark_activity()
    ensure_resolution()
    kwargs = {"force": True} if args.force and "force" in inspect.signature(mod.scan).parameters else {}
    start = time.perf_counter()
    status = mod.scan(**kwargs)
    seconds = round(time.perf_counter() - start, 1)

    out = Path(args.out) if args.out else ROOT / "ocr_lab" / "data" / f"{args.mode}_{int(time.time())}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"mode": args.mode, "src": args.src, "status": status, "seconds": seconds,
                               "captures": captures}, indent=1), encoding="utf-8")
    print(f"CAPTURE: {args.mode} {status} in {seconds}s, {sum(len(c['entries']) for c in captures)} entries -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
