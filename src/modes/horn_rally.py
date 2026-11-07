"""Horn Rally attendance scan · who appears on the Member Damage Rankings list.

Only presence matters (a member on the list took part), so rank and damage are
never read. The list is guild-only already, so no filter is applied. Rows are
anchored on their 'Total Damage' label instead of the rank number: the
stylised rank-1 glyph is unreadable by OCR and would drop the top member.
Attendance is keyed by the date of the horn, which always runs on a Friday and
ends at 00:00 UTC Saturday: a scan on any later day (the list stays viewable)
still counts for that Friday. Same-date re-scans add, later Fridays are new
history."""
from datetime import datetime, timedelta
from difflib import SequenceMatcher

from db import init_db, _utcnow, save_horn_rally_attendance
from device import guild_duel_damage_scroll_down
from nav import navigate_to_horn_rally_rankings, HornRallyNotActive
from ocr import block_center
from modes.common import NUM_RE, SKIP_LABELS, scroll_scan, resolve_entries, _warband_skip_set

# Same card geometry as the Guild Duel merit list: row pitch ~186px, list
# window y~710-1735 under the podium and above the back button.
LIST_WINDOW = (710, 1735)
SETTLE_REGION = (slice(*LIST_WINDOW), slice(0, 1080))

# A row is only read when its label sits well inside the window, so a card
# sliding under the podium or off the bottom (name half cut, OCRs as junk) is
# left for the next scroll stop to read whole.
LABEL_Y_RANGE = (750, 1660)
LABEL_X_MIN = 800
NAME_X_RANGE = (250, 800)
NAME_LABEL_TOL = 45


FRIDAY = 4


def event_date_for(scan_time: datetime) -> str:
    day = scan_time.date()
    return (day - timedelta(days=(day.weekday() - FRIDAY) % 7)).isoformat()


def _is_label(text: str) -> bool:
    return SequenceMatcher(None, text.strip().lower(), "total damage").ratio() >= 0.8


def _parse(img, ocr_results) -> list[dict]:
    skip = SKIP_LABELS | _warband_skip_set()
    blocks = [(*block_center(box), text.strip()) for box, text, _ in ocr_results if text.strip()]
    labels = [cy for cx, cy, t in blocks
              if cx > LABEL_X_MIN and LABEL_Y_RANGE[0] <= cy <= LABEL_Y_RANGE[1] and _is_label(t)]

    rows = []
    for label_y in labels:
        candidates = [(abs(cy - label_y), t) for cx, cy, t in blocks
                      if NAME_X_RANGE[0] < cx < NAME_X_RANGE[1]
                      and abs(cy - label_y) <= NAME_LABEL_TOL
                      and not NUM_RE.match(t.replace(",", ""))
                      and t.lower() not in skip]
        if candidates:
            rows.append({"name": min(candidates)[1]})
    return rows


def scan() -> None:
    init_db()
    try:
        navigate_to_horn_rally_rankings()
    except HornRallyNotActive:
        print("HORN_RALLY: no Horn Rally banner on the Events tab, no horn open. Skipping.")
        return "skipped"
    entries = scroll_scan(_parse, "Horn Rally", scroll_fn=guild_duel_damage_scroll_down,
                          require_new=False, no_change_limit=3, max_scrolls=40,
                          frames_per_stop=1, settle_region=SETTLE_REGION)
    rows = resolve_entries(entries, "Horn Rally")
    if not rows:
        print("HORN_RALLY: no members matched, nothing saved.")
        return "failed"
    event_date = event_date_for(_utcnow())
    saved = save_horn_rally_attendance(rows, event_date)
    print(f"HORN_RALLY: saved {saved} attendees for {event_date} ({len(entries)} names read).")
    return "success"
