"""Navigation wait helpers in nav.py: real-clock stillness wait, arrival wait,
tap-to-reach, and the OCR-tap timeout mode.
Run: venv/Scripts/python.exe test_nav_waits.py
Plain-script convention (no pytest in this repo). Fake screenshots and clocks only.
"""
import sys
sys.path.insert(0, "src")

import numpy as np

import nav

failures = 0
total = 0


def check(desc, actual, expected):
    global failures, total
    total += 1
    ok = actual == expected
    print(f"[{'PASS' if ok else 'FAIL'}] {desc}: got {actual!r}, expected {expected!r}")
    if not ok:
        failures += 1


def frame(value):
    return np.full((20, 20, 3), value % 250, dtype=np.uint8)


class Clock:
    def __init__(self):
        self.t = 0.0

    def sleep(self, s):
        self.t += s

    def now(self):
        return self.t


def moving_shots(clock, cost):
    state = {"n": 0}

    def shot():
        state["n"] += 1
        clock.t += cost
        return frame(state["n"] * 40)
    return shot, state


def still_shots(clock, cost, value=7):
    state = {"n": 0}

    def shot():
        state["n"] += 1
        clock.t += cost
        return frame(value)
    return shot, state


c = Clock()
shot, state = moving_shots(c, 1.0)
last = nav._wait_until_stable(timeout=4.0, poll=0.4, screenshot_fn=shot, sleep_fn=c.sleep, clock_fn=c.now)
check("slow screenshots: a 4s timeout stops after about 4 real seconds", c.now() <= 5.5, True)
check("slow screenshots: no more than 5 screenshots taken", state["n"] <= 5, True)
check("a timed-out wait returns the last frame", int(last[0, 0, 0]), (state["n"] * 40) % 250)

c = Clock()
shot, state = still_shots(c, 1.0)
nav._wait_until_stable(timeout=4.0, poll=0.4, screenshot_fn=shot, sleep_fn=c.sleep, clock_fn=c.now)
check("a still screen returns after two screenshots", state["n"], 2)

c = Clock()
shot, state = still_shots(c, 0.5, value=99)
saved = (nav.screenshot, nav.time.sleep)
nav.screenshot = shot
nav.time.sleep = c.sleep
try:
    result = nav._wait_until_stable()
finally:
    nav.screenshot, nav.time.sleep = saved
check("default hooks resolve at call time (existing call sites keep working)", int(result[0, 0, 0]), 99)

class CountingClock(Clock):
    def __init__(self):
        super().__init__()
        self.sleeps = 0

    def sleep(self, s):
        self.sleeps += 1
        super().sleep(s)


def at_value(target):
    return lambda s: int(s[0, 0, 0]) == target


c = CountingClock()
shot, state = moving_shots(c, 0.5)
got, arrived = nav._wait_until_arrived(at_value(120), screenshot_fn=shot, sleep_fn=c.sleep, clock_fn=c.now)
check("arrival wait returns the frame where the target showed", (int(got[0, 0, 0]), arrived), (120, True))
check("arrival wait stops polling at the third screenshot", (state["n"], c.sleeps), (3, 2))

c = CountingClock()
shot, state = still_shots(c, 0.5, value=120)
got, arrived = nav._wait_until_arrived(at_value(120), screenshot_fn=shot, sleep_fn=c.sleep, clock_fn=c.now)
check("already there: one screenshot, no sleep", (arrived, state["n"], c.sleeps), (True, 1, 0))

c = CountingClock()
shot, state = moving_shots(c, 1.0)
got, arrived = nav._wait_until_arrived(at_value(9999), timeout=4.0, poll=0.3,
                                       screenshot_fn=shot, sleep_fn=c.sleep, clock_fn=c.now)
check("never arrives: gives up with (last frame, False)", (int(got[0, 0, 0]), arrived), ((state["n"] * 40) % 250, False))
check("never arrives: bounded by the cap plus one poll and one screenshot", c.now() <= 5.5, True)


def run_tap_to_reach(is_there, shots_after_tap, **kwargs):
    taps, progress = [], []
    state = {"tapped": False, "after": 0, "shots": 0}

    def shot():
        state["shots"] += 1
        if not state["tapped"]:
            return frame(10)
        state["after"] += 1
        return shots_after_tap(state["after"])

    saved = (nav.screenshot, nav.tap, nav.time.sleep, nav.mark_progress, nav._dismiss_popup)
    nav.screenshot = shot
    nav.tap = lambda x, y: (taps.append((x, y)), state.__setitem__("tapped", True))
    nav.time.sleep = lambda s: None
    nav.mark_progress = lambda: progress.append(1)
    nav._dismiss_popup = lambda s: False
    try:
        result = nav._tap_to_reach(lambda s: (100, 200), is_there, "test", None, **kwargs)
    finally:
        nav.screenshot, nav.tap, nav.time.sleep, nav.mark_progress, nav._dismiss_popup = saved
    return result, taps, progress, state["shots"]


result, taps, progress, shots = run_tap_to_reach(at_value(120), lambda n: frame(n * 40))
check("tap-to-reach returns True on an animated screen that arrives", result, True)
check("tap-to-reach tapped the located point once", taps, [(100, 200)])
check("tap-to-reach credits progress once", len(progress), 1)
check("tap-to-reach did not wait for stillness (1 before + 3 polling screenshots)", shots, 4)

result, taps, progress, shots = run_tap_to_reach(at_value(9999), lambda n: frame(10), attempts=2, arrive_timeout=0.0)
check("target never arrives: tap-to-reach returns False after its attempts", (result, len(taps)), (False, 2))
check("target never arrives: no progress credited", len(progress), 0)

TARGET_BOX = [[100, 200], [200, 200], [200, 240], [100, 240]]


def run_ocr_tap(appears_on_call, **kwargs):
    c = Clock()
    taps = []
    state = {"ocr": 0}

    def ocr_fn(img):
        state["ocr"] += 1
        if state["ocr"] >= appears_on_call:
            return [(TARGET_BOX, "Horn Rally", 0.9)]
        return []

    def shot():
        c.t += 0.7
        return frame(10)

    saved = (nav.screenshot, nav.tap, nav.time.sleep, nav.time.monotonic)
    nav.screenshot = shot
    nav.tap = lambda x, y: taps.append((x, y))
    nav.time.sleep = c.sleep
    nav.time.monotonic = c.now
    try:
        result = nav._ocr_tap_text(ocr_fn, "Horn Rally", "test", **kwargs)
    finally:
        nav.screenshot, nav.tap, nav.time.sleep, nav.time.monotonic = saved
    return result, taps, state["ocr"], c.now()


result, taps, ocr_calls, elapsed = run_ocr_tap(4, timeout=8.0)
check("timeout mode keeps polling until the target shows and taps its center", (result, taps), (True, [(150, 220)]))
check("timeout mode took exactly the OCR calls needed", ocr_calls, 4)

result, taps, ocr_calls, elapsed = run_ocr_tap(999, timeout=2.0)
check("timeout mode gives up when the target never shows", (result, taps), (False, []))
check("timeout mode is bounded by the timeout plus one try", elapsed <= 3.5, True)

result, taps, ocr_calls, elapsed = run_ocr_tap(999, attempts=3)
check("without a timeout the attempt count still rules (3 OCR calls, False)", (result, ocr_calls), (False, 3))

import ast

tree = ast.parse(open("src/nav.py", encoding="utf-8").read())


def calls_named(node, name):
    return any(isinstance(n, ast.Call) and getattr(n.func, "id", None) == name for n in ast.walk(node))


offenders = []
for node in ast.walk(tree):
    for field in ("body", "orelse", "finalbody"):
        stmts = getattr(node, field, None)
        if not isinstance(stmts, list):
            continue
        for first, second in zip(stmts, stmts[1:]):
            if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Call)
                    and getattr(first.value.func, "id", None) == "_wait_until_stable"
                    and calls_named(second, "_ocr_tap_text")):
                offenders.append(first.lineno)
check("no bare _wait_until_stable() is directly followed by an _ocr_tap_text step", offenders, [])

import inspect

c = Clock()
shot, state = moving_shots(c, 1.0)
nav._wait_until_stable(screenshot_fn=shot, sleep_fn=c.sleep, clock_fn=c.now)
check("the default stillness cap is about 8 real seconds", 8.0 <= c.now() <= 9.5, True)
check("the default arrival cap of tap-to-reach is 10 seconds",
      inspect.signature(nav._tap_to_reach).parameters["arrive_timeout"].default, 10.0)


def run_midload():
    script = [10, 50, 50, 50, 50, 60, 120]
    state = {"i": 0}
    taps = []
    c = Clock()

    def shot():
        value = script[min(state["i"], len(script) - 1)]
        state["i"] += 1
        c.t += 1.0
        return frame(value)

    value_of = lambda s: int(s[0, 0, 0])
    saved = (nav.screenshot, nav.tap, nav.time.sleep, nav.time.monotonic, nav.mark_progress, nav._dismiss_popup)
    nav.screenshot = shot
    nav.tap = lambda x, y: taps.append((x, y))
    nav.time.sleep = c.sleep
    nav.time.monotonic = c.now
    nav.mark_progress = lambda: None
    nav._dismiss_popup = lambda s: False
    try:
        result = nav._tap_to_reach(lambda s: (100, 200) if value_of(s) in (10, 60) else None,
                                   lambda s: value_of(s) == 120, "test", None, attempts=3, arrive_timeout=2.0)
    finally:
        (nav.screenshot, nav.tap, nav.time.sleep, nav.time.monotonic,
         nav.mark_progress, nav._dismiss_popup) = saved
    return result, taps


result, taps = run_midload()
check("a load that outlasts the arrival cap is re-polled, not abandoned", result, True)
check("the button is tapped again once the screen shows it", taps, [(100, 200), (100, 200)])

banner_timeouts = []
for node in ast.walk(tree):
    if (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_ocr_tap_text"
            and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and node.args[1].value == "Horn Rally"):
        banner_timeouts += [k.value.value for k in node.keywords if k.arg == "timeout"]
check("the Horn Rally banner search waits at least 12s (a miss means 'not active')",
      [t >= 12.0 for t in banner_timeouts], [True])

if failures:
    print(f"\n{failures}/{total} cases failed.")
    sys.exit(1)
print(f"\nAll {total} cases passed.")
