"""Compare two capture_entries.py outputs.

Usage: venv/Scripts/python.exe ocr_lab/diff_entries.py old.json new.json

Entries are matched by name within each capture label. Prints entries only in one
file and entries whose other fields differ, then both durations. Exits 1 on any
difference, so a speed change that alters what a scan records is caught.
"""
import json
import sys


def load(path):
    data = json.loads(open(path, encoding="utf-8").read())
    return data, {c["label"]: {e["name"]: e for e in c["entries"]} for c in data["captures"]}


def main(old_path, new_path) -> int:
    old, old_caps = load(old_path)
    new, new_caps = load(new_path)
    differences = 0
    for label in sorted(set(old_caps) | set(new_caps)):
        a, b = old_caps.get(label, {}), new_caps.get(label, {})
        for name in sorted(set(a) - set(b)):
            print(f"[{label}] only in old: {name} {a[name]}")
            differences += 1
        for name in sorted(set(b) - set(a)):
            print(f"[{label}] only in new: {name} {b[name]}")
            differences += 1
        for name in sorted(set(a) & set(b)):
            if a[name] != b[name]:
                print(f"[{label}] changed: {name} old={a[name]} new={b[name]}")
                differences += 1
        print(f"[{label}] {len(a)} old entries, {len(b)} new entries")
    print(f"old: {old['seconds']}s ({old['status']})   new: {new['seconds']}s ({new['status']})")
    if old["seconds"]:
        print(f"change: {round((new['seconds'] - old['seconds']) / old['seconds'] * 100, 1)}%")
    print("IDENTICAL" if not differences else f"{differences} DIFFERENCE(S)")
    return 1 if differences else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:3]))
