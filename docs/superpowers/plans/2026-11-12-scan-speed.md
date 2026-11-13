# Scan Speed Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Cut scan wall-clock time without changing what any scan records: real-clock navigation waits, arrival-based waits, one rank-strip OCR per stop, and OCR that runs while the swipe settles.

**Architecture:** Five independent, separately revertable code changes (Tasks 1 to 5), then live A/B verification and docs (Task 6). Nav changes live in `src/nav.py`. Scroll changes live in `src/modes/common.py` plus one small new module `src/modes/ocr_pipeline.py`. Every changed behavior takes injectable clocks/screenshots so tests use fakes, in this repo's plain-script style.

**Tech Stack:** Python 3.12 (venv), numpy, OpenCV, `concurrent.futures`, plain-script tests run with `venv/Scripts/python.exe test_x.py` from the repo root (no pytest in this repo).

**Spec:** `docs/superpowers/specs/2026-11-12-scan-speed-design.md`

## Global Constraints

- No em dashes anywhere (use `·` or `...`). No unnecessary comments in code.
- Tests are plain scripts at the repo root with a `check(desc, actual, expected)` helper, `sys.path.insert(0, "src")`, exit code 1 on any failure. Copy the helper block from `test_scroll_settle.py`. Tests never touch the real `guild.db` (reassign `db.DB_PATH` to a temp file if a test needs the DB).
- Never crop the rank strip: `_scan_rank_column(img, y_min=0)` stays exactly as called (`common.py:137-141`, cropping at y=614 dropped the #1 gold badge).
- Do not change swipe distances or durations, `frames_per_stop` defaults, OCR models, or the screenshot capture method.
- Wall-clock cap for arrival waits: 4.0s (my call in the spec). Each change is its own commit; any entry difference in Task 6 reverts that commit.
- Commit gating: run the test, check the exit code (`echo $?` must print 0), then commit. Blank line before the `Co-Authored-By` trailer. Do not bypass hooks. Update `CLAUDE.md` and `README.md` in the same commit that changes behavior they describe.
- The repo is public: never commit frames or JSON containing member names (`debug_*.png` is gitignored; `ocr_lab/data/` is ignored).

## Review Focus

- A background parse raises mid-scan: the scan must raise it in the scan thread, not swallow it and return partial data (Task 5).
- `scroll_scan` ends early (`no_new` break, `no_change_limit`, `max_scrolls`) with parses still queued: every submitted frame's result must still be recorded (Task 5).
- A slow screenshot (1s each) under `_wait_until_stable(timeout=4.0)`: total time must be about the cap, not 10 polls (Task 1).
- An arrival target that never appears: the wait returns `(last_frame, False)` within the cap and `_tap_to_reach` takes its existing "target not reached" branch (Task 2).
- Strip reuse after a scroll, after a one-digit rank change, and across two scans in one process: it must recompute, never return stale hits (Task 4).

## File Structure

- Modify `src/nav.py`: `_wait_until_stable`, new `_wait_until_arrived`, `_tap_to_reach`, `_ocr_tap_text`, OCR-tap chains.
- Modify `src/modes/common.py`: new `RankStripCache` + module `rank_strip_cache`, `parse_rank_rows`, `scroll_scan`.
- Create `src/modes/ocr_pipeline.py`: `OcrPipeline` (one background worker, FIFO).
- Create `test_nav_waits.py`, `test_rank_strip_cache.py`, `test_ocr_pipeline.py`.
- Create `ocr_lab/capture_entries.py`, `ocr_lab/diff_entries.py` (live A/B harness, no DB writes from the capture itself).

---

### Task 0: Baseline

- [ ] **Step 1:** From the repo root run every plain-script test except the live-device one and record which fail before any change:
  `for f in $(ls test_*.py | grep -v test_rank_scan); do venv/Scripts/python.exe $f > /dev/null 2>&1 || echo "FAIL $f"; done`
  Expected: either no output or a short known list. Write the list into the first commit message body so later runs compare against it.

---

### Task 1: `_wait_until_stable` uses a real clock

**Files:**
- Modify: `src/nav.py:140-153`
- Create: `test_nav_waits.py`

**Interfaces:**
- Produces: `_wait_until_stable(timeout: float = 4.0, poll: float = 0.4, *, screenshot_fn=None, sleep_fn=None, clock_fn=None) -> np.ndarray`. A `None` hook resolves at call time to `screenshot`, `time.sleep`, `time.monotonic`, so existing monkeypatching and every existing call site keep working unchanged.

- [ ] **Step 1: Write the failing tests** in `test_nav_waits.py` using a shared fake `Clock` (`.now()`, `.sleep(s)` advancing it) and a fake screenshot that advances the clock by 1.0 per call:
  - `check("slow screenshots: a 4s timeout stops after about 4 real seconds", clock.now() <= 5.5, True)` with frames that always differ.
  - `check("slow screenshots: no more than 5 screenshots taken", calls, <= 5)` (was about 10).
  - `check("a still screen returns after two screenshots", calls, 2)`.
  - `check("returns the last frame", int(result[0, 0, 0]), <last value>)`.
- [ ] **Step 2:** Run `venv/Scripts/python.exe test_nav_waits.py`. Expected: FAIL (unknown keyword args).
- [ ] **Step 3:** Implement: track `start = clock_fn()` and loop `while clock_fn() - start < timeout`, still sleeping `poll` and comparing with `screen_changed`. Return the stable frame as soon as two consecutive frames match, else the last frame at the cap.
- [ ] **Step 4:** Run the test. Expected: all PASS, exit 0.
- [ ] **Step 5: Commit** `fix: _wait_until_stable timeout counts real time, not just its sleeps` (include the Task 0 baseline note in the body).

---

### Task 2: Arrival wait in `_tap_to_reach`

**Files:**
- Modify: `src/nav.py` (`_tap_to_reach` at line 209; add `_wait_until_arrived` next to `_wait_until_stable`)
- Test: `test_nav_waits.py`

**Interfaces:**
- Consumes: Task 1's `_wait_until_stable`.
- Produces: `_wait_until_arrived(is_there: Callable[[np.ndarray], bool], timeout: float = 4.0, poll: float = 0.3, *, screenshot_fn=None, sleep_fn=None, clock_fn=None) -> tuple[np.ndarray, bool]` (always takes at least one screenshot; returns `(frame, True)` the moment `is_there(frame)`; `(last_frame, False)` once `clock_fn() - start >= timeout`). And `_tap_to_reach(locate, is_there, label, fallback_xy, attempts=5, arrive_timeout: float = 4.0) -> bool`.

- [ ] **Step 1: Write failing tests:**
  - arrives on the 3rd frame: `(frame3, True)`, 3 screenshots, 2 sleeps.
  - already there on the first frame: 1 screenshot, 0 sleeps.
  - never arrives with 1s screenshots, timeout 4.0: returns `(last, False)`, elapsed `<= 5.5`.
  - `_tap_to_reach` with monkeypatched `nav.screenshot`/`nav.tap`/`nav.time.sleep` and an animated (always changing) screen whose `is_there` flips true after the tap: returns True, taps once, and does NOT wait for stillness (screenshots consumed = 1 initial + polls until arrival).
  - `_tap_to_reach` with a target that never arrives and `arrive_timeout=0.0, attempts=2`: returns False after exactly 2 taps (existing "not reached" branches intact).
- [ ] **Step 2:** Run; expected FAIL.
- [ ] **Step 3:** Implement `_wait_until_arrived`. In `_tap_to_reach` replace `after = _wait_until_stable()` with `after, arrived = _wait_until_arrived(is_there, timeout=arrive_timeout)`; on `arrived` take the existing success path (log, `mark_progress()`, return True); otherwise fall through to the existing `screen_changed(before, after)` diagnostics unchanged.
- [ ] **Step 4:** Run; expected all PASS, exit 0.
- [ ] **Step 5: Commit** `perf: tap-to-reach polls for the target instead of waiting for stillness`.

---

### Task 3: OCR-tap chains wait for their next target

**Files:**
- Modify: `src/nav.py` (`_ocr_tap_text` at line 375, then the chains)
- Test: `test_nav_waits.py`

**Interfaces:**
- Consumes: Task 1's real-clock `time.monotonic` use pattern.
- Produces: `_ocr_tap_text(ocr_fn, target, label, threshold=0.75, attempts=5, scroll_between=False, timeout: float | None = None) -> bool`. When `timeout` is given, retry (screenshot + OCR, 0.3s sleep between tries) until the target is matched or `time.monotonic()` passes `timeout` seconds, ignoring `attempts`. When `None`, behavior is exactly as today.

- [ ] **Step 1: Write failing tests** (fake `ocr_fn` returning `[]` for the first N calls, then one block matching the target; patch `nav.screenshot`, `nav.tap`, `nav.time.sleep`, `nav.time.monotonic`):
  - `timeout=8.0`, target appears on the 4th OCR call: returns True, one tap at the block's center, no more than 4 OCR calls.
  - `timeout=2.0`, target never appears: returns False and the fake clock advanced at most about `timeout` plus one try.
  - `timeout=None` with `attempts=3`: unchanged (3 OCR calls, False).
  - AST guard: parse `src/nav.py` and fail if any statement list contains a bare `_wait_until_stable(...)` call statement immediately followed by a statement containing an `_ocr_tap_text(...)` call.
- [ ] **Step 2:** Run; expected FAIL.
- [ ] **Step 3:** Implement the `timeout` mode in `_ocr_tap_text`. Then find every offending pair with `grep -n -A3 "_wait_until_stable()" src/nav.py` (chains in `navigate_to_mode`, `navigate_to_clashfronts_signups`, `navigate_to_horn_rally_rankings`, the Guild Duel Elite Duelers / Battle Report / hall sign / Details chains, and any other the AST test names): delete the bare wait and pass `timeout=8.0` (my call, close to the old worst case) to the following `_ocr_tap_text`. Waits followed by template checks, and the last wait before a scan reads its list, stay as `_wait_until_stable`.
- [ ] **Step 4:** Run `test_nav_waits.py`; expected all PASS including the AST guard.
- [ ] **Step 5: Commit** `perf: OCR-tap navigation chains wait for the next target, not for stillness`.

---

### Task 4: Rank strip once per stop

**Files:**
- Modify: `src/modes/common.py` (`parse_rank_rows` strip call at line 147, `scroll_scan._one_pass` start)
- Create: `test_rank_strip_cache.py`

**Interfaces:**
- Produces in `common.py`:
  `class RankStripCache` with `__init__(self, pixel_delta: int = 30, max_changed_px: int = 200)`, `lookup(self, img: np.ndarray) -> list[tuple[int, int]] | None`, `store(self, img: np.ndarray, hits: list[tuple[int, int]]) -> None`, `clear(self) -> None`; module-level `rank_strip_cache = RankStripCache()`. `lookup` compares `img[:, 40:150]` to the stored strip and returns the stored hits only if the shapes match and the number of pixels whose max channel difference exceeds `pixel_delta` is `<= max_changed_px`; else `None`. (Defaults are my starting values; tune against live frames in Task 6.)

- [ ] **Step 1: Write failing tests** in `test_rank_strip_cache.py`:
  - identical image: `lookup` returns the stored hits; a different-shape image returns `None`.
  - shift the strip content by 249px (one card pitch): `None`.
  - change one rank digit (about 10x30px block): `None` (set `max_changed_px` low enough to make this true, assert it).
  - `parse_rank_rows` integration with `common._scan_rank_column` monkeypatched to count calls and `rank_strip_cache.clear()` first: two calls with the same image and empty `ocr_results` give 1 strip call.
  - podium frame (two name blocks at the same y with x spread over 350, in the top 45% of the image, both `cx > 220`): two calls give 2 strip calls.
  - `rank_strip_cache.clear()` is called at the start of each `scroll_scan` pass: run a fake `scroll_scan` twice and assert the second run's first frame triggers a strip call.
- [ ] **Step 2:** Run; expected FAIL.
- [ ] **Step 3:** Implement `RankStripCache`. In `parse_rank_rows` replace the `_scan_rank_column(img, y_min=0)` loop source with: `hits = None if _podium_y else rank_strip_cache.lookup(img)`; if `hits is None`, `hits = _scan_rank_column(img, y_min=0)` then `rank_strip_cache.store(img, hits)`; iterate `hits`. Call `rank_strip_cache.clear()` at the start of `_one_pass`. Leave the direct `_scan_rank_column` call inside the tap-all hook (`common.py:768`) alone.
- [ ] **Step 4:** Run `test_rank_strip_cache.py` and `test_scroll_settle.py`; expected all PASS.
- [ ] **Step 5: Commit** `perf: run the rank strip OCR once per scroll stop, never on podium frames`.

---

### Task 5: OCR while the swipe settles

**Files:**
- Create: `src/modes/ocr_pipeline.py`
- Modify: `src/modes/common.py` (`scroll_scan._one_pass`)
- Create: `test_ocr_pipeline.py`

**Interfaces:**
- Produces: `class OcrPipeline` with `__init__(self, work_fn: Callable[[np.ndarray], list[dict]])`, `submit(self, img: np.ndarray) -> concurrent.futures.Future`, `close(self) -> None` (waits for the running job, cancels queued ones). One worker thread, FIFO, so results come back in submission order. `work_fn` in `scroll_scan` is `lambda img: parse_fn(img, ocr_image(img))`.

Behavior of `_one_pass` (the one algorithm the signatures do not determine):
1. Each frame is captured as today, then `pipeline.submit(img)` instead of parsing inline.
2. Accounting (extend `all_observations`, count `new` keys, `mark_progress()` when `new`, the `require_new`/`no_new >= 5` check) runs when a stop's futures are collected, in frame order. A future's `.result()` re-raises worker errors in the scan thread.
3. `deferred = on_stop is None`. Not deferred (hook modes): collect this stop's futures before calling `on_stop`, as today. Frame 1's parse overlaps frame 2's 0.4s sleep and screenshot.
4. Deferred (no-hook modes): scroll and settle right after submitting; collect the previous stop's futures at the top of the next iteration. A `no_new` break therefore lands one stop late (accepted in the spec).
5. After the loop ends by any path (break, `max_scrolls`, `no_change_limit`, exception), collect every still-pending stop (accounting only, no more breaks) and `pipeline.close()` in a `finally`. Drain before returning, before `reentry_fn`, and before `_vote_entries`.
6. Engines are initialized before the first `submit`: call `get_engine_v5()` once at the start of `scroll_scan`.
7. Keep Task 4's `rank_strip_cache.clear()` at the start of `_one_pass`.

- [ ] **Step 1: Write failing tests** in `test_ocr_pipeline.py` (fake screenshots as distinct arrays, fake `parse_fn` returning entries keyed by image value, patch `common.screenshot`, `common.ocr_image`, `common.time.sleep`, `common.wait_until_settled` the way `test_scroll_settle.py` does):
  - `OcrPipeline` returns results in submission order for 5 submits.
  - `parse_fn` raising `ValueError` on the 2nd stop: `scroll_scan` raises `ValueError` (deferred and hooked variants).
  - early exit: with `require_new=True` and `parse_fn` returning no new keys, after the scan ends the parse call count equals the number of frames captured (nothing queued is lost) and observations are in capture order.
  - hooked variant: events recorded in order show `hook(stop k)` before `scroll k` for every stop, and the hook receives that stop's entries.
  - overlap really happens: `parse_fn` blocks on a `threading.Event` (2s timeout) that `scroll_fn` sets; assert it was released (not timed out) in the deferred variant.
  - final `_vote_entries` result of a deferred run equals the result of the old synchronous path on the same fake sequence (capture the expected value from the pre-change code before editing `scroll_scan`).
  - existing `test_scroll_settle.py` still passes unchanged.
- [ ] **Step 2:** Run; expected FAIL.
- [ ] **Step 3:** Implement `OcrPipeline` and restructure `_one_pass` per the behavior list. Audit confirmed the deferred modes' parse functions make no ADB calls and only read the DB through per-call connections (`guild_duel`, `guild_duel_damage`, `horn_rally`, `clashfronts`); `clip_stats` and `FrameKeeper` are mutated on the worker but only read after the scan returns.
- [ ] **Step 4:** Run `test_ocr_pipeline.py`, `test_scroll_settle.py`, `test_guild_duel_damage.py`, `test_horn_rally.py`, `test_damage_clip.py`, `test_damage_frames.py`; expected all PASS, exit 0.
- [ ] **Step 5: Commit** `perf: scroll_scan parses frames on a background worker while the swipe settles`.

---

### Task 6: Live verification and docs

**Files:**
- Create: `ocr_lab/capture_entries.py`, `ocr_lab/diff_entries.py`
- Modify: `CLAUDE.md`, `README.md` (miner), and bot-side `help.js` only if a user-visible behavior changed (none expected)

**Interfaces:**
- `capture_entries.py <mode> [--out file.json] [--force]`: imports `modes.<mode>`, replaces the module's `resolve_entries` with a recorder (stores the `entries` it receives, returns `[]`) and every module attribute named `save_*` with a no-op returning 0, runs `scan()` (passing `force=True` when supported and asked), and writes `{"mode", "seconds", "entries"}` to JSON (default under the ignored `ocr_lab/data/`). Hook modes still run their `on_stop` writes (`save_correction`, `set_ingame_id`) exactly as a normal scan does.
- `diff_entries.py a.json b.json`: prints entries added, removed and changed (compared by name, then rank and values), prints both durations, exits 1 on any difference.

- [ ] **Step 1:** Write both scripts. Syntax-check with `venv/Scripts/python.exe -m py_compile`. Needs BlueStacks up and no scan running.
- [ ] **Step 2:** On the pre-change commit (`git stash` or a worktree at the baseline), run `capture_entries.py arena --out ocr_lab/data/arena_old.json`; on the new code run it again to `arena_new.json`; run `diff_entries.py`. Expected: exit 0 and a lower new duration. Also compare the number of scroll stops in each run's log (`scraper.log`, `stop ·` lines): background OCR competes with BlueStacks for CPU, and if the new run has more stops or different row overlap, cap the OCR engine threads (`intra_op_num_threads`) and re-run before judging the change. Repeat for one no-hook mode that is available on the day (Clashfronts when active, Horn Rally or Guild Duel Damage in their windows, Guild Duel with `--force`). If none is available, say so and verify the no-hook path on the next weekend scan.
- [ ] **Step 3:** Run `test_rank_scan.py 20` with a rankings list and podium on screen. Expected: rank #1 read on every frame (same as before).
- [ ] **Step 4:** Tune `RankStripCache` defaults only if live frames inside a stop were rejected (strip recomputed on a still list): print hit/miss counts once, adjust `max_changed_px`, re-run Task 4's tests.
- [ ] **Step 5:** Record durations (Arena stop and total, the no-hook mode, one nav chain from the log) in the spec's payoff table as measured, and update `CLAUDE.md` (Files table: `ocr_pipeline.py`, `RankStripCache`, `_wait_until_arrived`; Dead Ends: raw `screencap` is slower, streaming does not work here) and `README.md` test list.
- [ ] **Step 6: Commit** `docs: record scan-speed results; add live A/B harness`. Update the project memory `project_scan-speed-spec.md` to SHIPPED with the measured numbers.
