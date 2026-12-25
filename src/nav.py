"""Navigation helpers for AFK Journey guild scraping.

Resilience model:
  - Every tap that should change screens goes through `_tap_to_reach`, which
    re-taps (up to N times) until the expected screen appears, detects taps that
    didn't register (screen unchanged), and dismisses blocking popups first.
  - `navigate_to_guild_members` retries the whole path, re-homing between tries,
    so a transient stall or a popup self-corrects instead of aborting the scan.
  - Template match scores are logged (DEBUG) so we can see how confident — or
    marginal — each identification is.
"""
import logging
import time
from difflib import SequenceMatcher
from pathlib import Path

import cv2
import numpy as np

from device import screenshot, tap, back, screen_changed, mark_progress

TEMPLATES_DIR = Path(__file__).parent / "templates"

# Hardcoded fallback coordinates (1080×1920), used when a template PNG is missing
# or below threshold.
_GUILD_BTN_XY = (780, 1830)
_GUILD_BANNER_XY = (120, 57)

# Templates that, if visible, mean a modal/popup is blocking a forward tap.
# `popup_cancel` (the "Exit game?" No/stay button) doubles as the root landmark
# in navigate_home. Add more here (captured via capture_template.py) as needed.
_POPUP_DISMISS = ("popup_cancel",)

_TEMPLATE_CACHE: dict[str, np.ndarray | None] = {}


def _t(name: str) -> Path:
    return TEMPLATES_DIR / f"{name}.png"


def _load_template(template_path: Path) -> np.ndarray | None:
    """Load (and cache) a template PNG. Warns once if it's missing."""
    key = str(template_path)
    if key not in _TEMPLATE_CACHE:
        if not template_path.exists():
            logging.warning("Template not found: %s", template_path.name)
            _TEMPLATE_CACHE[key] = None
        else:
            _TEMPLATE_CACHE[key] = cv2.imread(key)
    return _TEMPLATE_CACHE[key]


def find_template(
    screen: np.ndarray,
    template_path: Path,
    threshold: float = 0.80,
) -> tuple[int, int] | None:
    """Return (cx, cy) of best template match, or None if below threshold.
    Logs the match score (DEBUG) so confidence is visible in the run's log (logs/scan-*.log)."""
    tmpl = _load_template(template_path)
    if tmpl is None:
        return None
    result = cv2.matchTemplate(screen, tmpl, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, max_loc = cv2.minMaxLoc(result)
    if max_val >= threshold:
        h, w = tmpl.shape[:2]
        center = (max_loc[0] + w // 2, max_loc[1] + h // 2)
        logging.debug("match %-22s %.3f / %.2f HIT at (%d,%d)",
                      template_path.stem, max_val, threshold, *center)
        return center
    logging.debug("match %-22s %.3f / %.2f", template_path.stem, max_val, threshold)
    return None


def _dominant_hue(img: np.ndarray) -> float:
    """Median hue (OpenCV 0-179) of non-dark pixels. Returns -1 if no pixels qualify."""
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    mask = hsv[:, :, 2] > 40
    hues = hsv[:, :, 0][mask]
    return float(np.median(hues)) if len(hues) else -1.0


def _saturation(img: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(img, cv2.COLOR_BGR2HSV)[:, :, 1]


def find_template_all(
    screen: np.ndarray,
    template_path: Path,
    threshold: float = 0.85,
    max_matches: int = 50,
    hue_tol: int | None = None,
    saturation: bool = False,
) -> list[tuple[int, int]]:
    """All (cx, cy) matches above threshold, greedy peak-picking with the
    template's own footprint suppressed after each hit so one icon doesn't
    report a cloud of near-duplicate centers. Used for per-row tier icons.

    hue_tol: if set, rejects hits whose screen-region median hue differs from
    the template's median hue by more than this value. Prevents same-shape
    icons of different colors (e.g. tier_hard blue vs tier_epic purple) from
    cross-matching.

    saturation: match on the HSV saturation channel instead of raw color. A
    template is a rectangle that includes the row background it was captured
    on (white row, tan own-row highlight), so color matching scores the same
    icon ~0.70 on any other background. Saturation is high on the icon and low
    on every row background, so the match depends on the icon shape alone."""
    tmpl = _load_template(template_path)
    if tmpl is None:
        return []
    tpl_hue = _dominant_hue(tmpl) if hue_tol is not None else -1.0
    if saturation:
        result = cv2.matchTemplate(_saturation(screen), _saturation(tmpl), cv2.TM_CCOEFF_NORMED)
    else:
        result = cv2.matchTemplate(screen, tmpl, cv2.TM_CCOEFF_NORMED)
    h, w = tmpl.shape[:2]
    out: list[tuple[int, int]] = []
    while len(out) < max_matches:
        _, max_val, _, max_loc = cv2.minMaxLoc(result)
        if max_val < threshold:
            break
        if hue_tol is not None:
            region = screen[max_loc[1]:max_loc[1] + h, max_loc[0]:max_loc[0] + w]
            if abs(_dominant_hue(region) - tpl_hue) > hue_tol:
                result[max_loc[1]:max_loc[1] + h, max_loc[0]:max_loc[0] + w] = -1.0
                continue
        out.append((max_loc[0] + w // 2, max_loc[1] + h // 2))
        y0, y1 = max(0, max_loc[1] - h // 2), max_loc[1] + h // 2 + 1
        x0, x1 = max(0, max_loc[0] - w // 2), max_loc[0] + w // 2 + 1
        result[y0:y1, x0:x1] = -1.0
    return out


def press_back(sleep: float = 0.8) -> None:
    back()
    time.sleep(sleep)


def _wait_until_stable(timeout: float = 8.0, poll: float = 0.4, *,
                       screenshot_fn=None, sleep_fn=None, clock_fn=None) -> np.ndarray:
    """Poll screenshots until the screen stops changing (load animation settles),
    or `timeout` real seconds elapse. Returns the last screenshot. Replaces fixed
    sleeps so variable load times don't cause false 'not found' results. The
    timeout is wall-clock: it used to count only the poll sleeps, so the old 4s
    default ran about 10 polls of ~1.1s each (11 to 16s) on an animated screen.
    The default is 8s so callers that check once afterwards keep most of that
    margin; a still screen still returns after two screenshots."""
    shot = screenshot_fn or screenshot
    sleep = sleep_fn or time.sleep
    clock = clock_fn or time.monotonic
    start = clock()
    prev = shot()
    while clock() - start < timeout:
        sleep(poll)
        cur = shot()
        if not screen_changed(prev, cur):
            return cur
        prev = cur
    return prev


def _wait_until_arrived(is_there, timeout: float = 4.0, poll: float = 0.3, *,
                        screenshot_fn=None, sleep_fn=None, clock_fn=None) -> tuple[np.ndarray, bool]:
    """Poll screenshots until is_there(screen) is true, returning (screen, True) the
    moment it is, or (last screen, False) once `timeout` real seconds have passed.
    Always takes at least one screenshot. Unlike _wait_until_stable it does not
    need the screen to stop moving, so an animated screen cannot burn the cap."""
    shot = screenshot_fn or screenshot
    sleep = sleep_fn or time.sleep
    clock = clock_fn or time.monotonic
    start = clock()
    screen = shot()
    while True:
        if is_there(screen):
            return screen, True
        if clock() - start >= timeout:
            return screen, False
        sleep(poll)
        screen = shot()


def _find_exit_popup(screen: np.ndarray) -> tuple[int, int] | None:
    """Locate the 'Exit game?' dialog's dismiss (No/stay) button.

    This dialog is our reliable 'at the root / main screen' landmark: it only
    appears when Back is pressed at a top-level screen, and it matches ~0.99 —
    far more reliable than the overview joystick (marginal, and also shown on
    other screens like guild home, so it can't identify the overview anyway)."""
    return find_template(screen, _t("popup_cancel"), threshold=0.80)


def _is_at_guild_home(screen: np.ndarray) -> bool:
    """Guild home screen: look for the Admin button (top-right)."""
    return find_template(screen, _t("guild_home_indicator"), threshold=0.80) is not None


def _is_at_guild_members(screen: np.ndarray) -> bool:
    """Guild members list: look for an element unique to that screen."""
    return find_template(screen, _t("guild_members_indicator"), threshold=0.80) is not None


def _is_at_overview(screen: np.ndarray) -> bool:
    """Overview map: look for the bottom-nav Battle Modes icon. Confirmed live
    (2026-08-17) to stay matchable through event re-skins and camera panning.
    A direct check, unlike the Exit dialog round-trip which depends on Back
    actually producing that dialog — observed to silently stop working during
    a transient game-client hang, with no fallback until this was added."""
    return find_template(screen, _t("battle_modes_btn"), threshold=0.75) is not None


def _tap_ui_back(screen: np.ndarray) -> bool:
    """Tap an on-screen back button if one is visible. Returns True if tapped."""
    for name in ("back_dark", "back_light"):
        pos = find_template(screen, _t(name), threshold=0.75)
        if pos:
            tap(*pos)
            logging.debug("Tapped UI back button '%s' at %s.", name, pos)
            return True
    return False


def _dismiss_popup(screen: np.ndarray) -> bool:
    """If a known blocking popup is visible (e.g. 'Exit game?'), dismiss it with
    Back — this game's exit dialog closes on Back, not on a tap on the button.
    Returns True if one was dismissed."""
    for name in _POPUP_DISMISS:
        if find_template(screen, _t(name), threshold=0.80):
            logging.info("Popup '%s' visible — dismissing via Back.", name)
            press_back()
            _wait_until_stable(timeout=2.0)
            return True
    return False


def _tap_to_reach(locate, is_there, label: str, fallback_xy, attempts: int = 5,
                  arrive_timeout: float = 10.0) -> bool:
    """Tap toward a target screen, re-tapping until we get there.

    locate(screen)   -> (x, y) of the button to tap, or None
    is_there(screen) -> True once we've arrived
    Handles: popups (dismiss first), taps that don't register (screen unchanged),
    and slow page loads (polls for the target for up to `arrive_timeout` seconds
    after each tap, stopping the moment it shows).
    """
    for attempt in range(1, attempts + 1):
        screen = screenshot()
        if is_there(screen):
            return True
        if _dismiss_popup(screen):
            continue  # re-evaluate from a clean screen before tapping
        pos = locate(screen) or fallback_xy
        if pos is None and attempt > 1:
            screen, _ = _wait_until_arrived(lambda s: is_there(s) or locate(s) is not None,
                                            timeout=arrive_timeout)
            if is_there(screen):
                logging.info("%s: reached while loading (attempt %d/%d).", label, attempt, attempts)
                mark_progress()
                return True
            pos = locate(screen)
        if pos is None:
            logging.error("%s: no template match and no fallback XY — capture the template first.", label)
            return False
        before = screen
        tap(*pos)
        after, arrived = _wait_until_arrived(is_there, timeout=arrive_timeout)
        if arrived:
            logging.info("%s: tapped %s, reached (attempt %d/%d).", label, pos, attempt, attempts)
            mark_progress()
            return True
        if not screen_changed(before, after):
            logging.warning("%s: tapped %s, screen didn't change — tap may not have registered "
                             "(attempt %d/%d), retrying.", label, pos, attempt, attempts)
        else:
            logging.warning("%s: tapped %s, screen changed but target not reached "
                             "(attempt %d/%d), retrying.", label, pos, attempt, attempts)
    logging.error("%s: not reached after %d attempts.", label, attempts)
    return False


def wait_for_boot(max_attempts: int = 8) -> bool:
    """Tap through the game's cold-boot sequence (splash -> 'Tap to begin your
    journey' title screen, and any popup/announcement that may follow) until
    the overview map is reached. Needed after device.restart_game(): a fresh
    launch does not land on a scannable screen, it lands one tap earlier, and
    nothing else in this module knows how to get past that.

    A blind center-screen tap (safely clear of the title screen's right-edge
    Support/Repair/Account/Network/Notice column) advances the title screen;
    _dismiss_popup handles a known blocking popup first, same as elsewhere.
    Looped rather than a single tap since a login-reward or announcement
    popup chain after boot isn't guaranteed absent on every day/session."""
    for attempt in range(1, max_attempts + 1):
        screen = _wait_until_stable(timeout=6.0)
        if _is_at_overview(screen):
            logging.info("wait_for_boot: reached overview after %d tap(s).", attempt - 1)
            mark_progress()
            return True
        if _dismiss_popup(screen):
            continue
        tap(540, 960)
        logging.debug("wait_for_boot: tapped center (attempt %d/%d).", attempt, max_attempts)
    final = _wait_until_stable(timeout=6.0)
    if _is_at_overview(final):
        mark_progress()
        return True
    logging.error("wait_for_boot: overview not reached after %d attempts.", max_attempts)
    return False


def navigate_home(max_attempts: int = 25) -> str | None:
    """Back up to a main screen, using the 'Exit game?' dialog as the root
    landmark instead of the (marginal, ambiguous) overview joystick.

    Each step: if we're already at a guild screen, return it (don't back out).
    Otherwise press Back — and when the Exit dialog appears (we've reached the
    overview), dismiss it (No) and report 'overview'. Returns
    'guild_members' | 'guild_home' | 'overview', or None if exhausted."""
    for attempt in range(max_attempts):
        screen = screenshot()
        if _is_at_guild_members(screen):
            logging.debug("Found guild_members after %d back-press(es).", attempt)
            mark_progress()
            return "guild_members"
        if _is_at_guild_home(screen):
            logging.debug("Found guild_home after %d back-press(es).", attempt)
            mark_progress()
            return "guild_home"
        if _is_at_overview(screen):
            logging.debug("Found overview (battle_modes_btn) after %d back-press(es).", attempt)
            mark_progress()
            return "overview"
        if _find_exit_popup(screen):
            press_back()  # one more Back clears the "Exit game?" dialog → overview
            logging.info("Reached root via Exit dialog after %d back-press(es); cleared with Back → overview.", attempt)
            _wait_until_stable(timeout=2.0)
            mark_progress()
            return "overview"
        if not _tap_ui_back(screen):
            press_back()

    logging.error("Could not reach a main screen (no Exit dialog seen) after %d attempts.", max_attempts)
    cv2.imwrite(str(TEMPLATES_DIR.parent / "debug_nav_fail.png"), screenshot())
    return None


def navigate_to_guild_members(flow_attempts: int = 3) -> None:
    """Navigate from any screen to the guild member list, retrying the whole
    path (re-homing each time) so a stalled tap or popup self-corrects."""
    logging.info("Navigating to guild members list.")

    for attempt in range(1, flow_attempts + 1):
        where = navigate_home()
        if where is None:
            logging.warning("Home not reached (flow attempt %d/%d).", attempt, flow_attempts)
            continue
        if where == "guild_members":
            logging.info("Already at guild members list.")
            return

        if where == "overview":
            reached_home = _tap_to_reach(
                lambda s: find_template(s, _t("guild_button"), threshold=0.75),
                _is_at_guild_home, "guild_home", _GUILD_BTN_XY,
            )
            if not reached_home:
                logging.warning("Couldn't reach guild home (flow attempt %d), re-homing.", attempt)
                continue

        # At guild home — open the members list via the guild banner.
        if _tap_to_reach(
            lambda s: find_template(s, _t("guild_banner"), threshold=0.75),
            _is_at_guild_members, "guild_members", _GUILD_BANNER_XY,
        ):
            return
        logging.warning("Couldn't reach members list (flow attempt %d), re-homing.", attempt)

    cv2.imwrite(str(TEMPLATES_DIR.parent / "debug_nav_fail.png"), screenshot())
    raise RuntimeError(f"Could not reach guild members list after {flow_attempts} attempts.")


# --- Game-mode navigation (ranking scans) ---
#
# Route for every mode:
#   overview → tap battle_modes_btn (template) → OCR-find mode card label →
#   tap card → tap rankings_btn (template) or afk_stages_trophy (AFK Stage) →
#   arrived at ranking list
#
# Only 5 small icon templates needed (vs. one template per step):
#   battle_modes_btn.png  · bottom-nav diamond icon
#   rankings_btn.png      · Rankings icon (5 modes)
#   afk_stages_trophy.png · trophy icon (AFK Stage only)
#   filter_icon.png       · filter funnel (all modes, no text)
#   dream_realm_arrow_left.png · date-bar left-page arrow (Dream Realm only)

# Human-readable OCR label on the Battle Modes card for each mode.
MODE_CARD_LABEL: dict[str, str] = {
    "dream_realm":   "Dream Realm",
    "afk_stages":    "AFK Stage",
    "arena":         "Arena",
    "supreme_arena": "Supreme Arena",
    "honor_duel":    "Honor Duel",
    "arcane_lab":    "Labyrinth",
    "clashfronts":   "Clashfronts",
    "guild_duel":    "Guild Duel",
}

# All modes use the same rankings circle icon (rankings_btn.png).
_TROPHY_MODES: set[str] = set()


def _ocr_tap_text(
    ocr_fn,
    target: str,
    label: str,
    threshold: float = 0.75,
    attempts: int = 5,
    scroll_between: bool = False,
    timeout: float | None = None,
) -> bool:
    """OCR the screen, find a text block matching target (case-insensitive,
    fuzzy-tolerant), and tap it. Retries up to `attempts` times; optionally
    scrolls down between tries to reveal off-screen labels. With `timeout` set it
    instead keeps retrying (0.3s apart) until the target shows or `timeout` real
    seconds pass, which lets it double as the wait for a screen to arrive."""
    from device import scroll_down
    deadline = None if timeout is None else time.monotonic() + timeout
    attempt = 0
    while True:
        attempt += 1
        for box, text, _conf in ocr_fn(screenshot()):
            from ocr import block_center
            cx, cy = block_center(box)
            ratio = SequenceMatcher(None, text.strip().lower(), target.lower()).ratio()
            if ratio >= 0.82:
                tap(cx, cy)
                logging.info("%s: tapped '%s' (matched '%s', ratio=%.2f, attempt %d).",
                             label, text.strip(), target, ratio, attempt)
                return True
        if deadline is None:
            if attempt >= attempts:
                break
        elif time.monotonic() >= deadline:
            break
        if scroll_between:
            scroll_down()
            time.sleep(1.0)
        else:
            time.sleep(0.5 if deadline is None else 0.3)
    if deadline is None:
        logging.warning("%s: text '%s' not found after %d attempts.", label, target, attempts)
    else:
        logging.warning("%s: text '%s' not found after %.0fs.", label, target, timeout)
    return False


def navigate_to_overview(max_attempts: int = 25) -> bool:
    """Back all the way up to the overview, confirmed via the 'Exit game?'
    dialog landmark · mode routes always start from a clean overview."""
    for attempt in range(max_attempts):
        screen = screenshot()
        if _find_exit_popup(screen):
            press_back()
            logging.info("Reached overview after %d back-press(es).", attempt)
            _wait_until_stable(timeout=2.0)
            return True
        if not _tap_ui_back(screen):
            press_back()
    logging.error("Could not reach overview after %d attempts.", max_attempts)
    return False


def _is_at_battle_modes(screen: np.ndarray) -> bool:
    """Battle Modes card grid: look for any known mode card label via OCR
    rather than a template, since the card art changes with seasons."""
    from ocr import ocr_image
    for _, text, _ in ocr_image(screen):
        for label in MODE_CARD_LABEL.values():
            if SequenceMatcher(None, text.strip().lower(), label.lower()).ratio() >= 0.85:
                return True
    return False


def navigate_to_mode(mode: str, flow_attempts: int = 3) -> None:
    """Navigate from any screen to a game mode's ranking list.

    Route:
      overview → battle_modes_btn → OCR card label (scroll if needed) →
      rankings_btn / afk_stages_trophy
    Re-homes and retries the whole path on failure, same as navigate_to_guild_members."""
    from ocr import ocr_image
    card_label = MODE_CARD_LABEL[mode]
    ranking_tmpl = "afk_stages_trophy" if mode in _TROPHY_MODES else "rankings_btn"
    logging.info("Navigating to %s ranking.", mode)

    for attempt in range(1, flow_attempts + 1):
        if not navigate_to_overview():
            logging.warning("Overview not reached (flow attempt %d/%d).", attempt, flow_attempts)
            continue

        # overview → Battle Modes
        if not _tap_to_reach(
            lambda s: find_template(s, _t("battle_modes_btn"), threshold=0.75),
            _is_at_battle_modes, "battle_modes", fallback_xy=None,
        ):
            logging.warning("Battle Modes not reached (flow attempt %d), re-homing.", attempt)
            continue

        # Battle Modes → mode card (scroll down to find it if off-screen)
        if not _ocr_tap_text(
            ocr_image, card_label, f"card:{card_label}",
            scroll_between=True, attempts=5,
        ):
            logging.warning("Card '%s' not found (flow attempt %d), re-homing.", card_label, attempt)
            continue
        _wait_until_stable()

        # mode main screen → ranking list.
        # Try template first, then OCR "Rankings" text as fallback (handles
        # modes where the button style differs from the captured template).
        ranking_visible = find_template(screenshot(), _t(ranking_tmpl), threshold=0.75) is not None
        if ranking_visible:
            if not _tap_to_reach(
                lambda s, t=ranking_tmpl: find_template(s, _t(t), threshold=0.75),
                lambda s, t=ranking_tmpl: find_template(s, _t(t), threshold=0.75) is None,
                f"{mode}:{ranking_tmpl}", fallback_xy=None,
            ):
                logging.warning("Ranking button tap failed for %s (flow attempt %d).", mode, attempt)
                continue
        else:
            # Template didn't match — try OCR text tap for "Rankings"
            from ocr import ocr_image
            if not _ocr_tap_text(ocr_image, "Rankings", f"{mode}:rankings_text", attempts=3):
                logging.warning("Rankings button not found by template or OCR for %s (flow attempt %d).", mode, attempt)
                continue
            _wait_until_stable()

        _wait_until_stable()
        logging.info("Arrived at %s ranking list.", mode)
        return

    cv2.imwrite(str(TEMPLATES_DIR.parent / f"debug_nav_fail_{mode}.png"), screenshot())
    raise RuntimeError(f"Could not reach {mode} ranking after {flow_attempts} attempts.")


class ClashfrontsDeployScreen(RuntimeError):
    """Raised when nav lands on the post-signup deployment map instead of the
    Manage Sign-Ups roster -- distinct from a plain nav-failure RuntimeError
    so callers can skip cleanly instead of retrying or surfacing an error."""


class ClashfrontsNotActive(RuntimeError):
    """Raised when the Clashfronts card never appeared on Battle Modes for
    any flow attempt -- the event isn't currently running this cycle, not a
    nav bug. Distinct from a plain nav-failure RuntimeError (e.g. dying at
    the Manage button after finding the card) so callers can skip cleanly
    instead of surfacing a MODE_FAILED."""


def _on_clashfronts_deploy_screen() -> bool:
    """Once sign-ups close, the Clashfronts card leads straight to the battle
    deployment map ('Round 1', a 'Deploy' button) instead of the Manage
    Sign-Ups roster -- detect it via its 'Deploy' button text so callers can
    stop retrying immediately instead of treating it as a nav failure."""
    from ocr import ocr_image
    return any(text.strip().lower() == "deploy" for _, text, _ in ocr_image(screenshot()))


def navigate_to_clashfronts_signups(flow_attempts: int = 3) -> None:
    """Navigate from any screen to the Clashfronts 'Manage Sign-Ups' list.

    Route: overview → battle_modes_btn → OCR 'Guild Mode' tab → OCR 'Clashfronts' card → OCR 'Manage'
    (button reads 'Manage Sign-Ups' across two lines; 'Manage' alone is a
    stable, distinctive OCR target). Unlike navigate_to_mode, this never taps
    a Rankings-style control -- Clashfronts' target screen is a signup roster,
    not a ranking list, and needs no apply_guild_filter() call afterward since
    that screen only ever shows guild members."""
    from ocr import ocr_image
    card_label = MODE_CARD_LABEL["clashfronts"]
    logging.info("Navigating to Clashfronts sign-ups.")

    for attempt in range(1, flow_attempts + 1):
        if not navigate_to_overview():
            logging.warning("Overview not reached (flow attempt %d/%d).", attempt, flow_attempts)
            continue

        if not _tap_to_reach(
            lambda s: find_template(s, _t("battle_modes_btn"), threshold=0.75),
            _is_at_battle_modes, "battle_modes", fallback_xy=None,
        ):
            logging.warning("Battle Modes not reached (flow attempt %d), re-homing.", attempt)
            continue

        if not _tap_guild_mode_tab(ocr_image):
            logging.warning("Guild Mode tab not reached (flow attempt %d), re-homing.", attempt)
            continue

        if not _ocr_tap_text(
            ocr_image, card_label, f"card:{card_label}",
            scroll_between=True, attempts=5,
        ):
            # A full scroll-search coming up completely empty is decisive
            # enough on its own -- the card isn't on Battle Modes right now.
            # Re-homing and repeating the same 5-attempt search 2 more times
            # (the old behavior) only re-confirms the same result at ~3x the
            # cost, so stop here instead of falling through to the outer
            # flow_attempts retry. Overview/Battle-Modes nav failures above
            # still retry -- those are path hiccups, not a "card absent"
            # signal, and deserve another attempt.
            raise ClashfrontsNotActive(
                f"Clashfronts card not found on Battle Modes after a full scroll search "
                f"(flow attempt {attempt}/{flow_attempts}) -- event likely not active this cycle.")
        # OCR reads the wrapped two-line button ('Manage Sign-' / 'Ups') as
        # 'ManageSign' + 'Ups' in separate blocks -- 'Manage' alone only
        # scores 0.75 against 'managesign' (below the 0.82 match threshold),
        # so target the actual glued fragment that appears on screen.
        if not _ocr_tap_text(ocr_image, "ManageSign", "clashfronts:manage_btn", attempts=3, timeout=8.0):
            if _on_clashfronts_deploy_screen():
                raise ClashfrontsDeployScreen("Clashfronts sign-ups closed (deployment screen).")
            logging.warning("'Manage' button not found (flow attempt %d), re-homing.", attempt)
            continue
        _wait_until_stable()

        logging.info("Arrived at Clashfronts sign-ups list.")
        return

    cv2.imwrite(str(TEMPLATES_DIR.parent / "debug_nav_fail_clashfronts.png"), screenshot())
    raise RuntimeError(f"Could not reach Clashfronts sign-ups after {flow_attempts} attempts.")


class HornRallyNotActive(RuntimeError):
    """Raised when the Events tab has no Horn Rally banner (no horn is open),
    distinct from a nav failure so the mode can skip cleanly."""


def _at_horn_rally_rankings(ocr_blocks) -> bool:
    """Member Damage Rankings title sits at the very top of the list screen."""
    from ocr import block_center
    return any(block_center(box)[1] < 300 and "damage" in text.lower()
               for box, text, _conf in ocr_blocks)


def navigate_to_horn_rally_rankings(flow_attempts: int = 3) -> None:
    """Navigate from any screen to the Horn Rally 'Member Damage Rankings' list.

    Route: overview -> battle_modes_btn -> OCR-tap the 'Events' tab -> OCR-tap
    the 'Horn Rally' featured banner -> OCR-tap 'Rankings' (top right). The
    list is already guild-only, so there is no filter to apply. Raises
    HornRallyNotActive when the banner is missing (no horn open)."""
    from ocr import ocr_image
    logging.info("Navigating to Horn Rally rankings.")

    for attempt in range(1, flow_attempts + 1):
        if not navigate_to_overview():
            logging.warning("Overview not reached (flow attempt %d/%d).", attempt, flow_attempts)
            continue

        if not _tap_to_reach(
            lambda s: find_template(s, _t("battle_modes_btn"), threshold=0.75),
            _is_at_battle_modes, "battle_modes", fallback_xy=None,
        ):
            logging.warning("Battle Modes not reached, re-homing.")
            continue

        if not _ocr_tap_text(ocr_image, "Events", "battle_modes:events_tab", attempts=3):
            logging.warning("'Events' tab not found (flow attempt %d), re-homing.", attempt)
            continue

        if not _ocr_tap_text(ocr_image, "Horn Rally", "events:horn_rally", attempts=3, timeout=12.0):
            logging.info("Horn Rally banner not found on the Events tab.")
            raise HornRallyNotActive()

        if not _ocr_tap_text(ocr_image, "Rankings", "horn_rally:rankings", attempts=3, timeout=8.0):
            logging.warning("'Rankings' button not found (flow attempt %d), re-homing.", attempt)
            continue
        _wait_until_stable()

        if not _at_horn_rally_rankings(ocr_image(screenshot())):
            logging.warning("Member Damage Rankings title not seen (flow attempt %d), re-homing.", attempt)
            continue

        logging.info("Arrived at Horn Rally rankings.")
        return

    cv2.imwrite(str(TEMPLATES_DIR.parent / "debug_nav_fail_horn_rally.png"), screenshot())
    raise RuntimeError(f"Could not reach Horn Rally rankings after {flow_attempts} attempts.")


def _tap_guild_mode_tab(ocr_image) -> bool:
    """Battle Modes opens on a 'Routines' tab; Guild Duel and Clashfronts live
    under the 'Guild Mode' tab (label wraps to two lines; confirmed live that
    OCR returns just the 'Guild' fragment, so try it first). Waits for the
    screen to settle; returns False if the tab was not found."""
    if not (_ocr_tap_text(ocr_image, "Guild", "battle_modes:guild_mode_tab", attempts=3)
            or _ocr_tap_text(ocr_image, "Guild Mode", "battle_modes:guild_mode_tab_whole", attempts=2)):
        logging.warning("'Guild Mode' tab not found, re-homing.")
        return False
    _wait_until_stable()
    return True


def _enter_guild_duel_card(ocr_image) -> bool:
    """Overview -> Battle Modes -> 'Guild Mode' tab -> Guild Duel card, each
    followed by a stable-wait. Shared by the Battle Report and Merit Rankings
    routes; returns False on any miss so the caller re-homes and retries."""
    card_label = MODE_CARD_LABEL["guild_duel"]

    if not navigate_to_overview():
        logging.warning("Overview not reached.")
        return False

    if not _tap_to_reach(
        lambda s: find_template(s, _t("battle_modes_btn"), threshold=0.75),
        _is_at_battle_modes, "battle_modes", fallback_xy=None,
    ):
        logging.warning("Battle Modes not reached, re-homing.")
        return False

    if not _tap_guild_mode_tab(ocr_image):
        return False

    if not _ocr_tap_text(
        ocr_image, card_label, f"card:{card_label}",
        scroll_between=True, attempts=5,
    ):
        logging.warning("Card '%s' not found, re-homing.", card_label)
        return False
    _wait_until_stable()
    return True


def navigate_to_guild_duel_battle_report(flow_attempts: int = 3) -> None:
    """Navigate from any screen to the Guild Duel 'Battle Report' popup.

    Route: overview -> battle_modes_btn -> OCR-tap 'Guild Mode' tab (Battle
    Modes defaults to 'Routines') -> OCR 'Guild Duel' card -> lands on
    the 'Preparation Phase' tab (the default landing tab, a team-matchup
    screen with no Battle Report button) -> OCR-tap the 'Elite Duelers'
    bottom-nav tab -> OCR-tap 'Battle Report' (top-right button, found by
    text since button art may vary by season like the mode cards do).
    Unlike navigate_to_mode, this never taps 'Rankings' -- that tap belongs
    to a different bottom-nav path (confirmed live: navigate_to_mode's
    generic ranking_tmpl/'Rankings' OCR step lands on the OLD daily 'Guild
    Duel Total Crest Rankings' screen, not Elite Duelers). This function
    stops at the card tap and drives its own two extra taps, same overall
    shape as navigate_to_clashfronts_signups."""
    from ocr import ocr_image
    logging.info("Navigating to Guild Duel Battle Report.")

    for attempt in range(1, flow_attempts + 1):
        if not _enter_guild_duel_card(ocr_image):
            logging.warning("Guild Duel card not reached (flow attempt %d/%d).", attempt, flow_attempts)
            continue

        if not _ocr_tap_text(ocr_image, "Elite Duelers", "guild_duel:elite_duelers_tab", attempts=4):
            logging.warning("'Elite Duelers' tab not found (flow attempt %d), re-homing.", attempt)
            continue

        # OCR reads the wrapped two-line button ('Battle' / 'Report') as two
        # separate blocks (confirmed live) -- 'Battle Report' as one string
        # only scores 0.63 against either fragment alone, well below the 0.82
        # match threshold, same class of issue as Clashfronts' 'ManageSign'
        # split. Target the single-word fragment that's actually on screen.
        if not _ocr_tap_text(ocr_image, "Battle", "guild_duel:battle_report", attempts=4, timeout=8.0):
            logging.warning("'Battle Report' button not found (flow attempt %d), re-homing.", attempt)
            continue
        _wait_until_stable()

        logging.info("Arrived at Guild Duel Battle Report.")
        return

    cv2.imwrite(str(TEMPLATES_DIR.parent / "debug_nav_fail_guild_duel_battle_report.png"), screenshot())
    raise RuntimeError(f"Could not reach Guild Duel Battle Report after {flow_attempts} attempts.")


def _at_merit_rankings(ocr_blocks) -> bool:
    """The list screen's stylized title ('Total Duel Merit Rankings') sits at the
    very top; the boss screen has the same words in its bottom-left panel, so
    only a block near the top of the screen counts."""
    from ocr import block_center
    return any(block_center(box)[1] < 300 and "merit" in text.lower()
               for box, text, _conf in ocr_blocks)


def navigate_to_guild_duel_merit_rankings(flow_attempts: int = 3) -> None:
    """Navigate from any screen to the 'Total Duel Merit Rankings' list.

    During the weekend battle phase the Guild Duel card lands on the guild hall
    (not the weekday 'Preparation Phase' tab), where the in-world 'Guild Duel'
    sign above the boss opens the boss screen; its 'Details' button opens the
    list. Same card route as the Battle Report, but never taps Elite Duelers."""
    from ocr import ocr_image
    logging.info("Navigating to Guild Duel Merit Rankings.")

    for attempt in range(1, flow_attempts + 1):
        if not _enter_guild_duel_card(ocr_image):
            logging.warning("Guild Duel card not reached (flow attempt %d/%d).", attempt, flow_attempts)
            continue

        if not _ocr_tap_text(ocr_image, "Guild Duel", "guild_duel:hall_sign", attempts=3):
            logging.warning("Guild Duel sign not found (flow attempt %d), re-homing.", attempt)
            continue

        if not _ocr_tap_text(ocr_image, "Details", "guild_duel:merit_details", attempts=4, timeout=8.0):
            logging.warning("'Details' button not found (flow attempt %d), re-homing.", attempt)
            continue
        _wait_until_stable()

        if not _at_merit_rankings(ocr_image(screenshot())):
            logging.warning("Merit Rankings title not seen (flow attempt %d), re-homing.", attempt)
            continue

        logging.info("Arrived at Guild Duel Merit Rankings.")
        return

    cv2.imwrite(str(TEMPLATES_DIR.parent / "debug_nav_fail_guild_duel_merit_rankings.png"), screenshot())
    raise RuntimeError(f"Could not reach Guild Duel Merit Rankings after {flow_attempts} attempts.")


def apply_guild_filter() -> bool:
    """Tap the filter icon → wait for popup → OCR-tap 'Guild Members' → wait
    for popup to close. Shared by all modes. Returns False if either step
    fails (saves a debug screenshot) · callers decide whether to abort."""
    from ocr import ocr_image
    screen = screenshot()
    pos = find_template(screen, _t("filter_icon"), threshold=0.75)
    if pos is None:
        logging.error("filter_icon not found.")
        cv2.imwrite(str(TEMPLATES_DIR.parent / "debug_filter_fail.png"), screen)
        return False
    logging.info("Setting filter to Guild Members: filter icon at %s, tapping.", pos)
    tap(*pos)

    if not _ocr_tap_text(ocr_image, "Guild Members", "guild_filter_option", attempts=4, timeout=8.0):
        logging.error("'Guild Members' option not found in filter popup.")
        cv2.imwrite(str(TEMPLATES_DIR.parent / "debug_filter_fail.png"), screenshot())
        return False

    _wait_until_stable()
    logging.info("Guild filter applied.")
    return True
