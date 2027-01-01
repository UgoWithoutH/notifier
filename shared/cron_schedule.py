"""Shared cron-job.org schedule coordinator.

Swaper and Lendermarket each run in their own GitHub Actions workflow,
triggered by their own separate cron-job.org job (see
.github/workflows/swaper.yml and .github/workflows/lendermarket.yml), and
both want the same behavior: poll faster while there's a positive balance to
invest (to catch fleeting loan availability), and slower otherwise. This
module owns the mechanics of talking to cron-job.org's API and remembering
which schedule is currently applied - the job ID and the state file are
passed in by each caller since they're per-monitor, only the API key and the
patching mechanics are shared here.

Re-added 2026-09-09 (was previously disabled/commented out for Swaper),
then REWORKED 2026-09-10 (cron-job.org's account is capped at 100 API
requests/day, and the earlier design burned through that budget fast):
`ensure_schedule_interval()` only PATCHes cron-job.org when the interval
actually differs from the last one in `state_file` - an unchanged interval
across runs costs zero API calls. The cron-job.org schedule itself is now a
plain, FIXED interval per mode (every 2min / every 30min, no jitter) - the
anti-robotic-cadence randomness moved to `apply_startup_jitter()` instead,
a short random sleep each monitor calls once at the very start of its own
`run()`, sized from the SAME JITTER_RANGE_MINUTES_2M/30M ranges (now in
minutes of SLEEP, not minutes added to the cron timer).

Required env var (missing -> calls are logged and skipped, never raise):
    CRON_JOB_API_KEY
Optional:
    CRON_JOB_TIMEZONE (default Europe/Paris)

Intervals (2026-11): the interval of a schedule is no longer limited to the
legacy "2m"/"30m"/"24h" modes - `ensure_schedule_interval()` takes any number
of minutes (typically read from the "config robots" sheet through
robot_config.schedule_minutes(), written as "5min", "1h 5min", "2j"... see
parse_duration_minutes()). The last applied interval lives in the state file
("cron_schedule_interval_minutes"; older files only have the mode label).
cron-job.org only takes minutes/hours/days LISTS, so only some intervals are
exact (divisors of 60 min, whole hours dividing 24, whole days); any other
Daily run window (2026-12): the "Plage horaire début / fin" columns of the
"config robots" sheet restrict a bot to a time of day (Europe/Paris). The
schedule's hours are limited to the window by ensure_schedule_interval(window=)
and robot_config.begin_run() also skips a run outside it.
"""

import json
import logging
import os
import random
import re
import time
from datetime import datetime
from pathlib import Path
from urllib import request, error
from zoneinfo import ZoneInfo

from shared.state import load_state, save_state

log = logging.getLogger("cron_schedule")

CRON_JOB_API_KEY = os.environ.get("CRON_JOB_API_KEY")
CRON_JOB_TIMEZONE = os.environ.get("CRON_JOB_TIMEZONE", "Europe/Paris")

DEFAULT_STATE = {
    "cron_schedule_mode": None,
    "cron_schedule_minutes": None,
    "cron_schedule_interval_minutes": None,
    # True/False = the balance state ("solde suffisant" / "insuffisant") the
    # recorded interval was chosen for; None = unknown (older state files).
    "cron_schedule_sufficient": None,
    # [start, end] of the daily run window (minutes since midnight) the cron
    # hours were restricted to; None = no restriction.
    "cron_schedule_window": None,
}

# Legacy fixed modes (still found in old state files): name -> interval in minutes.
BASE_INTERVAL_MINUTES = {"2m": 2, "30m": 30}

# Daily (and multi-day) schedules fire at DAILY_HOUR:00 (cron-job.org timezone).
DAILY_MODE = "24h"
DAILY_HOUR = 8
DAY_MINUTES = 1440
MAX_INTERVAL_DAYS = 31

# Startup jitter (see apply_startup_jitter()): a random sleep of 0..N whole
# minutes, N = interval // 2 capped at MAX_JITTER_MINUTES (so a 2 min cadence
# gets 0-1 min, a 30 min or slower cadence 0-15 min).
MAX_JITTER_MINUTES = 15

# Duration format accepted in the "config robots" sheet: one or more
# "<number><unit>" parts, e.g. "5min", "1h 5min", "2j", "1j 2h 30min", "1h30".
# A number without unit counts as minutes ("90" = 90 min, "1h30" = 1h 30min).
_UNIT_MINUTES = {
    "m": 1, "mn": 1, "min": 1, "mins": 1, "minute": 1, "minutes": 1,
    "h": 60, "hr": 60, "heure": 60, "heures": 60, "hour": 60, "hours": 60,
    "j": DAY_MINUTES, "d": DAY_MINUTES, "jour": DAY_MINUTES, "jours": DAY_MINUTES,
    "day": DAY_MINUTES, "days": DAY_MINUTES,
}
_DURATION_PART = re.compile(r"(\d+(?:[.,]\d+)?)\s*([a-z]*)")


def parse_duration_minutes(raw, allow_zero: bool = False) -> int | None:
    """'5min' -> 5, '1h 5min' -> 65, '2j' -> 2880, '1h30' -> 90, '90' -> 90.
    Empty or unparsable text -> None; zero -> None unless `allow_zero`."""
    text = str(raw or "").casefold().replace("\u00a0", " ").replace("\u202f", " ").strip()
    if not text:
        return None
    parts = list(_DURATION_PART.finditer(text))
    leftover = _DURATION_PART.sub(" ", text)
    if not parts or re.sub(r"\b(et|and)\b|[\s+,&]", "", leftover):
        return None
    total = 0.0
    for part in parts:
        unit = part.group(2)
        if unit and unit not in _UNIT_MINUTES:
            return None
        total += float(part.group(1).replace(",", ".")) * _UNIT_MINUTES.get(unit, 1)
    minutes = round(total)
    return minutes if minutes > 0 or allow_zero else None


def format_duration(minutes: int) -> str:
    """65 -> '1h 5min', 2880 -> '2j' (same format as parse_duration_minutes)."""
    days, rest = divmod(int(minutes), DAY_MINUTES)
    hours, mins = divmod(rest, 60)
    return " ".join(
        f"{value}{unit}" for value, unit in ((days, "j"), (hours, "h"), (mins, "min")) if value
    ) or "0min"


_TIME_OF_DAY = re.compile(r"^(\d{1,2})(?:\s*[:h]\s*(\d{1,2})?)?(?::\d{1,2})?$")


def parse_time_of_day(raw) -> int | None:
    """'21:00' -> 1260, '21h' -> 1260, '9h30' -> 570, '21:00:00' -> 1260 (minutes since midnight).
    '24:00' is midnight (0). Empty or invalid text -> None."""
    text = str(raw or "").casefold().replace("\u00a0", " ").strip()
    match = _TIME_OF_DAY.match(text)
    if not match:
        return None
    hours, minutes = int(match.group(1)), int(match.group(2) or 0)
    if minutes > 59 or hours > 24 or (hours == 24 and minutes):
        return None
    return hours % 24 * 60 + minutes


def format_time_of_day(minutes: int) -> str:
    """1260 -> '21:00'."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def parse_run_window(raw_start, raw_end) -> tuple | None:
    """Daily run window from the two "Plage horaire" cells: (start, end) in minutes
    since midnight, start included and end excluded; end <= start wraps past midnight
    (22:00 -> 02:00). Both cells empty -> None (no restriction). One empty, an invalid
    value or start == end raises ValueError."""
    start_text, end_text = str(raw_start or "").strip(), str(raw_end or "").strip()
    if not start_text and not end_text:
        return None
    start, end = parse_time_of_day(start_text), parse_time_of_day(end_text)
    if start is None or end is None:
        raise ValueError(f"plage horaire invalide ('{start_text}' - '{end_text}'), format attendu 21:00")
    if start == end:
        raise ValueError(f"plage horaire invalide : début et fin identiques ('{start_text}')")
    return start, end


def in_run_window(window: tuple | None, now: datetime | None = None) -> bool:
    """True when `now` (default: current time in the cron-job.org timezone) is inside the window."""
    if window is None:
        return True
    now = now or datetime.now(ZoneInfo(CRON_JOB_TIMEZONE))
    minute = now.hour * 60 + now.minute
    start, end = window
    return start <= minute < end if start < end else minute >= start or minute < end


def window_hours(window: tuple) -> list:
    """Hours of the day (0-23) in which at least one minute of the window falls."""
    return sorted({minute // 60 for minute in range(DAY_MINUTES) if in_run_window(window, _minute_to_time(minute))})


def _minute_to_time(minute: int) -> datetime:
    return datetime(2000, 1, 1, minute // 60, minute % 60)


def _window_list(window: tuple | None) -> list:
    """`window` is one daily window (start, end), None (all day) or, for a bot serving two markets with different
    windows, a tuple of those."""
    if window is None or isinstance(window[0], int):
        return [window]
    return list(window)


def format_run_window(window: tuple | None) -> str:
    return " et ".join(
        "toute la journée" if item is None else f"{format_time_of_day(item[0])} - {format_time_of_day(item[1])}"
        for item in _window_list(window)
    )


def _schedulable_intervals() -> list:
    """Intervals cron-job.org can run EXACTLY: a divisor of 60 min, a whole
    number of hours dividing 24, or a whole number of days (<= 31)."""
    minutes = [n for n in range(1, 61) if 60 % n == 0]
    hours = [60 * n for n in range(2, 25) if 24 % n == 0]
    days = [DAY_MINUTES * n for n in range(2, MAX_INTERVAL_DAYS + 1)]
    return sorted({*minutes, *hours, *days})


SCHEDULABLE_INTERVALS = _schedulable_intervals()


def snap_interval_minutes(minutes: int) -> int:
    """Nearest interval cron-job.org's minutes/hours/days lists can express
    exactly (e.g. 7 min -> 6, 45 min -> 30, 100 min -> 120); ties go to the
    shorter interval."""
    return min(SCHEDULABLE_INTERVALS, key=lambda value: (abs(value - minutes), value))


def interval_from_mode(mode) -> int | None:
    """Interval in minutes of a mode label ('2m', '30m', '24h', '1h 5min')."""
    return parse_duration_minutes(mode)


def _build_schedule(interval: int, window: tuple | None = None) -> dict:
    """minutes/hours/mdays lists for a (schedulable) interval. Every key is
    always sent so leaving a pattern restores the others to 'every' (-1).
    With a daily run `window`, only its hours are scheduled (the run itself
    skips the minutes outside it); a daily-or-slower schedule fires at the
    window start instead of DAILY_HOUR. Several windows (see _window_list())
    give the union of their hours, or one launch per start.
    The web app redoes this computation when the window is changed there
    (ConfigRobotsCron.js): keep both identical."""
    windows = [None if item is None or len(window_hours(item)) == 24 else item for item in _window_list(window)]
    if interval >= DAY_MINUTES:
        days = interval // DAY_MINUTES
        mdays = [-1] if days == 1 else list(range(1, 32, days))
        starts = [DAILY_HOUR * 60 if item is None else item[0] for item in windows]
        return {
            "minutes": sorted({start % 60 for start in starts}),
            "hours": sorted({start // 60 for start in starts}),
            "mdays": mdays,
        }
    if None in windows:
        windows = []
    covered = [window_hours(item) for item in windows]
    hours_in_window = sorted(set().union(*covered))
    if len(hours_in_window) == 24:
        windows, hours_in_window = [], []
    if interval < 60:
        return {"minutes": list(range(0, 60, interval)), "hours": hours_in_window or [-1], "mdays": [-1]}
    step = interval // 60
    if not windows:
        return {"minutes": [0], "hours": [-1] if step == 1 else list(range(0, 24, step)), "mdays": [-1]}
    hours = set()
    for item, item_hours in zip(windows, covered):
        hours.update([hour for hour in range(0, 24, step) if hour in item_hours] or [item[0] // 60])
    return {"minutes": [0], "hours": sorted(hours), "mdays": [-1]}


def apply_startup_jitter(state_file: Path, wait_range: tuple | None = None) -> None:
    """Sleeps once, for a random whole-minute duration drawn from `wait_range`
    (low, high in minutes, "Temps attente avant démarrage" bornes of the
    "config robots" sheet) when given,
    else from the jitter range of the LAST KNOWN cron interval (read from `state_file` -
    the same one passed to `ensure_schedule_interval()`; falls back to the
    30 min range if none has ever been recorded yet). Meant to be called
    once, right at the very start of a monitor's own `run()` (before
    login/any real work) - this is where the anti-robotic-cadence
    randomness lives, since the cron-job.org schedule itself is a plain
    fixed interval (see module docstring)."""
    if wait_range is not None:
        low, high = wait_range
        delay_minutes = random.randint(low, high)
        if delay_minutes <= 0:
            return
        log.info("Startup wait: sleeping %sm (random within %s-%s) before proceeding...", delay_minutes, format_duration(low), format_duration(high))
        time.sleep(delay_minutes * 60)
        return
    state = load_state(state_file, DEFAULT_STATE)
    interval = _last_interval(state) or 30
    delay_minutes = random.randint(0, min(MAX_JITTER_MINUTES, interval // 2))
    if delay_minutes <= 0:
        return
    log.info("Startup jitter: sleeping %sm (interval=%s) before proceeding...", delay_minutes, format_duration(interval))
    time.sleep(delay_minutes * 60)


def _last_interval(state: dict) -> int | None:
    """Last interval applied on cron-job.org, from the state (older state
    files only hold the mode label, e.g. '2m' / '30m' / '24h')."""
    value = state.get("cron_schedule_interval_minutes")
    if isinstance(value, int) and value > 0:
        return value
    return interval_from_mode(state.get("cron_schedule_mode"))


# One short retry on a 429 (cron-job.org's own per-account rate limit,
# hit occasionally since Swaper/Lendermarket can both call this API in a
# short window) before giving up and leaving the schedule unchanged.
RATE_LIMIT_RETRY_DELAY_SECONDS = 15


def _patch_schedule(cron_job_id: str, schedule: dict) -> bool:
    if not CRON_JOB_API_KEY or not cron_job_id:
        log.info("CRON_JOB_API_KEY or cron job id missing, skipping cron-job.org update.")
        return False

    endpoint = f"https://api.cron-job.org/jobs/{cron_job_id}"
    payload = {"job": {"schedule": {"timezone": CRON_JOB_TIMEZONE, **schedule}}}

    for attempt in range(1, 3):
        req = request.Request(
            endpoint,
            method="PATCH",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {CRON_JOB_API_KEY}",
                "Content-Type": "application/json",
            },
        )
        try:
            with request.urlopen(req, timeout=20) as resp:
                if 200 <= resp.status < 300:
                    return True
                log.warning("cron-job.org update returned unexpected HTTP status %s.", resp.status)
                return False
        except error.HTTPError as exc:
            details = ""
            try:
                details = exc.read().decode("utf-8", errors="ignore")
            except Exception:
                pass
            if exc.code == 429 and attempt == 1:
                log.warning(
                    "cron-job.org update rate-limited (HTTP 429), retrying once in %ss...",
                    RATE_LIMIT_RETRY_DELAY_SECONDS,
                )
                time.sleep(RATE_LIMIT_RETRY_DELAY_SECONDS)
                continue
            log.warning("cron-job.org update failed (HTTP %s). Response: %s", exc.code, details[:400])
            return False
        except Exception:
            log.exception("cron-job.org update failed.")
            return False

    return False


_KEEP_WINDOW = object()


def _stored_window(state: dict) -> tuple | None:
    def pair(item):
        if isinstance(item, (list, tuple)) and len(item) == 2 and all(isinstance(v, int) for v in item):
            return tuple(item)
        return None

    value = state.get("cron_schedule_window")
    single = pair(value)
    if single or not isinstance(value, (list, tuple)):
        return single
    return tuple(pair(item) for item in value) or None


def ensure_schedule_interval(
    interval_minutes: int, cron_job_id: str, state_file: Path, sufficient: bool | None = None,
    window=_KEEP_WINDOW,
) -> None:
    """PATCHes cron-job.org's schedule to a plain fixed interval ONLY when it
    differs from the last interval recorded in `state_file` - staying on the
    same interval across runs makes zero API calls, to stay well under
    cron-job.org's 100-requests/day account cap (re-added 2026-09-10, after
    the brief 2026-09-09 "always rebuild+PATCH" design blew through that
    budget). An interval cron-job.org cannot express exactly (e.g. 7 min) is
    snapped to the nearest one that it can (see snap_interval_minutes()).
    `sufficient` (balance state the interval was chosen for) is recorded in
    the state file so a later run can re-check the right sheet value before
    its balance is known.
    `window` = daily run window (see parse_run_window(); None = all day) the
    schedule's hours are restricted to; a change of window also triggers a
    PATCH. Omitted = keep the window recorded in the state file."""
    interval = snap_interval_minutes(max(1, int(interval_minutes)))
    if interval != interval_minutes:
        log.warning(
            "Cron interval %s cannot be scheduled exactly on cron-job.org, using %s instead.",
            format_duration(interval_minutes), format_duration(interval),
        )

    state = load_state(state_file, DEFAULT_STATE)
    current = _last_interval(state)
    stored_window = _stored_window(state)
    if window is _KEEP_WINDOW:
        window = stored_window

    if current == interval and window == stored_window:
        log.info("Cron decision: already every %s, skipping cron-job.org API call.", format_duration(interval))
        if sufficient is not None and state.get("cron_schedule_sufficient") != sufficient:
            state["cron_schedule_sufficient"] = sufficient
            save_state(state_file, state)
        return

    old_minutes = state.get("cron_schedule_minutes")
    log.info("Cron timer BEFORE update: minutes=%s (last known interval=%s).", old_minutes, format_duration(current) if current else None)

    schedule = _build_schedule(interval, window)
    log.info(
        "Cron decision: interval changed %s -> %s (run window: %s), updating cron-job.org (new schedule=%s).",
        format_duration(current) if current else None, format_duration(interval), format_run_window(window), schedule,
    )
    if _patch_schedule(cron_job_id, schedule):
        state["cron_schedule_mode"] = format_duration(interval)
        state["cron_schedule_interval_minutes"] = interval
        state["cron_schedule_minutes"] = schedule["minutes"]
        state["cron_schedule_window"] = list(window) if window else None
        if sufficient is not None:
            state["cron_schedule_sufficient"] = sufficient
        save_state(state_file, state)
        log.info("Cron timer AFTER update: every %s (minutes=%s) - was minutes=%s.", format_duration(interval), schedule["minutes"], old_minutes)
    else:
        log.warning("Cron decision: UPDATE failed (target interval=%s, timer unchanged: minutes=%s).", format_duration(interval), old_minutes)



def set_job_enabled(cron_job_id: str, enabled: bool) -> bool:
    """Enable/disable a cron-job.org job outright (its `job.enabled` flag),
    as opposed to `ensure_schedule_interval()` which only ever changes HOW OFTEN an
    enabled job fires. Used by monitors that now poll continuously inside
    a single long-running invocation (e.g. swaper_invest_bot.py's invest loop,
    added 2026-08-01) - the external cron-job.org trigger is disabled for
    the duration of that loop (no need for it to fire a second, overlapping
    run) and re-enabled once the loop stops, success or timeout. Returns
    True on a confirmed API success, False otherwise (missing API key/job
    id, or the request itself failed) - callers should treat False as
    "best effort, not guaranteed" and log accordingly, never raise.
    """
    if not CRON_JOB_API_KEY or not cron_job_id:
        log.info("CRON_JOB_API_KEY or cron job id missing, skipping cron-job.org enable/disable.")
        return False

    endpoint = f"https://api.cron-job.org/jobs/{cron_job_id}"
    payload = {"job": {"enabled": enabled}}
    req = request.Request(
        endpoint,
        method="PATCH",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {CRON_JOB_API_KEY}",
            "Content-Type": "application/json",
        },
    )

    try:
        with request.urlopen(req, timeout=20) as resp:
            if 200 <= resp.status < 300:
                log.info("cron-job.org job %s %s.", cron_job_id, "enabled" if enabled else "disabled")
                return True
            log.warning("cron-job.org enable/disable returned unexpected HTTP status %s.", resp.status)
            return False
    except error.HTTPError as exc:
        details = ""
        try:
            details = exc.read().decode("utf-8", errors="ignore")
        except Exception:
            pass
        log.warning("cron-job.org enable/disable failed (HTTP %s). Response: %s", exc.code, details[:400])
    except Exception:
        log.exception("cron-job.org enable/disable failed.")

    return False
