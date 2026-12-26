# AFKDataMining · Architecture

## Overview

The scraper is a pipeline of five distinct layers that transform a live game screen into structured database rows:

```text
BlueStacks (ADB)
    |
    | raw PNG bytes over TCP
    v
device.py           Screenshot capture, tap/swipe input
    |
    | numpy ndarray (BGR image)
    v
nav.py              Template matching navigation to guild member list
    |
    | (game is now on the right screen)
    v
scraper.py          Scroll loop, deduplication, pass orchestration
    |
    | OCR results per frame
    v
parser.py           Structured Member extraction from OCR text
    |
    | list[Member]
    v
db.py               Weekly upsert into SQLite
```

The same `device.py`/`nav.py`/`ocr.py` foundation also powers a parallel
subsystem: the six **game-mode ranking scans** under `modes/`, which use
read-many-and-vote consolidation instead of the roster scrape's first-read dedup.
See [Game-mode ranking scans](#game-mode-ranking-scans-modes) below.

---

## Layer 1 · device.py (ADB Interface)

All communication with BlueStacks goes through ADB over TCP at `127.0.0.1:5555`.

### Resolution enforcement

`ensure_resolution()` runs at the start of every scan before any navigation:

```python
def ensure_resolution() -> None:
    size    = adb shell wm size     # e.g. "Physical size: 1080x1920"
    density = adb shell wm density  # e.g. "Physical density: 240"
    if current != "1080x1920":
        adb shell wm size 1080x1920
    if "240" not in density:
        adb shell wm density 240
    # sleeps 2.0s if either was changed
```

This is critical because ADB window manager size and density are independent of the BlueStacks window size on the desktop. Resizing the BlueStacks window does not change the internal resolution · but other things (BlueStacks settings, display profile changes) can. If the resolution drifts, all template match coordinates become wrong. Enforcing it on every scan ensures templates always match.

### ADB transport · adbutils + wall-clock watchdog

All shell commands go through `_shell()`, which uses a persistent **adbutils** client/device
(`127.0.0.1:5555`) rather than spawning `adb` subprocesses. Each call is wrapped in
`_run_with_deadline()` — a worker thread joined with a hard wall-clock timeout:

```python
def _shell(cmd, stream=False, timeout=10.0):
    for attempt in range(4):
        if attempt == 2:
            _reconnect()                      # kill + restart ADB server, re-connect
        try:
            return _run_with_deadline(call, timeout + 5.0)
        except Exception:
            _device = None                    # drop the (possibly hung) handle
            time.sleep(0.5)
```

This matters because adbutils' own socket `timeout` does **not** reliably interrupt a stalled
`screencap` stream — right after a reboot, or when a game update raises the render load on the
guild screen, a capture can block indefinitely. The watchdog guarantees the scraper never
hard-freezes: a hung call is abandoned, the dead handle dropped, and the next attempt reconnects
(escalating to a full ADB server restart on attempt 3).

### Screenshot capture

```python
def screenshot() -> np.ndarray:
    png_bytes = _shell("screencap -p", stream=True, timeout=15.0)
```

`screencap -p` streams raw PNG bytes over the adbutils connection (no temp file on the device).
The bytes go through two conversions:

1. `np.frombuffer(png_bytes, dtype=np.uint8)` · flat byte array that OpenCV can read
2. `cv2.imdecode(arr, cv2.IMREAD_COLOR)` · decoded BGR image as a numpy ndarray

If ADB returns empty bytes or `cv2.imdecode` returns `None` (corrupt/truncated data during a
screen transition), `screenshot()` raises and the `_shell` retry/reconnect loop handles it —
rather than passing garbage downstream and crashing the OpenCV internals.

### Input simulation

Taps and scrolls go through `_shell()` just like screenshots, so they get the same adbutils watchdog and retry logic:

```python
def swipe(x1, y1, x2, y2, duration_ms=500):
    _shell(f"input swipe {x1} {y1} {x2} {y2} {duration_ms}", timeout=5.0)
```

This replaced the old `subprocess.run(["adb", ...])` approach during the ADB recovery rewrite. Routing through `_shell()` means a stalled swipe command is subject to the same wall-clock deadline and reconnect escalation as a hung screencap.

Scroll direction is controlled by swipe direction: down-to-up swipes scroll the list up (toward top), up-to-down swipes scroll down. Two scroll speeds exist: `scroll_down()` (larger jump) for the first pass and `scroll_down_small()` for the cleanup pass.

### Change detection

`screen_changed()` computes the mean absolute pixel difference between two frames:

```python
def _img_diff(a, b):
    return float(np.mean(np.abs(a.astype(np.int16) - b.astype(np.int16))))
```

A threshold of 1.5 mean pixel difference determines whether the screen actually moved. This is used in scroll loops to detect when the list has reached the top or bottom — two consecutive unchanged frames signals the end.

---

## Layer 2 · nav.py (Navigation)

Before scraping can begin, the game must be on the guild member list screen. `nav.py` automates the full navigation path using **OpenCV template matching**.

### Template matching

```python
def find_template(screen, template_path, threshold=0.75):
    template = cv2.imread(str(template_path))
    result = cv2.matchTemplate(screen, template, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, max_loc = cv2.minMaxLoc(result)
    if max_val >= threshold:
        h, w = template.shape[:2]
        return (max_loc[0] + w // 2, max_loc[1] + h // 2)
    return None
```

`TM_CCOEFF_NORMED` returns a correlation score from -1 to 1. A score >= 0.75 is treated as a match. The center of the matched region is returned as tap coordinates.

### Navigation path

`navigate_to_guild_members()` is screen-aware and **self-correcting** · it checks the current state before each action and retries the whole path (re-homing between tries) so a stalled tap or a popup doesn't abort the scan:

```text
Repeat up to flow_attempts (3):
    navigate_home():
        already at guild members / guild home?  return that (don't back out)
        else press Back until the "Exit game?" dialog appears — that dialog is
        the reliable "we're at the overview/root" landmark — then dismiss it (No)
        and report 'overview'
    at members?    return
    at overview?   _tap_to_reach(guild_button -> guild_home)
    at guild home? _tap_to_reach(guild_banner -> guild_members)  -> return
    (any step fails -> re-home and try the whole path again)
On exhaustion: save debug_nav_fail.png and raise RuntimeError
```

`_tap_to_reach(locate, is_there, …)` is the core resilience primitive. For each of up to 5 attempts it: **dismisses any blocking popup first**, taps the located button (or a fallback coord), **waits for the screen to settle** (`_wait_until_stable` — polls until pixels stop changing, replacing fixed sleeps so variable load times don't cause false negatives), then checks for the target. If the screen **didn't change at all**, the tap likely never registered → it re-taps. This directly fixes the failure where the "Exit game?" dialog (from backing up too far) swallowed a Guild tap.

**Popup handling:** `_dismiss_popup()` looks for known modal templates (`popup_cancel`, `popup_close` — capture the "No"/stay button of the exit dialog). Missing templates are skipped gracefully; the dialog also closes on Back, so navigation still recovers without them.

**Match confidence** is now logged at DEBUG for every `find_template` call (`match <name> <score> / <threshold>`), so the run's log (`logs/scan-*.log`, one per run) shows exactly how confident — or marginal — each identification is. Use that to decide whether a template needs recapturing larger/cleaner.

If template matching can't find a UI element, hardcoded fallback coordinates are used · this handles cases where confidence is below threshold but the element is in its expected position. The back-press is routed through `device.py` (`back()`), so it gets the same ADB watchdog as every other command.

### Templates

| File | What it detects |
| --- | --- |
| `popup_cancel.png` | The "Exit game?" dialog's No/stay button · **navigation root landmark** (replaces the joystick) and used to dismiss the dialog |
| `guild_button.png` | Guild entry in the overworld UI |
| `guild_home_indicator.png` | Guild home screen (the admin/settings icon) |
| `guild_banner.png` | The Members row in the guild home list |
| `guild_members_indicator.png` | The column headers on the member list |

`overview_joystick.png` is no longer used — it matched marginally (~0.76 vs a 0.75 threshold) and appears on multiple screens, so it couldn't reliably identify the overview. The "Exit game?" dialog (`popup_cancel`, ~0.99) is the dependable root signal instead.

---

## Layer 3 · scraper.py (Scroll Orchestration)

### Pass structure

The scraper runs up to three passes:

**Pass 1 · `scroll_down` (large scroll)**
Scrolls through the entire list top-to-bottom. Captures as many members as possible.

**Pass 2 · `scroll_down_small` (small scroll)**
Only runs if the member count is below the expected total. Slower scroll catches members missed due to partial visibility at frame boundaries.

**Cleanup pass**
Targets members where `activeness == 0`. Activeness is displayed on one side of the card; if a card was only partially visible during a scroll, power may have been captured but activeness missed. This pass re-scans until all members have activeness filled or the list stops moving.

### Deduplication within a scan

Each frame produces multiple OCR hits for partially visible members. The same member may appear across dozens of frames.

```python
def _fuzzy_key(name, seen_lower, threshold=0.88):
    key = name.lower()
    if key in seen_lower:
        return key
    for existing in seen_lower:
        if SequenceMatcher(None, key, existing).ratio() >= threshold:
            return existing
    return None
```

`SequenceMatcher` from the standard library computes edit-distance similarity. A 0.88 threshold catches OCR noise on the same name (e.g. `Caernaf0n` vs `Caernafon`) without merging genuinely different names.

When a duplicate is found, the existing record is updated rather than replaced — preferring non-zero values for power and activeness, and the name variant with more digit characters (a heuristic for better OCR reads of names containing numbers).

### Stop condition

The scroll loop exits when:

- `len(all_members) >= total` (all expected members captured), or
- Two consecutive frames show no screen change (end of list reached)

Total member count is read from the "Guild Member (X/Y)" header text visible at the top of the list. It defaults to 90 if not detected (the roster spans RiffRaff plus the sister warbands, not just the 30-member RiffRaff guild).

All scraper stdout/stderr is reconfigured to UTF-8 at startup so Unicode in-game names (e.g. `Mullikai 「ψ」`) print without crashing on the Windows cp1252 console.

---

## Layer 4 · parser.py (OCR Result Parsing)

The OCR engine returns a list of `(bounding_box, text, confidence)` tuples. `parse_members()` groups these into `Member` objects by matching expected patterns.

### Member dataclass

```python
@dataclass
class Member:
    name: str
    last_active: str | None  # raw string: "2h ago", "1d ago", "Online" · nullable
    combat_power: str        # raw string: "109.0M", "85.3K"
    activeness: int          # integer score
```

Parsing is **identity-first**: the name anchor is found first, then the timestamp is treated as optional. This means a member whose active-time field is missing or garbled still produces a valid `Member` row (with `last_active = None`) rather than being dropped. `member_snapshots.last_active` is nullable in the DB; `save_snapshot` writes `NULL` instead of crashing on unreadable timestamps.

`parse_member_anchors()` is a lighter variant used by `capture_ids.py` -- it returns `(name, anchor_y)` pairs without parsing the full card, so the ID-capture pass can locate cards by name without re-running the full member parse.

---

## Layer 5 · db.py (SQLite + Weekly Upsert)

### Schema

The miner is the single owner of this shared schema · the bot (`DiscordBotAfkJ/utils/db.js`)
reads and writes these tables but only creates its own bot-only tables (jobs, birthdays,
recruitment, ...). `init_db()` CREATE statements always reflect the current shape: schema
changes are ALTERed once against guild.db, then folded into the CREATE · no migration trail
replayed on load.

```sql
snapshots           One row per week. scraped_at updated on each scan.
members             One row per player (canonical roster). discord_id links to Discord.
                    active = present in latest scan. pending = 1 when a read could not be
                    confidently matched to an existing member (awaiting bot /review).
member_snapshots    One row per member per snapshot. Stats incl. warband (text) + warband_id.
                    season_id (nullable, FK -> ally_seasons.id, added 2026-09-23) stamped from
                    whichever ally_seasons row is active() at save_snapshot() write time. Every
                    pre-existing row was backfilled flat to season_id=1 -- NOT inferred per
                    historical scan date, so the earliest season-1-tagged row is the oldest scan
                    in the whole DB, not a real season-1 start date.
warbands            Canonical warband list (id, name UNIQUE, sort_order, archived).
                    members.warband_id = current warband; member_snapshots.warband_id = per-scan.
name_corrections    Maps OCR'd names to canonical names. Persists across scans.
member_name_history Audit log of /rename and merge operations from the bot.
```

Warband reads are resolved into the `warbands` table by `_resolve_warband()` (alias → exact →
fuzzy), mirroring the member-name resolution. A blank/unreadable warband falls back to the
member's known current warband so scans never drop people to "no warband".

### Weekly upsert logic

The week boundary is **Monday 00:00 UTC**, computed fresh at scan time:

```python
def _current_week_start():
    now = _utcnow()  # naive UTC via datetime.now(timezone.utc).replace(tzinfo=None)
    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return monday.isoformat()
```

On each scan, `save_snapshot()` checks whether a snapshot already exists with `scraped_at >= current_week_start`. If yes, it UPDATEs that snapshot and all its member rows. If no, it INSERTs a new snapshot.

This means:

- Multiple scans per week accumulate into one record (the latest data wins)
- The previous week's snapshot remains untouched for growth comparisons
- `scraped_at` always reflects when the data was last collected

### Name resolution pipeline · `validate_names()`

OCR reads drift between scans (especially with the warband text now sitting next to names), so
each read is resolved *into* the canonical active roster rather than trusted verbatim — this is
what prevents a noisy read from creating a duplicate member row. The pipeline runs in order, per
name, and **never blocks on input** (the old interactive prompt is gone):

1. **Alias** · exact match (case-insensitive) in `name_corrections` → use canonical name
2. **Exact roster** · matches a current `members` row where `active = 1` → use that name
3. **Fuzzy roster** · `SequenceMatcher` vs the active roster (threshold 0.86). On a hit, the
   alias is saved to `name_corrections` so it resolves instantly next scan.
4. **Unmatched** · accepted as-is, added to the `uncertain` list. `save_snapshot()` creates the
   member with `pending = 1`, and `scraper.py` prints a `REVIEW_NAMES:` line that the bot turns
   into a Discord warning. The member is then approved or merged via the bot's `/review`.

Because resolution targets the canonical roster (not raw snapshot history), confident matches
reuse the existing `member_id` and no duplicate row is ever created.

### last_seen_approx

The game displays relative time strings ("2h ago", "1d ago", "Online"). These are converted to absolute UTC timestamps at scrape time:

```python
def _parse_last_seen(last_active, scraped_at):
    # "2h ago" -> scraped_at - timedelta(hours=2)
```

This absolute value is what the inactivity alert queries against, since relative strings can't be compared across scans.

---

## Data flow summary

```text
/scan command in Discord
    -> bot calls execFile(python, [scraper.py])
    -> scraper.py: navigate_to_guild_members()
        -> nav.py: press BACK until home -> tap guild -> tap members
    -> scraper.py: _scroll_pass() x2 + cleanup pass
        -> device.py: screenshot() -> numpy ndarray
        -> RapidOCR: ndarray -> [(bbox, text, conf), ...]
        -> parser.py: OCR results -> [Member, ...]
        -> _process_screen(): deduplicate into all_members list
    -> db.py: validate_names(all_members)
        -> resolve into roster: alias -> exact -> fuzzy -> else flag pending
    -> db.py: save_snapshot(all_members, pending_names)
        -> weekly upsert (pending reads inserted with pending=1) -> guild.db updated
    -> bot: post-scan inactivity alert if anyone 3+ days inactive
```

---

## Game-mode ranking scans (`modes/`)

Separate from the guild roster scrape above, the scraper also captures per-member
**rankings** for seven game modes: `dream_realm`, `afk_stages`, `arena`,
`supreme_arena`, `honor_duel`, `arcane_lab`, `guild_duel` (plus `guild_duel_damage`, a Saturday-Sunday read of weekend boss damage onto the same weekly row; it skips rows hidden by the pinned own-row bar or a list edge, reads a settled screen, merges duplicate misreads by damage value plus name similarity, and re-reads Cyrillic names with the Cyrillic recognizer · see CLAUDE.md) — plus `horn_rally` (attendance only: who appears on the Horn Rally Member Damage Rankings list, saved per horn date, always a Friday, in `horn_rally_attendance`, see CLAUDE.md), `clashfronts`,
which tracks sign-up/selection status rather than a ranking (see below). Each
lives in `src/modes/<mode>.py` with a `scan()` entry point and is run via `scraper.py`
CLI flags (`--arena`, `--honor-duel`, `--clashfronts`, `--guild-duel`, ...) or the bot's
`/scan` (each gated by a `SCAN_*` bot-config key, toggled in the admin Scan
Modes tab). With no flags the scraper runs only the roster scan; passing mode
flags runs just those modes (add `--guild` to also run the roster scan in the
same invocation).

Shared scaffolding is in `modes/common.py`:

- **`parse_rank_rows()`** · rank-number-anchored card parser. The large rank
  number on the left of each card is the anchor; the name, points/score, and
  any extra text blocks are gathered by vertical proximity. Ranks come from
  `_scan_rank_column()`, a single OCR pass over the left rank strip using
  PP-OCRv5 (it reads the calligraphic single-digit glyphs that grayscale/v3
  miss). After the OCR pass, any rank **absent** from `_seen_ranks` is filled
  by **template matching** against `rank_1_badge.png`, `rank_2_badge.png`,
  `rank_3_badge.png`. In practice this almost always means rank #1: the gold
  crown glyph OCRs successfully only ~1-5% of the time (measured over 100
  trials) but matches the template at ~100%. Hits above `col_y_min` are
  discarded to prevent the animated podium from producing false positives.
- **`scroll_scan()`** · the open-ended scroll loop. Unlike the roster scrape's
  first-read-wins dedup, mode scans **collect every observation** from every
  frame and consolidate them by majority vote afterward (`_vote_entries()`):
  observations are clustered by fuzzy name similarity, then each field (rank,
  points, ...) is decided by `Counter.most_common`. `None` reads are dropped
  from the vote, so a single clean frame is enough.
- **`resolve_entries()`** · maps each voted OCR name to a `member_id` via the
  same roster matcher (`alias -> exact -> normalized-core -> fuzzy@0.86`, with
  a merged-server-tag fallback — see below). Unmatched names are **dropped**,
  not created · membership belongs to the roster scan. Unmatched reads surface
  as `REVIEW_NAMES:` for the bot.

Each card's `RankRow.texts` collects non-numeric blocks near the row beyond the
name/rank/points: right-side info (`x > 700`, e.g. Dream Realm's `"6934M"`
score) as well as a second text line directly under the name (e.g. Guild
Duel's per-row guild tag, ~56-57px below the name on a 1080x1920 capture) —
anything at `x > rank_x_max` other than the name's own block. Consumers
(`dream_realm.py`, `afk_stages.py`, `guild_duel.py`) pattern-match the specific
text they need out of this list; it is not filtered further by the parser.

### Merged server-tag names

OCR occasionally merges a player's server tag onto their name in one text
block (`"Kit"` + `"s282"` -> `"Kits282"`). `parse_rank_rows()` does **not**
try to strip this at parse time — an earlier version did, via a regex
guessing at a trailing `[Ss]?\d{3,4}` suffix, but that guess is unresolvable
from the string alone: it silently truncated real names ending in digits or
"s" (`"Scorpion175"` -> `"Scorpion"`, `"Crysallis"` -> `"Crysalli"`) with no
way to tell those apart from an actual merged tag. Instead,
`RosterResolver.resolve()` (`db.py`) tries the raw OCR'd name first against
the full alias/exact/normalized-core/fuzzy chain, and only falls back to
stripping a trailing tag-shaped suffix (`_strip_merged_tag()`) if the raw name
doesn't resolve — so a real roster name always wins over the merged-tag
guess, and the guess still recovers genuinely tag-merged reads.

### Why voting (not re-passes)

The reliability win over naive scanning is **read-many-and-vote**, not a better
OCR engine. `scroll_scan` samples `frames_per_stop=2` temporally-spread frames at
each scroll stop (0.4s apart) and votes across all of them. This replaced an
earlier second full re-navigated pass: same vote redundancy, no rescroll, and
samples spread in time so they survive animated rows. The reentry second pass now
runs only in single-frame mode (`frames_per_stop=1`).

This matters because the winner **podium** (top-3 drawn as animated heroes)
flickers the ornate gold top-1 rank glyph in and out of OCR · measured ~13% of
live frames miss it. One missed frame no longer loses the rank, and the podium's
decorative badges are excluded from the list parse by a y-filter: the rank strip
is scanned from the top for stable detection, then hits above the list's start
(`col_y_min`) are discarded in Python rather than cropping the image (cropping
shifts the 3x resize grid and can make the borderline glyph vanish at certain
offsets).

### Per-mode notes

- **dream_realm** · multi-day, multi-boss; has its own date-tab navigation
  instead of the standard reentry. One `dream_realm_scores` row per member per
  boss per scan day.
- **afk_stages** · progress is text (`Apex N`), not numeric points, so the parser
  is given a `value_re` to recognize the card; season comes from the DB, phase
  from the on-screen badge.
- **arcane_lab** · three numeric columns (difficulty / floor / points) assigned
  by nearest header x-position. The `Difficulty` and `Floor` column header
  strings are explicitly skipped as name candidates so they can't be mistaken
  for member names on the first visible frame.
- **honor_duel** · the viewer's own "My Rank: Unranked" slot is skipped so it
  can't steal the adjacent card's rank.
- **supreme_arena** · off Mon/Tue UTC; dismisses the Daily Calculation popup.
- **clashfronts** · not a rankings screen — taps the Battle Modes "Guild Mode"
  tab, then navigates to "Manage Sign-Ups"
  instead of tapping a Rankings button, and skips `apply_guild_filter()` (that
  screen is already guild-only). No rank numbers; each row is a signed-up
  member with a green/grey checkmark for selected/not-selected, read via
  `detect_tiers()`/`tier_for_row()` template matching rather than
  `parse_rank_rows()`. `clashfronts_signups` is a **full-list overwrite** each
  scan (`DELETE` then re-`INSERT`), not an upsert-by-key like the other
  per-mode tables — table membership itself is the "signed up" signal, so a
  member absent from one scan's rows must not linger as signed-up from a
  stale previous scan. Once sign-ups close, tapping the Clashfronts card leads
  to the battle deployment map ("Round 1", a "Deploy" button) instead of the
  roster — `_on_deploy_screen()` detects that via its "Deploy" button text
  (OCR, no template needed) when navigation fails to find "Manage Sign-Ups",
  presses back, and exits cleanly rather than surfacing `MODE_FAILED`.
- **guild_duel** · weekly, Monday-anchored (`current_guild_duel_period()`,
  mirrors `supreme_arena`'s Wednesday anchor but with no scan-window gating —
  crests accumulate Mon-Fri and any day's read is useful). Unlike every other
  mode, this Rankings screen has **no in-game guild filter at all** — it's a
  guild-vs-guild event and both guilds' contributors are listed together with
  their own guild tag under each name (e.g. `"RKF RiffRaff"`). `guild_duel.py`
  filters on that tag per row (`_is_our_guild()`, lenient substring/fuzzy@0.75
  match, tolerant of OCR noise on the tag) *before* name resolution, rather
  than relying on `resolve_names()`'s fuzzy@0.86 roster match to sort out
  which guild a row belongs to — a similarly-named member of the other guild
  could otherwise fuzzy-match onto one of ours and misattribute their crests.

Results are written to per-mode tables (`*_rankings`, `dream_realm_scores`,
`clashfronts_signups`) keyed by `member_id` (+ `scanned_at`, or `period_start`
for supreme_arena and guild_duel); the bot reads the latest scan per member
for `/member` (rankings) or `/clashfronts` (sign-ups). Each mode prints a
`<MODE>:`-prefixed status line to stdout that the bot parses and posts to
Discord.

---

## capture_ids.py

A separate ADB pass that populates `members.ingame_id` (the in-game "User ID") for any member that doesn't yet have one. Runs after the main roster scan.

**Flow:**

1. Query `members_needing_ingame_id()` -- members where `ingame_id IS NULL`.
2. Scroll through the guild member list (same scroll loop as the main scan).
3. At each stop, OCR `FRAMES_PER_STOP=2` spread frames and collect `(name, anchor_y)` pairs from `parse_member_anchors()`.
4. Resolve each name through the same roster matcher (`corrections → exact → fuzzy`) used by the main scan.
5. For each target found on screen: `tap(AVATAR_X, anchor_y + AVATAR_Y_OFFSET)` to open the profile popup, OCR the popup for the `User ID: <number>` string, call `set_ingame_id()`, then `back()` to return to the list.
6. Stop when all targets are found, or the list ends (two consecutive no-change frames).

An ID is never stored on two members. When the read ID already belongs to someone (`member_by_ingame_id`, which prefers a non-pending row), a pending row created by this same scan is folded into that member by `fold_new_pending_into()`: its one `member_snapshots` row moves to the owner (or is dropped when the owner was also read this scan, since snapshots are one row per week), the misread is saved as an `ingame_id` correction, and the duplicate is deleted. Any other clash is left alone with a warning. The function returns the folded names, and `scraper.py` prints `REVIEW_NAMES:` only after it runs, minus those names, so a misread recovered by ID never reaches the bot's review list.

The two-frame-per-stop approach mirrors the mode scans: a card whose name the OCR flubs in one frame is often clean in the next. The multi-sample union means the tap decision uses the best available read.

If a member's ID is not captured in one pass (the profile popup didn't render the ID in time), the script prints a warning and leaves `ingame_id` NULL so the next scan retries it.

---

## capture_template.py

Utility for maintaining the template PNG files. Run with no arguments to save a full screenshot as `screen_debug.png`. Run with a name and crop coordinates to save a template:

```powershell
python src\capture_template.py guild_button 760 1810 800 1850
# Saves src/templates/guild_button.png
```

Use this whenever a template match stops working · usually after a game UI update or BlueStacks display profile change.

### Critical: always use this script to capture templates

Never take a Windows screenshot of the BlueStacks window and crop it manually. The BlueStacks window can be any size on the desktop, but the game always runs internally at 1080x1920. `capture_template.py` pulls from ADB's internal screencap buffer at the true resolution · coordinates from a desktop screenshot of a resized window will be wrong and will cause template matches to fail silently.

Workflow for recapturing a template:

1. Navigate the game to the screen that shows the element you want to capture.
2. Run `python src\capture_template.py` (no args) to save `screen_debug.png`.
3. Open `screen_debug.png` in any image editor · hover the cursor over the element corners to read pixel coordinates from the status bar.
4. Run `python src\capture_template.py <name> <x1> <y1> <x2> <y2>` with those coordinates.
5. Open the saved template PNG and confirm it contains the correct UI element.

## Reference detail (moved from CLAUDE.md, 2026-12-25)

Full write-ups CLAUDE.md used to carry. CLAUDE.md keeps the rules and a one-line map; add new design detail here.

### Key Files
| File | Purpose |
|---|---|
| `src/scraper.py` | Main entry point · navigates game, captures screen, runs OCR · CLI flags for guild scan + each mode (see README.md) |
| `src/run_guard.py` | Per-run plumbing, set up only under `scraper.py`'s `__main__` (importing scraper in a test creates no log or lock) · `setup_run_logging` writes one `logs/scan-YYYYMMDD-HHMMSS.log` (UTC) per run, tees stdout/stderr into it, prints `LOG_FILE: <name>` first and keeps the newest 30 (`LOG_KEEP`) · `acquire_scan_lock` writes `scan.lock` (`{pid, started}`); a second run while a live scraper holds it prints `SCAN_BUSY: ...` and exits 4 (`BUSY_EXIT_CODE`), a stale or unreadable lock is replaced (liveness via `psutil` + cmdline, since `os.kill(pid, 0)` terminates a process on Windows) · `record_abort` is what both watchdogs call before exiting: prints `MODE_ABORTED: <mode> (<reason>)` and writes an `aborted` `scan_timings` row for the mode that was running (`set_current_mode`) · the bot reads `MODE_ABORTED`/`SCAN_BUSY`/`LOG_FILE` and treats a stop after the snapshot saved as a partial success · pinned by `test_run_guard.py` (including a subprocess that aborts from a watchdog thread with stdout piped, then `os._exit`) |
| `src/nav.py` | Screen navigation via ADB + template matching · screen-aware routing back to guild home | · waits: `_wait_until_stable` uses a real clock (its timeout used to count only its sleeps, so a 4s timeout cost 11 to 16s on an animated screen) · `_wait_until_arrived(is_there)` returns the moment a target shows, `_tap_to_reach` polls for the target, and `_ocr_tap_text(timeout=)` retries until the target shows, so chained OCR taps no longer wait for stillness first · pinned by `test_nav_waits.py` (including an AST guard against a bare wait directly before an OCR tap)
| `src/device.py` | ADB interface (screenshot, tap, swipe, scroll) · leak-free `_shell`, retry/restart logic |
| `src/ocr.py` | Shared OCR wrapper (RapidOCR PP-OCRv5, v3 fallback) · `ocr_image()` runs the v5 engine with `use_cls=False`: the text-angle classifier flipped near-rotation-symmetric names (`XIII'th` read as `4.IIX`, dropped as unmatched from the Clashfronts scan) and the game UI never renders rotated text, so the classifier only adds flips · pinned by `test_ocr_no_angle_classifier.py` |
| `src/parser.py` | Extracts structured `Member` data from OCR results · `NAME_X_MIN`, `PURE_POWER_RE`, `TOTAL_RE` live here |
| `src/db.py` | DB helpers · owns the shared schema (members, snapshots, member_snapshots, name_corrections, member_name_history, dream_realm_bosses, dream_realm_boss_aliases, dream_realm_scores, afk_stage_rankings, arena_rankings, supreme_arena_rankings, honor_duel_rankings, arcane_lab_rankings, clashfronts_signups, guild_duel_rankings) · `guilds`/`warbands` are bot-owned (see below) · schema changes: ALTER guild.db once, fold into the CREATE · `validate_names()` returns `tuple[list[Member], list[str]]` · `RosterResolver.resolve()` tries the raw OCR'd name first, falling back to `_strip_merged_tag()` only if that fails (see Gotchas) · `resolve_names()`'s exact-match fallback excludes `pending=1` rows (see ID-Assisted Name Resolution) · `member_by_ingame_id()`/`members_missing_ingame_id()` support that same feature, both treating `ingame_id = ''` the same as `NULL` |
| `src/capture_template.py` | ADB screencap → crop → save template |
| `src/capture_ids.py` | Standalone safety-net pass over the guild list for any member still missing an `ingame_id` after the main scan's `make_id_fallback_hook` already ran · unconditional early exit when nobody needs one · calls `mark_progress()` on real work now (didn't before — see ID-Assisted Name Resolution) · never stores an ID that another member already owns: a pending row created this scan is folded into the owner (`db.fold_new_pending_into`, narrow merge, one snapshot row only) and dropped from `REVIEW_NAMES`, which `scraper.py` now prints after this pass (2026-12-24) |
| Crown badge (2026-12-24) | A game update put a crown badge right after every guild-list name; OCR reads it as one random CJK/kana glyph glued on (`Ash谐`, `Ash逝`), different each read, so exact-text corrections never repeat · `_clean_token` drops a single such glyph after 2+ Latin/Cyrillic letters (`_BADGE_GLYPH_RE`), and the ID fallback hook finds its row by cleaned core, not raw text · the same update shifted the header row ~30px right, which pushed the 310px `guild_members_indicator` template off-screen (trimmed to 290px, b90e161) |
| `src/import_history.py` | One-time historical import script (10 snapshots, 10/10/2025–5/3/2026) |
| `src/modes/common.py` | Shared vote plumbing for the ranking-mode scans (multi-frame consensus voting) · `RankRow.texts` collects any non-numeric text near a row beyond name/rank/points, including a second line under the name · `scroll_scan()`'s `on_stop` hook + `make_id_fallback_hook()` (see ID-Assisted Name Resolution) | · `scroll_scan` hands each frame to an `OcrPipeline` worker: modes with no `on_stop` hook collect a stop's parse at the top of the next iteration, so OCR hides behind the swipe and settle wait (the no-new-keys stop can land one stop late), and hooked modes collect before the hook · `RankStripCache` reuses the rank-strip OCR hits within a stop unless a podium is detected or the strip changed · pinned by `test_ocr_pipeline.py` and `test_rank_strip_cache.py`
| `src/modes/ocr_pipeline.py` | `OcrPipeline`: one background worker that runs OCR and parsing of captured frames in submission order · only one thread ever uses the OCR engines · `close()` waits for the running job and cancels queued ones |
| `src/modes/dream_realm.py`, `arena.py`, `afk_stages.py`, `supreme_arena.py`, `honor_duel.py`, `arcane_lab.py`, `guild_duel.py`, `guild_duel_damage.py`, `horn_rally.py` | Per-mode ranking scans · read every ranking card across many frames, resolve by majority vote · all but `guild_duel.py`, `guild_duel_damage.py` and `horn_rally.py` wired to `make_id_fallback_hook()` |
| `src/add_guild_duel.py` | CLI to add/correct one Guild Duel row by hand, or `--missing` to list active members the scan didn't capture · same logic as the bot's `/guildduel` |
| `src/modes/clashfronts.py` | Scans the Clashfronts "Manage Sign-Ups" roster (not a Rankings screen) · name + selected/unselected checkmark per row, full-list overwrite · detects and skips the post-signup deployment map |
| `src/templates/` | OpenCV template images · must be captured via ADB |

### Game-progress watchdog
A second, independent heartbeat from the ADB one above: ADB can keep
responding (screenshots and taps all succeed) while the game itself is
genuinely stuck — e.g. a client-side hang where Back stops producing an
expected screen transition. That's exactly what caused a real incident
(2026-08-17): `navigate_home` had no direct way to recognize the overview map
(only three landmarks: guild_members, guild_home, the Exit-game popup after
Back), so when Back stopped producing that popup, it looped through
`max_attempts` and got endlessly re-tried by the outer navigation loops —
with the ADB-stall watchdog never tripping, since every ADB call kept
succeeding.

- `device.py` `mark_progress()`/`seconds_since_progress()`: a second
  heartbeat, updated only on confirmed game-state advances (a nav landmark
  reached, a scroll finding new rows) — never on a bare successful ADB call.
- `nav.py` `_is_at_overview()` — a direct `battle_modes_btn` check, added as
  a fourth `navigate_home` landmark alongside the three above, so reaching
  the overview no longer depends solely on the Back→popup round-trip.
- `scraper.py` `_start_game_progress_watchdog` — restarts the game if no
  confirmed progress for `NO_PROGRESS_SECONDS` (300): `device.restart_game()`
  (`am force-stop` + relaunch via package `com.farlightgames.igame.gp`), then
  `nav.wait_for_boot()` — a fresh launch lands on the "Tap to begin your
  journey" title screen, not a scannable state, so this taps through it (and
  any popup/announcement chain after) until `_is_at_overview` confirms
  arrival. Then hard-exits, same shape as the ADB-stall watchdog (this script
  runs fresh per `/scan`) — leaves the game in a real scannable state for the
  *next* invocation rather than stuck at the title screen.
- Modeled on AdbAutoPlayer's (`C:\vscode\AdbAutoPlayer`, a sibling repo kept
  around as a reference, not a dependency) separate activity-timeout watchdog
  + `restart_game` pattern — see its `game/_lifecycle_mixin.py` and
  `util/execute.py`'s watchdog thread for the original design this was
  adapted from.

### Scan Speed (2026-11-12)
Design `docs/superpowers/specs/2026-11-12-scan-speed-design.md`, plan `docs/superpowers/plans/2026-11-12-scan-speed.md`. Waiting, not work, dominated scans: a screenshot costs a fixed ~0.7s, a full-frame OCR ~0.4 to 0.5s, the rank-strip OCR ~1.1 to 1.3s.
- **Measured live A/B** (`ocr_lab/capture_entries.py` on old vs new code, `ocr_lab/diff_entries.py` to compare): Arena old 181.5s and 161.6s, new 121.8s and 135.5s (roughly 20 to 30% faster, a handful of runs, the old code itself varies by about 20s), same 11 scroll stops. Live ranks and points move between any two runs (two OLD runs differ by 4 entries), so compare with that noise in mind; Lilith's points were missing in one of two new runs and Sulzak's in every run (unresolved). Horn Rally 64.3s and 72.0s old, 45.6s new, on a list that grew during the runs. Not yet run live on the new navigation: Guild Duel, Clashfronts, Dream Realm multi-day, Supreme Arena, AFK Stages.
- **`RankStripCache` does not fire on podium modes.** On Arena the winner podium is permanent on every frame (y about 488 to 531), so `_podium_y` is always set and the approved rule 'recompute while a podium is detected' bypasses the cache on every frame. Relaxing it is an accuracy trade, not a free win: `stress_rank_scan.py` on a fresh Arena list read the #1 glyph by OCR on 11 of 20 frames and needed the template fallback for the other 9. Open decision for Daniel.
- **Background OCR only fully helps modes without an `on_stop` hook** (Guild Duel, Guild Duel Damage, Horn Rally, Clashfronts). Hooked modes (Guild, Arena, Supreme Arena, Dream Realm, AFK Stages, Honor Duel, Arcane Lab) need parsed names before they scroll, so only frame 1's parse overlaps frame 2's capture.
- **Live A/B harness gotchas:** `scroll_to_top` cannot reach the top of a list, leave the screen and go back in to get a fresh top. Run it with `PYTHONIOENCODING=utf-8` or a log line with an arrow fails to print. The game freezes sometimes (frames identical, taps and Back ignored, process alive), which needs a restart, not a nav fix.
- **Adjacent finding, not built:** `make_id_fallback_hook` runs `ocr_image(stop_img)` again on a frame `scroll_scan` already read, about 0.4 to 0.5s per tapped name.

### Clashfronts (sign-up/selection tracking)
New guild event (recurring, ~3 weeks apart, exact cadence still unclear).
Members sign up guild-wide; leadership selects/approves a subset (30 slots
seen so far) via the in-game "Manage Sign-Ups" screen — one screen, one row
per signed-up member, a green (selected) or grey (unselected) checkmark per
row. No rank numbers on this screen at all.

- Nav is NOT `navigate_to_mode()` — that function always ends by tapping a
  Rankings-style control, wrong destination here. `navigate_to_clashfronts_signups()`
  in `nav.py` first taps the Battle Modes "Guild Mode" tab (`_tap_guild_mode_tab`,
  shared with Guild Duel · the screen opens on Routines since the 2026-10-21 game
  update · confirmed with the user that the Clashfronts card lives under Guild
  Mode, not yet verified by a live scan), then reuses the card-tap/OCR-scroll
  portion but OCR-taps `"ManageSign"`
  instead (the wrapped two-line button "Manage Sign-Ups" OCRs as `"ManageSign"` +
  `"Ups"` in separate blocks — targeting "Manage" alone only scores 0.75 fuzzy-match
  against `_ocr_tap_text`'s 0.82 threshold, found live before it shipped).
- No `apply_guild_filter()` — this screen is inherently guild-only already.
- `parse_rank_rows`/`_scan_rank_column` don't apply (no rank numbers) — `clashfronts.py`
  has its own name-block parser, checkmark state read via the existing
  `detect_tiers()`/`tier_for_row()` template-match pattern (`templates/clashfronts/tier_selected.png` /
  `tier_not_selected.png`, captured live — hue_tol=10 cleanly separates green/grey).
- `clashfronts_signups` table: single kept scan, **full-list overwrite**
  (`save_clashfronts_signups()` does `DELETE` then re-`INSERT`, not
  `INSERT OR REPLACE` merge) — a member absent from this scan's rows must NOT
  linger as "signed up" from a stale previous scan.
- **Checkmark misread bug found and fixed**: the floating scroll-nav button
  (a circular down-arrow that overlays the bottom-most visible row) corrupts
  that row's checkmark template match in whichever frame it lands there.
  `tier_for_row` returns `None` for an unreadable checkmark, but `_parse`
  originally collapsed that to `False` (`tier == "selected"`) — an occluded
  GREEN check therefore cast a confident False vote that competed with (and
  sometimes won against) the clean True reads of the same row from other
  scroll stops. Caught via the game's own "30/30 participants" counter as a
  ground-truth invariant: a full scan only produced 26 `selected=True` rows,
  with the 4 missing ones appearing as isolated `False`s inside an otherwise
  unbroken True run — a monotonicity violation, since selected members always
  sort before unselected ones. Fixed by making `_parse` emit `None` (abstain)
  for an unreadable checkmark instead of `False` — `_vote_entries` already
  drops `None` values per-field, so occluded frames stop competing and the
  clean reads decide. Re-verified: raw voted entries now show exactly 30
  `True` with a clean True→False boundary, matching 30/30 exactly.
- Verified live end-to-end after the fix: 69/70 raw voted entries resolved
  and saved (30 selected, 39 not-selected, matching 30/30 exactly), 1
  unmatched correctly dropped via `REVIEW_NAMES` (not written, zero pending
  members created — resolves against the real `members` table exactly like
  every other mode scan).
- `capture_template.py` had a latent bug fixed alongside this: `cv2.imwrite`'s
  return value was never checked, so a nested-path template name (e.g.
  `clashfronts/tier_selected`) silently saved nothing when the subdirectory
  didn't exist yet, while still printing "Saved". Now uses
  `mkdir(parents=True)` and checks the write succeeded.
- **Post-signup deployment screen**: once sign-ups close, tapping the
  Clashfronts card leads straight to the battle deployment map ("Round 1", a
  "Deploy" button) instead of "Manage Sign-Ups" — nothing to scan there.
  `navigate_to_clashfronts_signups()` (in `nav.py`) checks for this screen
  (OCR for "Deploy" button text, no template needed) the moment the
  "ManageSign" button isn't found, and raises the dedicated
  `ClashfrontsDeployScreen` exception immediately rather than exhausting all
  `flow_attempts` retries first — a plain "wrong screen" miss still falls
  through to the normal re-home-and-retry loop. `clashfronts.py`'s `scan()`
  catches that specific exception, presses back, and exits cleanly with a
  `CLASHFRONTS:` status line instead of surfacing `MODE_FAILED`. Originally
  this check lived only in `clashfronts.py`'s except-block (after retrying 3
  full nav cycles for nothing) — moved into the retry loop itself so the
  deploy screen is detected on the first miss. Same shape as
  `supreme_arena.py`'s inactive-screen handling, but text-detected rather than
  template-matched since "Deploy" is plain button text.
- **Not-active detection (2026-08-23)**: separate from the deploy screen
  above — when the Clashfronts card never appears on Battle Modes at all
  (event genuinely not running this cycle), `navigate_to_clashfronts_signups()`
  now raises `ClashfrontsNotActive` instead of a bare `RuntimeError`, only
  when *every* flow attempt's failure point was specifically "card not
  found" (a `card_never_found` flag flips permanently false on any other
  failure step, so a mixed bag of failure reasons still falls through to
  the generic error + debug screenshot). `clashfronts.py` catches it and
  prints a clean skip line — no `press_back()` needed since nav never left
  Battle Modes on this path.

### Guild Duel (weekly crest tracking)
New recurring guild-vs-guild event (weekly). Members earn "crests" Mon-Fri;
Sat-Sun the guild spends them attacking a boss. An end-of-event "duel merit"
stat is expected eventually but its shape is unknown until a full cycle
completes — not tracked yet, intentionally out of scope.

- Ranking screen ("Guild Duel Total Crest Rankings") is laid out like every
  other mode's Rankings screen (podium + gray-numbered list, rank left,
  numeric value far right) — `parse_rank_rows()`/`scroll_scan()` needed no
  changes for the layout itself.
- **No in-game guild filter exists on this screen** — unlike every other
  mode, both guilds' contributors are listed together, since this is a
  guild-vs-guild event and the Rankings screen shows both sides. Each row
  carries its own guild tag directly under the member's name (e.g.
  `"RKF RiffRaff"`, coincidentally the same string as the `RKF RiffRaff`
  *warband* name in `SEED_WARBANDS` — unrelated collision, harmless since
  `_warband_skip_set()` already keeps warband names out of name detection).
  `guild_duel.py`'s `_is_our_guild()` checks that tag (lenient
  substring/fuzzy@0.75 match against `"rkf riffraff"`, tolerant of OCR noise
  on the tag) and drops any row that isn't ours *before* name resolution —
  deliberately not relying on `resolve_names()`'s fuzzy@0.86 roster match to
  sort out which guild a row belongs to, since a similarly-named member of
  the other guild could otherwise fuzzy-match onto one of ours and
  misattribute their crests.
- Getting the guild tag into reach of that check required a shared-code fix:
  `parse_rank_rows()`'s fallback path only collected extra text blocks at
  `x > 700` (tuned for right-side info like Dream Realm's score), but the
  guild tag sits in the name's own x-range, one line below it. Widened to
  `x > rank_x_max` (any non-numeric block near the row, excluding the name's
  own block) — verified safe for the two other consumers of `row.texts`
  (`dream_realm.py`, `afk_stages.py`), since both pattern-match specific text
  shapes rather than taking the first available block.
- **Found and fixed a pre-existing name-truncation bug while verifying this
  live**: `parse_rank_rows` used to strip what it guessed was an OCR-merged
  server tag off the end of every name (`"Kits282"` → `"Kit"`), via a regex
  matching a trailing `[Ss]?\d{3,4}` shape. That guess is unresolvable from
  the string alone — it also silently truncated real names ending in digits
  or "s" (`"Scorpion175"` → `"Scorpion"`, unmatched despite an existing
  `name_corrections` entry keyed on the untruncated name; `"Crysallis"` →
  `"Crysalli"`, luckily still fuzzy-matched so it wasn't visibly broken).
  Fixed by moving the strip into `RosterResolver.resolve()` as a fallback: try
  the raw OCR'd name against the full alias/exact/normalized-core/fuzzy chain
  first, only fall back to `_strip_merged_tag()` if the raw name doesn't
  resolve. Preserves the original merged-tag case (`"Kits282"` fails raw →
  strips to `"Kit"` → resolves) while no longer mangling real names before
  they ever reach the resolver. Verified live: 47/47 names matched on the
  next scan (up from 45/46), zero regressions.

### Weekly Battle Report scan (replaces daily scan)

The scan no longer reads the live daily "Guild Duel Total Crest Rankings"
screen. It now reads the "Battle Report" screen once a week, which shows the
previous week's FINALIZED per-member crest totals — confirmed live to stay
stable and correct for the entire following week (rolls over exactly at
Monday 00:00 UTC, no lag).

- Nav path: Battle Modes → "Guild Mode" tab (Battle Modes now opens on a
  "Routines" tab; the tab label wraps, OCR returns just the "Guild" fragment,
  so that is tried first with the whole string as fallback · other modes stay
  on Routines and are unaffected) → Guild Duel card → lands on a "Preparation Phase"
  team-matchup tab by default (no Battle Report button there) → OCR-tap the
  "Elite Duelers" bottom-nav tab → OCR-tap "Battle Report" (top-right).
  `navigate_to_guild_duel_battle_report()` (`nav.py`) drives this directly
  rather than reusing `navigate_to_mode()`, since that helper's generic
  "tap Rankings" step overshoots past Elite Duelers onto the OLD daily
  rankings screen instead. The "Battle Report" button's wrapped two-line
  label OCRs as separate "Battle" / "Report" blocks (confirmed live,
  ratio 0.63 against the joined string — below the 0.82 match threshold),
  same class of issue as the "ManageSign" split below — the tap target is
  the single word "Battle".
- `get_guild_duel_period()` (`db.py`) gates the scan: computes the period via
  the pure `guild_duel_period_key(now)` — the Monday of the week Battle
  Report is currently displaying, which is one week BEHIND the most recent
  calendar Monday (e.g. on the Monday 00:00 UTC rollover itself, Battle
  Report has just switched to showing the PRIOR week, not the day's own
  Monday) — and returns `None` if that period already has a row with crests (a weekend damage-only row does not count). The daily
  `--guild-duel` CLI invocation becomes a fast no-op most days, and a
  missed/failed Monday run self-heals by retrying on the next day's scrape
  until it succeeds. `guild_duel_period_key`'s boundary math is covered by
  a standalone assertion script (`test_guild_duel_period.py`, repo root) —
  the first implementation had an off-by-one-week bug (returned the current
  week instead of the prior one) that only the multi-date assertions caught,
  not a single day's live run.
- The Battle Report card has a reward-icon banner above the list (numeric
  values measured at y=761-762 on a 1080x1920 capture) that
  `list_y_min=850` excludes from being read as row data (first real row
  measured at y=908) — and no hero/podium section (unlike Dream Realm/Arena).
- Uses its own `guild_duel_scroll_down()` (`device.py`) instead of the
  shared `scroll_down()` — the Battle Report popup's visible list area is
  shorter than the full Rankings screen the default swipe was tuned for.
- **Smallest list window of any scan (2026-10-26)**: about 485px visible (y 850
  to the viewer's pinned own-row bar at ~1335) against a 163px card, so the
  content may move at most ~320px per stop or rows pass without ever being fully
  visible. The old 310px swipe moved it ~425px, so rows landed half under the
  pinned bar (guild tag cut, dropped by `_is_our_guild`) or half under the
  banner (name cut, misread), and Caernafon (ranked 4-6) was missed most weeks.
  Now a 180px swipe (~245px, three live measurements within 5px, ~1.5 rows),
  one frame per stop with `settle_region`, `max_scrolls=160` (the list is ~177
  rows, ~120 stops). A scan takes ~22 minutes, up from ~12. A `--force-rescan`
  only overwrites rows it reads: members who left the guild since keep their old
  row (other guilds' rows are dropped by the tag check).
- **Stop-condition fix (2026-08-24)**: `scroll_scan`'s default early-stop
  (`require_new`: break after 5 consecutive stops with zero *new* keys)
  conflated "no rows kept this stop" with "list ended" for this mode
  specifically — a stop full of other-guild rows produces zero kept rows
  after `_is_our_guild()` filtering, which looked identical to genuinely
  reaching the end. Confirmed live: a real scan stopped after only 6 stops
  of a ~180-row list, saving just the viewer's own sticky row. Fixed by
  giving `scroll_scan` `require_new`/`no_change_limit`/`max_scrolls`
  params; Guild Duel passes `require_new=False` (trust only real screen
  change via `no_change_limit=4`, more tolerant than the shared default of
  2 since the swipe distance is itself unconfirmed) and `max_scrolls=90`
  (1.5x the ~60-scroll math for a 180-row list at ~3 cards/scroll, to
  absorb misfires/duplicate reads). `mark_progress()` now also fires on
  real scroll change (not just new kept rows), since a long other-guild
  stretch would otherwise starve the 300s game-progress watchdog.
- Single pass only. After the save, `scan()` prints `GUILD_DUEL: missing N
  active member(s): ...` (`get_guild_duel_missing(period)` in `db.py`: active,
  non-pending members with no row with crests for the period, counting hand-added rows) ·
  the bot's `/scan` reply forwards any `GUILD_DUEL:` line. No automatic second
  pass: the sticky viewer row is unrecoverable, so a retry could never close
  that gap. Fill gaps with `python src/add_guild_duel.py "<name>" <rank> <crests>`
  (`--missing` lists, `--period` overrides) or the bot's `/guildduel add`.
- `--force-rescan` CLI flag (`scraper.py`) bypasses `get_guild_duel_period`'s
  already-saved-this-week gate for a manual re-scan; `save_guild_duel` is an
  UPSERT on `(member_id, period_start)` that rewrites only `rank`, `crests` and `scanned_at`, so re-saving overwrites
  cleanly and a weekend `damage` value survives.
- **Known accepted gap**: the viewer's own row is sticky (pinned at a fixed
  position regardless of scroll position), occluding whatever real member
  row would otherwise be there in every sampled frame. Confirmed unavoidable
  even scrolling manually by hand (the row drops back into place the instant
  the scroll gesture ends) — accepted as an unrecoverable limitation, not
  engineered around with a completeness check.
- Migration: the daily-scan data for the transition week (period_start
  2026-07-06, 83 rows) was deleted and re-seeded from a real Battle Report
  scan (81 rows; top crest values matched what was visible on screen) rather
  than left mixed with daily partial reads.
- `_is_our_guild()` per-row guild-tag filtering (see above) is unchanged and
  still applies on this screen.

### Horn Rally attendance scan (`horn_rally`)

- What: who showed up to a Horn Rally (a one-day guild event), nothing else. `--horn-rally`, bot toggle `SCAN_HORN_RALLY` (off by default). Table `horn_rally_attendance (member_id, event_date, scanned_at)`, PK (member_id, event_date): a row means present, absence is no row. `event_date` is the horn's own date: the horn always runs on a Friday and ends 00:00 UTC Saturday, and the list stays viewable afterwards, so `event_date_for()` in `modes/horn_rally.py` maps the scan time to the most recent Friday on or before its UTC date (a Saturday-Thursday scan still counts for that Friday). A re-scan for the same Friday only adds newcomers (scanned_at refreshes) and later Fridays are new rows; nothing is ever deleted. If the horn ever moves off Friday, change `FRIDAY` there. Meant to feed participation reporting.
- Route (`nav.navigate_to_horn_rally_rankings`): overview, Battle Modes, OCR-tap the `Events` tab, OCR-tap the `Horn Rally` featured banner, OCR-tap `Rankings` (top right), confirmed by a `damage` title block near the top ("Member Damage Rankings"). No banner means no horn is open: `HornRallyNotActive`, the mode prints `HORN_RALLY: ... Skipping.` and returns `skipped`. The list is already guild-only, so there is no filter step.
- Parser (`modes/horn_rally._parse`): anchors each row on its `Total Damage` label and takes the name beside it, NOT `parse_rank_rows`, because the stylised rank-1 glyph is unreadable by OCR and a rank-keyed parser drops the top member. Labels outside y 750-1660 are ignored so a card cut by the podium or the bottom edge is read whole at the next stop. Rank and damage are never read.
- Scroll: reuses `guild_duel_damage_scroll_down` and a settle region over the list (same card pitch as the merit list), `require_new=False`, `no_change_limit=3`, `max_scrolls=40`. First live run (2026-11-06): 80 of 80 names matched, 24 stops, about 3.8 min total. No ID fallback hook: unmatched names print `REVIEW_NAMES` and are not saved.
- Tests: `test_horn_rally.py` (repo root, plain script, temp DB), parse cases use OCR blocks captured live.

### Weekend damage scan (`guild_duel_damage`)

- Reads each member's total boss damage from the live "Total Duel Merit Rankings" list and saves it as `damage` (a raw integer, `567B` is 567000000000) plus `damage_scanned_at` on that week's `guild_duel_rankings` row. The Monday Battle Report scan fills `crests` and `rank` on the same row, so a row can be damage-only, crests-only or both. Anything meaning "has crests" filters `crests IS NOT NULL` (`get_guild_duel_period`, `get_guild_duel_missing`), and both saves are UPSERTs that touch only their own columns.
- Window: Saturday 00:00 to Sunday 23:59:59 UTC only (`guild_duel_damage_window_open`). Monday 00:00 UTC resets the screen to zero, so outside the window the mode skips and writes nothing (`--force-damage` overrides; `--force-rescan` deliberately does not, so redoing crests can never open the damage window). The period key is this week's Monday (`guild_duel_damage_period_key`), the same date `guild_duel_period_key` returns once the Battle Report is readable.
- Route: shared `_enter_guild_duel_card()` (Battle Modes, Guild Mode tab, Guild Duel card), then, during the battle phase, the card lands in the guild hall: tap the in-world "Guild Duel" sign, then "Details" on the boss screen. Never taps Elite Duelers. `navigate_to_guild_duel_battle_report` uses the same helper but cannot be live-checked during the battle phase (no Elite Duelers tab on the hall landing); verify it on a Monday.
- Parser: `rows_from_blocks()` pairs each damage value with the name above it and the guild tag below it by position and does NOT use `parse_rank_rows`: rank 1 is an ornate glyph OCR never reads, so a rank-keyed parser silently drops the top row. The list mixes both guilds, so rows drop on the guild tag. The pinned own-row bar pairs with its own damage, never the row it covers. Card geometry constants at the top of `modes/guild_duel_damage.py` were measured on a 1080x1920 capture.
- Scroll: `guild_duel_damage_scroll_down()` (swipe distance is the named constant `device.GUILD_DUEL_DAMAGE_SWIPE`, tunable), about 3 rows per swipe. The list keeps moving about 3.4 s after a swipe returns (measured), so the scan passes `settle_region` to `scroll_scan`, which replaces the fixed 1.2 s pause with `wait_until_settled` (poll until two list-region screenshots differ by under 0.5, cap 6 s, read anyway with a warning) and reads one frame per stop (`frames_per_stop=1`; a second frame of a settled screen is the same image). The list ends around stop 45 (it was stop 35 on an earlier, shorter list). The end-of-list check used to compare whole frames, and the animated podium and background alone differ by 1.5 to 1.6 (its threshold), so it never fired and the scan idled to `max_scrolls=70`, about 27 wasted stops (roughly 230 s) in the 2026-10-25 log; with `settle_region` set it now compares the list region only (idle diff 0.00), so the scan ends after `no_change_limit=4` unchanged stops past the end. `require_new=True` was rejected on purpose: it stops after 5 stops with no new names and would save nothing in a week where the opponent holds the first 15 rows.
- Unmatched names print `REVIEW_NAMES` and are not saved (membership belongs to the roster scan). The damage scan also prints `GUILD_DUEL_DAMAGE: unmatched '<name>' · saw <damage>` for each one (forwarded to the `/scan` reply) so the person can be found by value on the in-game list. **Follow-up (deferred by the user): do the same for every other scan mode** · `resolve_entries` in `modes/common.py` prints only the unmatched name, so the value that scan read is lost; extending it to show each mode's read value would let you find the row on screen and then rescan or fix it by hand. Tests: `test_guild_duel_damage.py` (repo root, plain script, temp DB). Bot side: off by default (`SCAN_GUILD_DUEL_DAMAGE`). Design and plan: `docs/superpowers/specs/2026-10-24-guild-duel-damage-scan-design.md` and the matching plan.
- **Clipped rows** (`modes/damage_clip.py`): the viewer's own row is a pinned bar at the top (after the scroll passes their rank), at the bottom (before it), or an ordinary row while their rank is on screen. A row sliding under the bar or off a list edge is cut in half and reads as junk in every engine (`McShake` with its top hidden reads `IviCJiiaKe`), so `_parse` keeps a row only when its whole card (`damage_y - 104` to `damage_y + 58`) sits inside the list window (y 710 to 1733) and does not overlap the own-row card. The own card is found as one 150 to 175 px dark run (median brightness under 195) in x 420 to 760; if it is not found the edge check still applies. Each row is fully clear at some stop (clear window about 850 px against a 560 px swipe), so skipped reads are read in full later; the scan prints how many were skipped.
- **Duplicate reads** (`modes/damage_dedupe.py`): runs before `resolve_entries`. An unresolved read with exactly the same damage as a resolved member and a clearly similar name (score at least 0.7, at least 0.15 over the runner-up, after folding Cyrillic and `IvI`-as-`M` look-alikes and allowing a 1 to 2 character leading tag) is dropped as a duplicate with a printed `GUILD_DUEL_DAMAGE: merged 'X' into 'Y' (same 311B)` line, so it never reaches `REVIEW_NAMES`. Damage alone never merges: values are rounded to billions and collide (three members tied at the same value in one week).
- **Cyrillic names** (`modes/damage_cyrillic.py`): production reads with the Chinese/English recognizer, which writes Cyrillic names as Latin look-alikes. Name-column blocks are re-read with the PP-OCRv5 Cyrillic recognizer (`ocr.read_cyrillic`, lazy) and replaced only when the result is mostly Cyrillic letters (60 percent or more) at confidence 0.8 or higher; Latin, CJK and empty results never replace. A read that already resolves to a roster member is replaced only by a Cyrillic read that resolves to the same member (`resolve_fn`), so a Cyrillic-named member still stored under Latin look-alikes cannot start failing to match; an unresolved read is replaced so the real name shows up in the review list. Members renamed to their Cyrillic names so far: `Найхэ`, `БоссМразей`, `Йона` (look-alike spellings kept as `name_corrections` aliases). `db._NAME_CHAR_RE` gained the Cyrillic range, so Cyrillic names now join `_normalized_roster`.
- **Debug frames** (`modes/damage_frames.py`): the screenshot behind any read that did not resolve is written to `debug_unmatched/` (git-ignored, member names are on screen; names are `<UTC time>_<damage>_<n>.png`, never the member name; pruned after 14 days, at most 20 frames per scan) and the unmatched line ends with `· frame <path>`.
- **Reset guard**: `save_gate()` re-checks the weekend window just before saving. A scan that ran past Monday 00:00 UTC read the reset screen and saves nothing (prints `window closed during the scan, not saving`); saving fewer members than an earlier scan of the same week only warns. Start the final weekend scan with time to spare (it takes about 10 minutes).
- Tests: `test_damage_clip.py`, `test_damage_frames.py`, `test_scroll_settle.py`, `test_damage_dedupe.py`, `test_damage_cyrillic.py`, `test_guild_duel_damage.py`, `test_parser_title_warning.py` (the roster parser's missing-title warning). Lab for replaying saved frames and comparing OCR variants: `ocr_lab/` (scripts committed, `ocr_lab/data/` ignored). Design: `docs/superpowers/specs/2026-10-25-damage-scan-clipped-rows-design.md`.

### ID-Assisted Name Resolution (2026-08-24)

A member's in-game User ID (`members.ingame_id`, captured via a tap on their
profile avatar → "User ID:" text in the popup) is permanent once known — it
never changes, unlike a display name OCR can garble differently every scan.
`make_id_fallback_hook()` (`modes/common.py`) uses that: for the 6
guild-filtered ranking modes (Arcane Lab, Dream Realm, AFK Stages, Arena,
Supreme Arena, Honor Duel) plus the guild scan itself, a row whose OCR'd name
fails to match anyone — or matches someone with no `ingame_id` on file yet —
gets tapped for its ID while still on screen, either resolving the row to its
real identity or backfilling the missing ID.

- **Not Guild Duel or Clashfronts**: Guild Duel's unfiltered ~180-row
  mixed-guild list would mean chasing far more other-guild misses than the
  tap cost is worth; both keep plain `resolve_entries()` with no hook.
- **Rides along on the scroll `scroll_scan` already does, per stop** — not a
  separate follow-up pass. An earlier design *did* do a second pass with its
  own re-navigation (needed to reset scroll position); that broke Arcane Lab
  live — `device.scroll_to_top()`'s up-swipe collapses that mode's list when
  it over-scrolls past the top, stranding the target row off-screen
  mid-pass. Tapping in-place while the row is already visible sidesteps that
  whole class of problem, and turned out faster overall despite the extra
  tap (no full re-navigation needed).
- `scroll_scan` gained an `on_stop(stop_img, stop_frame_entries)` hook,
  called once per scroll stop (right after that stop's `frames_per_stop`
  reads are collected, before scrolling on) — every existing caller that
  doesn't pass it is unaffected. Deliberately uses the SAME 2-frame stop
  vote as the rest of the scan for match/no-match decisions, not a stronger
  redundancy — a row rarely reappears after scrolling past.
- A resolved-by-ID identity is taught back via `save_correction()`
  (`ocr_name` → `canonical_name` in `name_corrections`), NOT by injecting
  `member_id` into the entry dict — `_vote_entries`/`resolve_entries` group
  observations by fuzzy name text with no `member_id` concept, so there's no
  clean seam to inject a resolved identity downstream. Since `_vote_entries`
  builds its own fresh resolver at the very end of the SAME `scroll_scan`
  call, a correction saved mid-scroll is picked up automatically by that
  run's own final vote, with zero special-casing needed.
- Guild scan wiring (`scraper.py`) passes `capture_ids.py`'s already-tuned
  `AVATAR_X`/`AVATAR_Y_OFFSET` (120/55, guild-list card layout) rather than
  the ranking-card constants — `make_id_fallback_hook()` takes them as
  optional params, defaulting to the ranking-card values. On a genuinely
  brand-new (never-seen) member, the ID lookup will also fail (they're not
  in `members` yet either way) and correctly falls through to today's
  pending-member flow — there's no cheap way to tell "new member" from
  "existing member, badly garbled name" before tapping, so every unmatched
  guild-scan name gets one tap attempt.
- `RANK_CARD_AVATAR_X`/`RANK_CARD_AVATAR_Y_OFFSET` (`modes/common.py`, `215`/
  `12`) are measured live against Arcane Lab's Rankings screen (name-block
  anchor at `(414,783)`, avatar portrait center at `~(215,795)`) — an
  initial placeholder guess (`120`/`55`, copied from the guild-list layout)
  was confirmed wrong live ("way too high"). Cards share the same basic size
  across ranking modes, so one measured constant should cover all of them.
- `capture_ingame_ids()` (the older, separate standalone pass over the guild
  list, still run after `scrape_guild()`'s main scroll as a safety net) has
  an unconditional early exit — `if not members_needing_ingame_id(): return`
  — so it costs nothing once the hook has already covered everyone during
  the first pass. This existed before tonight; what changed is that it's
  now reliable (see the `ingame_id = ''` bug below).

### Two bugs found via live testing while building this

- **`ingame_id` stored as `''` (empty string) is invisible to `IS NULL`
  checks** — happened from a manual DB edit that cleared the field (most
  DB tools write `''`, not `NULL`, on "clear"). `members_needing_ingame_id()`
  and `members_missing_ingame_id()` both now check
  `(ingame_id IS NULL OR ingame_id = '')`. Confirmed live twice: once via
  `capture_ingame_ids()` silently skipping two members whose IDs had been
  manually cleared for testing, printing "All members have an in-game ID."
- **`resolve_names()`'s exact-match fallback matched unreviewed pending
  rows**, confirmed live 2026-08-24: a single-frame OCR garble ("to") of
  NickNackN's card got created as a normal `pending=1` row by
  `validate_names()` (expected, correct behavior for a genuinely unmatched
  read). A *later*, unrelated scan happened to garble NickNackN's card the
  *same* way again — `resolve_names()`'s `raw.lower() in id_by_name`
  fallback (originally written for a legitimate case: a real member missed
  by the latest guild scan but still visible on a mode screen, so not in
  `_get_active_roster()`) didn't distinguish that bogus pending row from a
  real one, matched the second garbled read straight to the first bogus
  row, and the new ID-fallback hook then wrote NickNackN's real, freshly-
  captured `ingame_id` onto the bogus row — silently creating a duplicate
  that now *looked* legitimate instead of the harmless, reviewable
  duplicate it should have stayed. `resolve_names()` now excludes
  `pending=1` from its fallback's candidate pool (`id_by_name`). The
  bogus row was merged into the real member by hand (mirroring
  `DiscordBotAfkJ/utils/db.js`'s `mergeMembers` steps for the tables that
  actually had data) since the bot's own `mergeMembers` was blocked by an
  unrelated `better-sqlite3` Node-ABI mismatch in that terminal session.

### Historical Data
10 snapshots imported covering 10/10/2025 through 5/3/2026.
`first_seen` for all members corrected to MIN(scraped_at) after import.
`scripts/sync-join-dates.js` (in bot repo) can update first_seen from Discord server join dates for linked members.
