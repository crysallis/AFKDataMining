"""Rank-strip reuse: the rank column OCR runs once per scroll stop, not once per frame.
Run: venv/Scripts/python.exe test_rank_strip_cache.py
Plain-script convention (no pytest in this repo). Synthetic frames only; the one
case that reaches the roster vote uses a temp database, never the real guild.db.
"""
import sys
import tempfile
from pathlib import Path
sys.path.insert(0, "src")

import numpy as np

import db
import modes.common as common
from modes.common import RankStripCache, rank_strip_cache, parse_rank_rows, scroll_scan

failures = 0
total = 0


def check(desc, actual, expected):
    global failures, total
    total += 1
    ok = actual == expected
    print(f"[{'PASS' if ok else 'FAIL'}] {desc}: got {actual!r}, expected {expected!r}")
    if not ok:
        failures += 1


_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
db.DB_PATH = Path(_tmp.name) / "test_guild.db"
db.init_db()

HITS = [(100, 1), (349, 2)]


def list_frame():
    img = np.zeros((1920, 1080, 3), dtype=np.uint8)
    for y in range(100, 1900, 249):
        img[y:y + 40, 60:100] = 255
    return img


cache = RankStripCache()
img = list_frame()
check("an empty cache looks up nothing", cache.lookup(img), None)

cache.store(img, HITS)
check("an identical frame reuses the stored hits", cache.lookup(img.copy()), HITS)
check("a frame of another size is never reused", cache.lookup(img[:1000]), None)
check("a list scrolled by one card pitch is never reused", cache.lookup(np.roll(img, 249, axis=0)), None)

one_digit = img.copy()
one_digit[100:130, 60:70] = 0
check("a single changed rank digit is never reused", cache.lookup(one_digit), None)

noisy = img.copy()
noisy[500:505, 60:70] = 120
check("a few noisy pixels still reuse the hits", cache.lookup(noisy), HITS)

cache.clear()
check("clear forgets the stored strip", cache.lookup(img), None)


def counting_strip():
    calls = {"n": 0}

    def fake(image, y_min=0):
        calls["n"] += 1
        return [(100, 1)]
    return fake, calls


saved_strip = common._scan_rank_column
fake, calls = counting_strip()
common._scan_rank_column = fake
try:
    rank_strip_cache.clear()
    parse_rank_rows(img, [], extra_skip={"zz"})
    parse_rank_rows(img.copy(), [], extra_skip={"zz"})
    check("two parses of one settled stop run the strip once", calls["n"], 1)

    rank_strip_cache.clear()
    calls["n"] = 0
    podium = [([[350, 280], [450, 280], [450, 320], [350, 320]], "Alpha", 0.9),
              ([[750, 280], [850, 280], [850, 320], [750, 320]], "Beta", 0.9)]
    parse_rank_rows(img, podium, extra_skip={"zz"})
    parse_rank_rows(img.copy(), podium, extra_skip={"zz"})
    check("a frame showing the podium runs the strip every time", calls["n"], 2)

    rank_strip_cache.clear()
    calls["n"] = 0
    scrolled = np.roll(img, 249, axis=0)
    parse_rank_rows(img, [], extra_skip={"zz"})
    parse_rank_rows(scrolled, [], extra_skip={"zz"})
    check("a new stop (list moved) runs the strip again", calls["n"], 2)

    calls["n"] = 0
    saved_scan = (common.screenshot, common.ocr_image, common.time.sleep)
    common.screenshot = lambda: img
    common.ocr_image = lambda im: []
    common.time.sleep = lambda s: None
    try:
        def run_scan():
            scroll_scan(lambda im, res: (parse_rank_rows(im, res, extra_skip={"zz"}), [])[1], "test",
                        max_scrolls=1, frames_per_stop=1, scroll_fn=lambda: None,
                        require_new=False, no_change_limit=1)
        rank_strip_cache.clear()
        run_scan()
        run_scan()
    finally:
        common.screenshot, common.ocr_image, common.time.sleep = saved_scan
    check("each scroll_scan starts with a cleared cache (no stale hits across scans)", calls["n"], 2)
finally:
    common._scan_rank_column = saved_strip

if failures:
    print(f"\n{failures}/{total} cases failed.")
    sys.exit(1)
print(f"\nAll {total} cases passed.")
