# Data Miner · AFK Journey Guild Scraper

Python · ADB (Android Debug Bridge) · OpenCV · RapidOCR (onnxruntime) · SQLite

Scrapes guild roster data from AFK Journey running in BlueStacks, saves to SQLite.
Companion bot at `C:\vscode\DiscordBotAfkJ`.
See global context at `C:\Users\crysa\.claude\CLAUDE.md`.
See `README.md` for setup/run commands and `--mode` flags; see `ARCHITECTURE.md` for
mode-scan voting and rank-reading internals.

## Session Start

Project knowledge lives in the mempalace `afkdatamining` wing (rooms: status, src,
decisions, gotchas, pending). `mempalace wake-up` (global CLAUDE.md step 1) loads recent
context; `mempalace_search` pulls specifics on demand · e.g. search the `gotchas` room
before touching scraper stdout/logging, the `src` room for mode-scan parser internals.
Companion bot knowledge is in the `discordbotafkj` wing.

Give a brief what's-done / what's-pending summary before starting the task.

## Where the detail lives

This file keeps the rules a session must not break: template capture, tuned constants, navigation, ADB, dead ends, and the schema list (the `githooks/pre-commit` hook and `check-db-schema-doc.sh` string-match every `db.py` table name against this file, so every table must stay named here). Per-file write-ups and the full mode histories (Clashfronts, Guild Duel, Horn Rally, the weekend damage scan, ID-assisted resolution, scan speed, the game-progress watchdog) are in `ARCHITECTURE.md`, section "Reference detail". **Grep it for a mode or file before changing it.** A new mode or file gets one short line here and its write-up there.

Tests are plain scripts: `venv/Scripts/python.exe test_x.py`, judged on the exit code (never through a pipe to tail). GitHub Actions (`.github/workflows/test.yml`, Windows, Python 3.14) runs every `test_*.py` on each push to main and each PR, then fails if a `guild.db` appeared (`test_*.py` must run without the game: live-device scripts like `stress_rank_scan.py` take another name): a test must point `db.DB_PATH` at a temp file before anything touches the database. Enable the hooks once per clone with `git config core.hooksPath githooks`.

## Key Files (one line each)

| File | Purpose |
|---|---|
| `src/scraper.py` | Entry point · guild scan + one CLI flag per mode (see README) · both watchdogs · run setup only under `__main__` |
| `src/run_guard.py` | `begin_run` (called by `scraper.py`'s `__main__`): `scan.lock` (`SCAN_BUSY`, exit 4), per-run `logs/scan-*.log` (keep 30, prints `LOG_FILE:`), and the `scan_runs` row (bot-owned table): adopts the bot's row via `--run-id` or inserts `origin='terminal'`; a stdout observer collects results; `finish_run` writes the outcome on every exit path and never raises (both writes retry on a locked DB and skip a row the bot already ended; `record_system_exit` wraps `parse_args`) · `record_abort` (`MODE_ABORTED`, `aborted` scan_timings row, finishes the run) · `RESULT_PREFIXES` must match the bot's `MODE_OUTPUT_RE` |
| `src/nav.py` | Navigation via ADB + template matching · real-clock waits (`_wait_until_stable`, `_wait_until_arrived`, `_ocr_tap_text(timeout=)`) pinned by `test_nav_waits.py` |
| `src/device.py` | ADB interface · leak-free `_shell` with retry/restart · `mark_progress()` heartbeat |
| `src/ocr.py` | RapidOCR PP-OCRv5 (v3 fallback) with `use_cls=False` (the angle classifier flipped symmetric names) |
| `src/parser.py` | OCR results to `Member` · `NAME_X_MIN`, `PURE_POWER_RE`, `TOTAL_RE` |
| `src/db.py` | Owns the shared schema: `snapshots`, `members`, `member_name_history`, `member_snapshots`, `name_corrections`, `dream_realm_bosses`, `dream_realm_boss_aliases`, `dream_realm_scores`, `afk_stage_rankings`, `arena_rankings`, `supreme_arena_rankings`, `guild_duel_rankings`, `honor_duel_rankings`, `arcane_lab_rankings`, `clashfronts_signups`, `horn_rally_attendance` (`guilds`/`warbands` are bot-owned) · `validate_names()`, `RosterResolver`, `resolve_names()`, `log_scan_timing` |
| `src/capture_template.py` | ADB screencap, crop, save template (the only way to make templates) |
| `src/capture_ids.py` | Safety-net pass for members missing an `ingame_id` · never stores an ID another member owns (folds the pending row into the owner) |
| `src/modes/common.py` | Shared voting plumbing, `scroll_scan()` (`on_stop` hook, `OcrPipeline`, `RankStripCache`), `make_id_fallback_hook()` |
| `src/modes/ocr_pipeline.py` | One background OCR worker, frames in submission order |
| `src/modes/*.py` | One file per mode: `dream_realm`, `arena`, `afk_stages`, `supreme_arena`, `honor_duel`, `arcane_lab`, `clashfronts`, `guild_duel`, `guild_duel_damage`, `horn_rally` |
| `src/add_guild_duel.py` | Add/correct one Guild Duel row, or `--missing` |
| `src/import_history.py` | One-time historical import (10 snapshots, 10/10/2025 to 5/3/2026) |
| `src/templates/` | OpenCV templates · must be captured via ADB |

## Mode landmines (full write-ups in ARCHITECTURE.md)

- **Crown badge (2026-12-24):** a game update put a crown after every guild-list name; OCR reads it as one random CJK/kana glyph glued on, different each read, so exact-text corrections never repeat. `_clean_token` drops it (`_BADGE_GLYPH_RE`). The same update shifted the header ~30px right (`guild_members_indicator` trimmed to 290px).
- **Clashfronts:** nav is NOT `navigate_to_mode()` (that always ends by tapping a Rankings tab); `parse_rank_rows` does not apply (no rank numbers); a member absent from this scan's rows must NOT be deleted by an `INSERT OR REPLACE` merge; a missing card on Battle Modes is a clean skip, not `MODE_FAILED`.
- **Guild Duel / damage:** rows have two halves (crests+rank Monday, damage Saturday-Sunday). Anything meaning "has crests" filters `crests IS NOT NULL`; both saves are UPSERTs touching only their own columns. The damage window is Sat-Sun UTC (`--force-damage` overrides, `--force-rescan` deliberately does not). Damage and Horn Rally parsers anchor on labels by position, NOT `parse_rank_rows` (rank 1 is an ornate glyph OCR never reads). Damage alone never merges two names (values are rounded and collide). The pinned own-row bar pairs with its own damage, never the row it covers. Keep `guild_duel_period_key` in sync with the bot's `guildDuelPeriodKey`.
- **Horn Rally:** presence only; `event_date` is the horn's Friday (a late scan maps back to the most recent Friday); rank and damage are never read.
- **ID-assisted resolution:** the in-game ID never changes, unlike an OCR'd name. Corrections go through `name_corrections` (`ocr_name` to `canonical_name`), NOT by injecting names. `ingame_id` can be `''` as well as NULL. `resolve_names()`'s fallback excludes `pending=1` rows.
- **Scan speed / live testing:** on Arena the winner podium is on every frame, so the podium rule bypasses `RankStripCache` there (an open decision, see ARCHITECTURE). `scroll_to_top` cannot reach the top of a list: leave the screen and go back in. Run harness scripts with `PYTHONIOENCODING=utf-8`. The game sometimes freezes (identical frames, taps ignored): that needs a game restart, not a nav fix.
- **Game-progress watchdog:** restarts the game after `NO_PROGRESS_SECONDS` (300) without a confirmed nav landmark or new rows (`mark_progress`, never a bare ADB success), taps through the title screen, then hard-exits so the next `/scan` starts clean. A long no-progress stretch inside a mode must still call `mark_progress()`.
- **Historical data:** 10 snapshots imported (10/10/2025 to 5/3/2026); `first_seen` was corrected to MIN(scraped_at) after import, and the bot's `scripts/sync-join-dates.js` can update it from Discord join dates.

## CRITICAL: Template Capture
**Always use `src/capture_template.py` to capture templates via ADB screencap.**
Never screenshot the BlueStacks window directly.
BlueStacks internal resolution is always 1080x1920 regardless of window size.
Window screenshots are scaled/different pixel space · templates will not match.

**Tier icon templates carry their own row background (2026-10-28).** A tier template
(`templates/<mode>/tier_*.png`) is a rectangle, so it includes the row colour it was
captured on (white row, or the tan highlight behind the viewer's own row). Plain colour
matching then scores the same icon ~0.70 on any other background, under the 0.75 cut,
and `dream_realm.py` saved those rows as `common` (an all-epic screen read one epic and
the rest common). `detect_tiers(..., saturation=True)` matches on the HSV saturation
channel instead (icon high, every row background low), which scored 0.93-0.95 on all
five rows; the hue check still separates same-shape tiers (epic vs hard). Only Dream
Realm passes it so far; arena and clashfronts are unchanged. Rows already saved as
`common` are not corrected. `test_tier_background.py` pins it with synthetic frames.

**Dream Realm: switching the date tab keeps the scroll position (2026-10-28).** After
one day's scan finishes partway or at the bottom of the list, tapping another date tab
and re-applying the guild filter leaves the new day's list at the same offset, so the
next day started around rank 6 and lost ranks 1-5 (10/26 saved nothing above rank 3,
10/22 and 10/24 nothing above 5 and 6; the first day of a run was always fine). Rank
gaps in the middle (10, 13...) are other guilds' players hidden by the filter, not
misses. `_capture_days()` now calls `_reenter_rankings()` (back out, re-tap Rankings,
which always opens at the top) before every day after the first, and stops the run if
the Rankings button is not found (pressing back again would leave the screen).
`test_dream_realm_reentry.py` pins the order. Days already saved with missing top
ranks are not corrected; `get_missing_dream_realm_days` only looks for absent days.

## Database
Shared with bot at `C:\vscode\AFKDataMining\guild.db`.

Warbands are normalized: `warbands` table (canonical) + `warband_id` FK on `members` (current
warband) and `member_snapshots` (per-scan). `_resolve_warband()` snaps OCR reads to a warband id
(alias → exact → fuzzy); blank/unread warbands fall back to the member's known current warband.
`members.warband` text is kept in sync for display. Edit `WARBAND_ALIASES` in `db.py` for OCR
misreads the scraper should recognize.

**`guilds` and `warbands` are owned by the bot** (`DiscordBotAfkJ/utils/db.js`), not the miner  · 
Discord role/membership management is a bot concern. The miner only reads `warbands` here
(`_resolve_warband()`) against the same physical `guild.db` file; it never creates or seeds the
table. Add new warbands via the bot's admin panel, not by editing `db.py`.

### Power Value Convention
- Stored text: `"86329K"` (verbatim game display)
- Stored numeric: `float(86329 * 1000)` = 86329000.0
- Game shows `86329K` or `102M` depending on magnitude · store the K number as-is

## validate_names() Return Value
Returns `tuple[list[Member], list[str]]` · resolves each read into the canonical active
roster (alias → exact → fuzzy@0.86) so noisy OCR never creates duplicate members. The second
element is names that matched nothing · `save_snapshot(members, pending_names=...)` inserts those
with `pending = 1`, and the scraper prints `REVIEW_NAMES: name1, name2` so the bot posts a Discord
warning. **Non-interactive** · no `input()` prompt (old EOFError path removed). Approve/merge
pending members via the bot's `/review` or admin Members tab.

## Navigation
- Scraper navigates screen-aware: detects current screen, routes back to guild home
- 2.5s sleep between nav steps, 20 poll iterations max
- Saves debug screenshot on nav failure
- ensure_resolution() enforces 1080x1920 before scraping

## Scrolling & Parsing (tuned constants · don't naively change)
- **`scroll_down()` swipe `(540,1400 → 540,778, 2200ms)`** advances ~3 of the 4
  visible member cards (card pitch ~249px). The deliberate 1-card overlap means
  every card lands fully in some frame; OCR dedup (`_fuzzy_key`) drops the repeat.
  A bigger swipe drifts via fling momentum and accumulates off-grid (~10 swipes),
  re-introducing half-card straddle misses. Tuned on-device · re-measure pitch if
  the card layout changes.
- **`TOTAL_RE` targets group(1)** of `Guild Member (88/90)` = the CURRENT count,
  not group(2) capacity (90). Loosened pattern tolerates OCR mangling of the
  parens/slash. Lets the scrape detect completion ("All members captured").
- **`PURE_POWER_RE`** (anchored) guards the name slot: a candidate is a power
  value only if it STARTS as one. The old `POWER_RE.search()` substring match
  dropped real names containing digits+K/M (e.g. `Ramz78k` matched `78k`).
- **`NAME_X_MIN = 130`** (in `parser.py`, used by both `parse_members` and
  `parse_member_anchors`) excludes member title badges (a member with no readable title logs `No title matched` only once the card is confirmed as a real member, so header text like `Active Players:89` and power misreads stay quiet) (Confidant, Warmaster,
  Envoy, Riff, Raff, Sage, ... · an open-ended, growing list) from being read
  as names. Titles render as their own OCR block far-left over the avatar
  (left-edge x measured 51-84 across multiple live captures), ~40-47px above
  the real name row. Before this fix only the `90 <= x` lower bound stood
  between a title and being accepted as a name · "Warmaster" at left_x=84
  cleared it by 6px and confirmed-live produced a phantom member carrying
  the real member's own power/activeness (grabbed from the row ~95px below,
  same offset `parse_members` uses to find the real power row). Because the
  title list keeps growing, this is a **structural** (position-based) fix,
  not a name-based skip list like `SKIP_NAMES` · don't add new titles there
  instead of relying on this bound. 130 sits ~45px above the highest measured
  title and ~105px below the closest measured real name (`"iat"`, a 3-char
  name, left_x=235) · biased toward the title side of the gap since an
  unmeasured edge case (a name whose gender-icon glyph merges into the same
  OCR block, further left than a clean split) is more likely on the name
  side, and dropping a real member is worse than a title phantom.

## AFK Stages Phase Navigation
Phase 2 dropped in-game (2026-07-04). Rankings screen has a "Phase N" tab bar
(same position/icon as Dream Realm's date bar · `dream_realm_right.png`
reused for paging once Phase 3 exists and pushes Phase 1 off-screen).
`_select_phase(phase)` in `afk_stages.py` OCR-taps the target tab, tolerant of
"Phase 1" misreading as "Phase l" (lowercase L) · same class of bug as
`_norm_time`'s l/1 fix, confirmed live.

A phase stays fully scannable/guild-filterable after being superseded, but its
card format changes: cleared members show `Cleared` + a date + a time instead
of a live `Phase Progress` number. Apex 1000 is the final stage, so `Cleared`
is recorded as that fixed value · the date/time itself isn't stored.

Business rule: once a new phase starts, the previous phase gets scanned
**one final time**, then only the current phase from then on · not every
phase every scan. Detection signal is the CURRENT phase's row-count being
zero for this season (not the previous phase's rows existing · those persist
forever, so their presence can't distinguish "not yet backfilled" from
"already backfilled"). Self-healing: a scan that dies mid-backfill leaves the
current phase at 0 rows, so it retries next run. The backfill scan passes
`reentry_fn=None` · `make_reentry_fn`'s second pass re-taps `rankings_btn`,
which lands back on the *current* phase tab by default, and would otherwise
silently mix current-phase reads into the backfilled phase's data.

## ADB reliability
- `device.py` `_shell` is leak-free: synchronous, context-managed connections;
  retry 2 → restart adb server (server_kill, psutil kill fallback) → 2 more.
- A no-progress watchdog in `scraper.py` aborts if no successful ADB call for
  `STALL_SECONDS` (120) · kills adb and exits rather than hanging. Both
  watchdogs call `run_guard.record_abort()` first, so the run's log, the bot's
  report and `scan_timings` all name the mode that stopped. This only
  catches a wedged ADB *transport* · see the game-progress watchdog below for
  the separate case where ADB stays responsive but the game itself is stuck.
- **AdGuard must exclude `C:\platform-tools\adb.exe`** · its loopback filtering
  throttles the multi-MB screencap transfers and was the root cause of scans
  degrading from 2-3 min to 20+ min. Do NOT exclude `HD-Player.exe` (unblocks
  BlueStacks ads).

## Dead Ends · Do Not Pursue

- **Qwen2-VL via CUDA/MPS** · superseded 2026-09-23, see below. The CUDA-or-MPS-only framing was true when written but AMD shipped a native ROCm-on-Windows preview (7.2.1, RDNA4-supported) since then.
- **Qwen2-VL via ROCm (tested 2026-09-23, do not pursue further right now · but see caveat)** · installed torch 2.9.1+rocm7.2.1 in an isolated venv (Python 3.12 via `uv`, deleted after testing) · real GPU compute confirmed (fp16 matmul executes, `torch.version.hip` populated, RX 9070 XT correctly reports 15.9GB VRAM), and AdbAutoPlayer's actual `has_sufficient_vram()` gate logic returns True on this hardware. ROCm-on-Windows itself is not the problem · it works.
  **Caveat on the test itself:** what was actually tested (a single Qwen2-VL call asked to transcribe every row on a full activeness screen) is a *harder, broader* task than what AdbAutoPlayer's changelog describes using it for · a supplemental pass to catch specifically the Hangul/Cyrillic names their own PP-OCRv5 detects zero data for, not a wholesale replacement pass. Their choice to use Qwen2-VL isn't undermined by this test; the test wasn't a faithful reproduction of their actual call pattern. Result: transcribed a Cyrillic name RapidOCR mangled into pure garbage (`БоссМразей` → RapidOCR's `EoccMpa3ei` vs Qwen's `BossМразей`, partially right) but **silently dropped one of 4 rows** despite an explicit "include ALL rows" instruction, and took **41.7s per call** (cold model, one screen crop). VRAM usage was fine (4.3GB peak).
  The 41.7s figure also isn't automatically disqualifying the way it reads in isolation · AdbAutoPlayer is a semi-autonomous farming bot that already spends minutes per screen on template matching/swipes, so tens of seconds for a name it'd otherwise get zero data for is a different cost-benefit than the same latency added to our `/scan` slash command, which a person is actively watching.
  Separately: tried to get the real AdbAutoPlayer.exe install (`C:\Users\crysa\AppData\Local\AdbAutoPlayer`) to use ROCm torch instead of its default CUDA-only path, to benchmark their actual app rather than a standalone script. Blocked · `_torch_metadata()` in `_guild_scan_setup.py` checks `"+cu" in version_string` to decide if a satisfactory torch is already installed; a ROCm build's version string (`+rocm7.2.1`) never matches, so `_ensure_qwen2vl_packages()` (called at the start of every guild scan) always decides it needs to reinstall CUDA torch over whatever's in the extras folder, undoing a manual ROCm seed every run. Fixing this means patching their app, which we chose not to do.
  Net: our OCR pipeline is a different shape than theirs (we need one clean pass over a whole paginated list per `/scan`, not a background farming loop that can afford per-name retries), so this isn't a fair apples-to-apples "should we switch" call yet. Worth a real revisit if: (a) a properly-scoped test · Qwen2-VL called only on rows RapidOCR already flagged as low-confidence/undetected, matching their actual usage · still shows good accuracy, or (b) AdbAutoPlayer's project adds ROCm-awareness to `_torch_metadata()` so their app can be benchmarked directly on this hardware.
- **AdbAutoPlayer as a better OCR engine** · on this hardware they run PP-OCRv4 via rapidocr_onnxruntime, same family as ours. Their reliability advantage is **consensus voting** (collect all frames, vote per rank) not the engine. Port the voting approach, not the engine.
- **AdGuard: excluding `HD-Player.exe`** · unblocks BlueStacks ads but does NOT fix ADB throttling. Always exclude `C:\platform-tools\adb.exe` instead.
- **Raw `screencap` (no `-p`)** · measured 2026-11-12: 1372ms against 690ms for `screencap -p`. Pixel-identical, but the 8.3MB transfer through BlueStacks costs more than the PNG encode saves. This image's `screencap` only supports `-p` and `-d`, no JPEG.
- **Streaming capture (scrcpy style, AdbAutoPlayer's `DeviceStream`)** · never works on this machine (AdbAutoPlayer always falls back to screenshots). A screenshot is a fixed ~0.7s floor, so only the number of screenshots per action can be cut.
- **Faster taps (`sendevent`, minitouch, a persistent shell)** · `input` costs 93ms against 35ms for a bare shell, so at most ~60ms per tap.
- **DirectML/GPU OCR** · deprioritised: after the background worker most OCR is off the critical path, and the GPU is shared with BlueStacks. rapidocr 3.8.3 has a `use_dml` switch if this is ever revisited.

