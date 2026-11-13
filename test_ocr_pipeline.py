"""scroll_scan parses frames on a background worker while the swipe settles.
Run: venv/Scripts/python.exe test_ocr_pipeline.py
Plain-script convention (no pytest in this repo). Fake screenshots and an in-memory
OCR only; the roster vote uses a temp database, never the real guild.db.
"""
import sys
import tempfile
import threading
from pathlib import Path
sys.path.insert(0, "src")

import numpy as np

import db
import modes.common as common
from modes.common import scroll_scan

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

NAMES = ["zero", "alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf",
         "hotel", "india", "juliet", "kilo", "lima", "mike", "november"]


def index_of(im):
    return int(im[0, 0, 1])


def default_parse(im, res):
    i = index_of(im)
    return [{"name": NAMES[i], "rank": i}]


def run_scan(parse_fn=default_parse, still=False, shot_hook=None, scroll_fn=None, **kw):
    state = {"i": 0, "scrolls": 0}

    def shot():
        state["i"] += 1
        i = state["i"]
        if shot_hook:
            shot_hook(i)
        a = np.zeros((20, 20, 3), dtype=np.uint8)
        a[:, :, 0] = 7 if still else (i * 40) % 250
        a[:, :, 1] = i % 250
        return a

    def scroll():
        state["scrolls"] += 1
        if scroll_fn:
            scroll_fn()

    saved = (common.screenshot, common.ocr_image, common.time.sleep, common.get_engine_v5)
    common.screenshot = shot
    common.ocr_image = lambda im: []
    common.time.sleep = lambda s: None
    common.get_engine_v5 = lambda: None
    options = dict(max_scrolls=3, frames_per_stop=2, require_new=False, no_change_limit=5)
    options.update(kw)
    try:
        result = scroll_scan(parse_fn, "test", scroll_fn=scroll, **options)
    finally:
        common.screenshot, common.ocr_image, common.time.sleep, common.get_engine_v5 = saved
    return result, state


result, state = run_scan()
check("a plain 3-stop, 2-frame scan votes the same entries as the synchronous path did",
      result,
      [{"name": "alpha", "rank": 1}, {"name": "bravo", "rank": 2}, {"name": "delta", "rank": 4},
       {"name": "echo", "rank": 5}, {"name": "golf", "rank": 7}, {"name": "hotel", "rank": 8}])

from modes.ocr_pipeline import OcrPipeline

order = []
pipe = OcrPipeline(lambda img: (order.append(img), img)[1])
futures = [pipe.submit(n) for n in range(5)]
check("the pipeline returns results in submission order", [f.result() for f in futures], [0, 1, 2, 3, 4])
check("the pipeline runs jobs in submission order", order, [0, 1, 2, 3, 4])
pipe.close()


class RecordingPipeline(OcrPipeline):
    submitted = []

    def submit(self, img):
        future = super().submit(img)
        RecordingPipeline.submitted.append(future)
        return future


def run_recorded(**kw):
    RecordingPipeline.submitted = []
    saved = common.OcrPipeline
    common.OcrPipeline = RecordingPipeline
    try:
        return run_scan(**kw), list(RecordingPipeline.submitted)
    finally:
        common.OcrPipeline = saved


def boom(im, res):
    if index_of(im) >= 4:
        raise ValueError("boom")
    return default_parse(im, res)


for label, extra in (("without a hook", {}), ("with a hook", {"on_stop": lambda img, ents: None})):
    raised = None
    try:
        run_scan(boom, **extra)
    except ValueError as e:
        raised = str(e)
    check(f"a parse error is raised in the scan thread ({label})", raised, "boom")

(result, state), submitted = run_recorded(still=True, frames_per_stop=1, no_change_limit=1, max_scrolls=5)
check("an unchanged screen ends the scan after one stop", state["scrolls"], 1)
check("the stop still queued at the end is drained and recorded", [e["name"] for e in result], ["alpha"])
check("every submitted frame finished", all(f.done() for f in submitted), True)


def same(im, res):
    return [{"name": "same"}]


(result, state), submitted = run_recorded(parse_fn=same, require_new=True, max_scrolls=20, frames_per_stop=1)
check("deferred: the no-new stop runs one stop late (6 scrolls, 6 frames parsed)", (state["scrolls"], len(submitted)), (6, 6))

(result, state), submitted = run_recorded(parse_fn=same, require_new=True, max_scrolls=20, frames_per_stop=1,
                                          on_stop=lambda img, ents: None)
check("hooked: the no-new stop still ends before its scroll (5 scrolls, 6 frames parsed)", (state["scrolls"], len(submitted)), (5, 6))

events = []


def hooked_parse(im, res):
    return default_parse(im, res)


run_scan(hooked_parse, on_stop=lambda img, ents: events.append(("hook", sorted(e["name"] for e in ents))),
         scroll_fn=lambda: events.append(("scroll",)))
check("hooked: each stop's hook runs before that stop's scroll",
      [e[0] for e in events], ["hook", "scroll"] * 3)
check("hooked: each hook sees exactly its own stop's entries",
      [e[1] for e in events if e[0] == "hook"],
      [["alpha", "bravo"], ["delta", "echo"], ["golf", "hotel"]])

scrolled = threading.Event()
outcome = {}


def waits_for_scroll(im, res):
    if "released" not in outcome:
        outcome["released"] = scrolled.wait(timeout=3.0)
    return default_parse(im, res)


run_scan(waits_for_scroll, frames_per_stop=1, max_scrolls=2, scroll_fn=scrolled.set)
check("deferred: a stop's parse is still running when its scroll starts (OCR overlaps the swipe)",
      outcome["released"], True)

second_shot = threading.Event()
outcome = {}


def waits_for_second_frame(im, res):
    if "released" not in outcome:
        outcome["released"] = second_shot.wait(timeout=3.0)
    return default_parse(im, res)


run_scan(waits_for_second_frame, frames_per_stop=2, max_scrolls=1, on_stop=lambda img, ents: None,
         shot_hook=lambda i: second_shot.set() if i == 2 else None)
check("hooked: frame 1's parse overlaps frame 2's capture",
      outcome["released"], True)

if failures:
    print(f"\n{failures}/{total} cases failed.")
    sys.exit(1)
print(f"\nAll {total} cases passed.")
