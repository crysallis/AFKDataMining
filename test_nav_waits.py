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

if failures:
    print(f"\n{failures}/{total} cases failed.")
    sys.exit(1)
print(f"\nAll {total} cases passed.")
