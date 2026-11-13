# Scan Speed · Design

Date: 2026-11-12 · Status: draft for approval · Repo: AFKDataMining (miner)

## Intent

Scans are long because of many small waits, not one big cost. A full Arena stop
takes about 11.6s, a Guild Duel scan about 819s, a guild scan about 515s. The goal
is the same data in less wall-clock time, by removing waiting that does no work.
Daniel's framing: "it's the collection of 2s's".

This came out of a comparison with AdbAutoPlayer (reference repo at
`C:\vscode\AdbAutoPlayer`, refreshed to 832fa24c on 2026-11-12). Its streaming and AI
paths never work on Daniel's machine (always fall back to `screencap -p`), so its
lead is not capture speed. It is fewer screenshots per action, fixed sleeps instead
of polling for stillness, and one frame per stop.

## The three changes (approved by Daniel)

1. **Read while waiting.** Run OCR + parsing of a captured frame in a background
   worker while the swipe and the post-swipe settle wait run.
2. **Wait for arrival, not stillness.** Navigation waits stop as soon as the target
   screen is detected, with a wall-clock cap.
3. **Rank strip once per stop.** `_scan_rank_column` runs once per scroll stop instead
   of once per frame, except while the podium is on screen. Never cropped.

## Goals

- Faster scans with an identical set of entries written to the DB.
- Every change independently revertable (separate commits, no shared new abstraction
  that makes one depend on another).
- Measured before and after through `scan_timings` (already records per-mode
  duration and outcome) and per-phase timing where needed.

## Non-goals

- Swipe distances and durations (hand-tuned against fling drift, see `device.py`
  `scroll_down` docstring). Not touched.
- `frames_per_stop` default of 2. Not changed. Dropping to 1 is a separate decision.
- OCR models, DirectML/GPU, PyTorch, local VLMs. Not needed (OCR is hidden by change 1).
- Screenshot capture method. Measured live 2026-11-12: `screencap -p` ~690ms is the
  best available. Raw `screencap` is ~1372ms (slower, lossless). Streaming does not work
  here. `screencap` on this image has only `-p` and `-d`.
- Tap speed (sendevent, minitouch, persistent shell). `input` costs 93ms vs 35ms for a
  bare shell, so at most ~60ms per tap.

## Anti-goals (a failure even if it is faster)

- Any change to which members/ranks/values a scan records.
- A silently missing #1 player, a podium rank stolen, or a duplicated row.
- A scan that ends early or runs past its scroll cap because of the changes.
- Swipes behaving differently because of CPU load from background OCR.

## Evidence (measured, 2026-11-12, BlueStacks running, 8 cores)

| Item | Time |
|---|---|
| bare `adb shell` round trip | 35ms |
| `input` JVM startup (no-op) | 93ms |
| `screencap -p` fetch + `cv2.imdecode` | ~660ms + 31ms |
| `ocr_image` full frame, dense (41 blocks) | 0.53s (0.35s with emulator off) |
| `_scan_rank_column` (5760x330 strip) | 1.32s (1.13s with emulator off) |
| template match, full frame | 100 to 140ms each |
| `_img_diff` full frame | 16ms |

`scraper.log` (one run): Arena stop = 11.6s (2 frames, hooked), empty Horn Rally stop =
5.0s. About 2s per stop is unexplained (probably row parsing / template work).
Navigation: a `battle_modes` tap took 16s to land on attempt 1.

Cause of the 16s: `nav._wait_until_stable` (nav.py:140) adds only `poll` to its
`waited` counter, never the screenshot time, so its 4.0s timeout is ~10 polls of
~1.1s (0.4s sleep + 0.69s screenshot) = 11 to 16s on an animated screen. It also checks
`is_there` only after the screen stops moving.

## Change 1 · Read while waiting

### What
In `scroll_scan` (`src/modes/common.py:441`), submit `parse_fn(img, ocr_image(img))` for
each captured frame to a single background worker (FIFO, `max_workers=1`) and do not
wait for it until the results are needed. The swipe, the settle wait and the next
screenshot proceed meanwhile. Results are appended to `all_observations` in stop order.

### Why it works
The swipe (1.1 to 2.2s) and settle wait (>=1.7s: 0.3s sleep + 2 screenshots) are idle
ADB I/O. OCR is CPU-bound onnxruntime. A captured frame is an immutable array, so
reading it while the screen moves is safe.

### Where it applies (this is the important constraint)
Seven of eleven `scroll_scan` callers pass `on_stop=make_id_fallback_hook(...)`. That
hook needs the stop's parsed names BEFORE scrolling, because it taps a row for its User ID
while the row is on screen, so those modes cannot defer their last frame's parse.

| Group | Modes (avg scan) | Change 1 benefit |
|---|---|---|
| No hook, 1 frame, settle region | Guild Duel (819s), Guild Duel Damage (500s), Horn Rally (247s) | Full: ~1.9s of OCR+strip per stop hides behind a ~2.8s wait window |
| No hook, 2 frames | Clashfronts (119s) | Full |
| Hook, 2 frames | Guild (515s), Dream Realm (367s), Supreme Arena (233s), Arena (223s), AFK Stages (202s), Honor Duel (189s), Arcane Lab (136s) | Partial: overlap frame 1's OCR with frame 2's 0.4s sleep + screenshot (~1.1s per stop). Frame 2's parse stays synchronous before the hook |

Pearl Bazaar has its own climb loop and is out of scope.

### Behavior details
- Stop checks that read parse results (`no_new >= 5` for `require_new` modes) run one
  stop late when the worker is behind. Cost: at most one extra scroll. Modes with
  `require_new=False` (Guild Duel family) end on `screen_changed`, which is unaffected.
- Worker exceptions must surface in the scan thread (drain and re-raise at the next
  collection point and at scan end), never be swallowed.
- Initialise the OCR engines (`get_engine_v5`, the cyrillic engine) before starting the
  worker so lazy init cannot race. Only the worker uses OCR while it is active.
- Drain the worker before `_vote_entries`, before any `reentry_fn`, and on every
  early-exit path.
- Use the existing `mark_progress()` rule: progress is credited when results are
  collected, not when a frame is submitted.

### Risk to watch
Background OCR uses all cores (`intra_op_num_threads: -1`) while BlueStacks animates the
swipe. If CPU saturation changes swipe or fling behaviour, row overlap between stops
changes. Verify row-pitch/overlap is unchanged. If it is not, cap OCR threads (builder's
call) before abandoning the change.

## Change 2 · Wait for arrival

### What
- Add an arrival wait (poll `is_there(screen)` each iteration, return the moment it is
  true) with a wall-clock cap measured with `time.monotonic()`. Use it in
  `_tap_to_reach` (nav.py:209) and for the post-tap waits in the OCR-tap flows.
- Fix `_wait_until_stable`'s clock to wall time so its timeout means what it says.

### Decisions (my call, approved as a guess in playback)
- Wall-clock cap default ~4.0s for arrival waits.
- `_wait_until_stable` keeps its stillness semantics for the callers that truly need a
  still screen (before reading a list), but its clock becomes wall-clock. There are ~38
  call sites (nav.py 22, dream_realm.py 7, afk_stages.py 4, common.py 3,
  supreme_arena.py 2). Some may have been relying on the accidentally long wait on
  slow-loading/animated screens. The builder chooses the new default per caller so no
  caller's worst case silently drops below what it needs. The tap retry loops
  (`attempts`) are the safety net.

### Evidence it matters
`navigate_home` steps cost ~2s each; the `battle_modes` tap cost 16s; Horn Rally's four
OCR-tapped nav steps cost ~16s total.

## Change 3 · Rank strip once per stop

### What
`parse_rank_rows` calls `_scan_rank_column(img, y_min=0)` on every frame
(`common.py:147`). Run it on the first frame of a stop and reuse its hits for the
stop's other frame(s), re-running it on every frame while the podium is detected
(`_podium_y` is set) because that is where ornate-glyph flicker lives.

### Constraints
- NEVER crop the strip. `common.py:137-141`: cropping at y=614 made the gold #1 badge
  vanish and silently dropped the #1 player's rank. `y_min` stays 0.
- Reuse is only valid if the list did not move between the stop's frames. Guard with a
  list-region diff (frames within a stop are post-settle, so this should hold) and fall
  back to a fresh strip pass when it does not.
- Applies only to parsers that call `_scan_rank_column` (`parse_rank_rows` users). The
  Guild scan uses `_guild_parse`/`parse_members` and has no strip pass, so it gets nothing
  from this change. The builder confirms the exact caller list.

### Accepted trade-off
For non-podium stops, a rank misread in the first frame is no longer outvoted by a second
strip read. Majority voting across stops and frames still exists for names and values.
Daniel accepted this in playback; verification below is how we check it costs nothing.

## Verification

- **A/B on the same mode:** run the old code and the new code back to back on the live
  emulator and compare the entries `scroll_scan` returns (names, ranks, values), before
  they are saved. Compare durations via `scan_timings`. `db.py` hardcodes
  `guild.db` (no env override), so verification must compare returned entries rather than
  letting two runs write to the real DB.
- **#1 badge check:** `test_rank_scan.py` is a live-device script (run with a rankings
  list on screen), not a unit test. Run it with the podium visible before and after
  change 3. If fixtures are captured, keep them out of the public repo (member names in
  frames): `debug_*.png` is already gitignored, name them to match.
- **Unit tests** (this repo's style: pure logic, injected clock/screenshot/sleep like
  `wait_until_settled`): worker ordering and exception propagation, drain-on-early-exit,
  arrival wait returns on first hit and honors a monotonic cap, strip-reuse guard.
- **Roll out one change at a time**, revert on any entry diff.

## Expected payoff (estimates until built and timed)

| Mode group | Estimate |
|---|---|
| Guild Duel family, Horn Rally (no hook, 1 frame) | ~25 to 30% off per-stop time (change 1). Largest absolute win: Guild Duel is the longest scan |
| Hooked modes (Arena etc.) | ~20% off per stop (change 3 ~1.3s + change 1 partial ~1.1s): Arena ~11.6s to ~9s |
| Guild scan | little from 1 and 3 (hook, no strip pass). Gains come from change 2 only |
| Navigation, all modes | change 2 removes the animated-screen wait: up to ~10 to 15s per affected tap |

This corrects the conversational estimate of Arena ~7s. That assumed change 1 applied to
every mode, which the `on_stop` hook prevents.

## Left to the builder
- Worker implementation (executor vs thread + queue) and the drain points.
- Per-caller timeouts for the arrival wait and the wall-clocked `_wait_until_stable`.
- Which parsers actually call `_scan_rank_column`, and the exact strip-reuse guard.
- Whether to cap OCR threads (only if change 1 disturbs swipe behavior).
- Per-phase timing instrumentation (temporary, opt-in) to pin the unexplained ~2s per stop.

## Adjacent findings (out of scope, noted for later)
- `make_id_fallback_hook` calls `ocr_image(stop_img)` again (`common.py:667`) for each
  name it taps, on a frame `scroll_scan` already read. Passing the existing OCR results in
  would save ~0.35 to 0.5s per tapped name. Cheap and independent.
- If hooked modes ever need change 1 in full, the hook would have to run from results
  that are already parsed, which means a design change to when the tap happens. Not
  proposed here.
- PP-OCRv6 (single-source report, unverified) and DirectML are not pursued: after change 1
  OCR is mostly off the critical path.

## Measured results (2026-11-12, live emulator, one pair of runs each)

| Run | Old code | New code | Entries |
|---|---|---|---|
| Arena (hooked, 11 stops) | 181.5s, 161.6s | 121.8s before the review fix pass, 135.5s after it | first new run identical to old; the second differs by 4 entries, 3 of them the same live churn two old runs show against each other; Lilith's points were missing in that run and read 2111 in the other three (unresolved) |
| Horn Rally (no hook, 3 to 5 names) | 64.3s, 72.0s | 45.6s | list grew during the runs; each later run is a superset with identical shared entries |

- The Arena gain came from changes 1 and 2 and the partial overlap in hooked modes. Change 3 did not fire: Arena's winner podium is on screen on every frame (y about 488 to 531), so the rule "recompute while a podium is detected" bypasses the cache every time.
- Relaxing that rule is an accuracy decision for Daniel, not a free win. `test_rank_scan.py` on a fresh Arena list read rank #1 by OCR on 11 of 20 frames and used the template fallback for the other 9.
- No emulator run of Guild Duel (the largest expected beneficiary, about 1000s per scan) was done; it can be forced with `capture_entries.py guild_duel --force` when there is time for two roughly 17 minute runs.

### Open items after the review fix pass

- Arena time: old 181.5s and 161.6s (the old code itself varies by about 20s), new 121.8s and 135.5s. Call it roughly 20 to 30% faster, from a handful of runs.
- Live ranking data moves between any two runs (ranks and points on a live Arena list), so exact equality is not a fair test on live lists. Two OLD-code runs differ from each other by 4 entries.
- Lilith's `points` was missing in one of two new-code runs. Sulzak's is missing in every run, old and new. One missing read in one run cannot separate a flaky read from a regression; two more new-code runs were blocked by a game freeze.
- Not yet run live with the new navigation: Guild Duel Battle Report and Merit Rankings, Clashfronts, Dream Realm with two or more days (re-entry), Supreme Arena, AFK Stages. Run each once before merging.
- The game freezes sometimes (identical frames, taps and Back ignored); a restart is the only fix.
