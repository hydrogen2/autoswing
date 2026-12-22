"""NYSE trading calendar — the enforcing layer's answer to "is the market open?"

Added 2026-09-08 after Labor Day (09-07) exposed the gap: the gate's
market_hours rule was clock-only, so it PASSED on every probe from 09:45 to
15:45 ET on a fully closed market. Nothing bad happened because the brain
knew the date — but that inverts the project's core principle. Refusal
belongs in code, not in an LLM's recollection.

Deliberately a static table rather than a calendar dependency: it is small,
auditable, offline, and testable. The cost is that it EXPIRES, and a silently
expired table is exactly this codebase's most-repeated bug family (a failure
that renders as a benign state — every day would look like a trading day).
So coverage is explicit and the gate FAILS CLOSED past it: better to refuse
entries until someone extends the table than to trade a calendar we no
longer know. Extending it is a one-line-per-year edit.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

# Last date this table is known-good for. Past this, is_trading_day() raises
# and the gate refuses rather than guessing.
COVERAGE_THROUGH = date(2027, 12, 31)

# Full closures (NYSE). Sources: NYSE published holiday calendars.
FULL_CLOSURES: frozenset[date] = frozenset({
    # 2026
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
    date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
    date(2026, 11, 26), date(2026, 12, 25),
    # 2027
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
    date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
    date(2027, 11, 25), date(2027, 12, 24),
})

# Early closes: the session ends 13:00 ET. A full-closure list alone would
# still have let a 15:00 entry through on these days — the same bug wearing
# a different hat. Next one is 2026-11-27, the day after Thanksgiving.
EARLY_CLOSES: frozenset[date] = frozenset({
    date(2026, 11, 27), date(2026, 12, 24),
    date(2027, 11, 26),
})

REGULAR_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)


class CalendarExpired(RuntimeError):
    """Raised past COVERAGE_THROUGH so the caller fails closed, loudly."""


def _guard(d: date) -> None:
    if d > COVERAGE_THROUGH:
        raise CalendarExpired(
            f"trading calendar covers dates through {COVERAGE_THROUGH} but was "
            f"asked about {d}. Extend FULL_CLOSURES/EARLY_CLOSES in "
            f"autoswing/calendar.py. Refusing rather than assuming the market "
            f"is open."
        )


def is_trading_day(d: date) -> bool:
    _guard(d)
    return d.weekday() < 5 and d not in FULL_CLOSURES


def session_close(d: date) -> time:
    """Closing time for a trading day (13:00 ET on early-close days)."""
    _guard(d)
    return EARLY_CLOSE if d in EARLY_CLOSES else REGULAR_CLOSE


def is_market_open(now_et: datetime) -> tuple[bool, str]:
    """(open?, human-readable reason). Reason is surfaced in the gate detail
    so a refusal never reads as a mysterious rejection."""
    d = now_et.date()
    if not is_trading_day(d):
        why = "weekend" if d.weekday() >= 5 else "market holiday"
        return False, f"{d} is a {why}"
    close = session_close(d)
    t = now_et.time()
    if t < REGULAR_OPEN:
        return False, f"pre-open (session {REGULAR_OPEN:%H:%M}-{close:%H:%M} ET)"
    if t >= close:
        early = " (EARLY CLOSE)" if close == EARLY_CLOSE else ""
        return False, f"after close{early} (session ended {close:%H:%M} ET)"
    return True, f"regular session (closes {close:%H:%M} ET)"


# -- Today's session, for callers that must never fail -----------------------
#
# Added 2026-12-22. HQY's time-box fell on Christmas Eve, an early close: the
# preclose window fires at 15:30 ET, two and a half hours after the 13:00
# close, and `manage-positions --enforce` asked nobody whether the market was
# open. It would have cancelled the stop and the target and sent a market
# sell into a closed market. Nothing had ever exercised that path: on the one
# earlier early close (2026-11-27) no exit was due.
#
# The gate fails CLOSED past the table's coverage, because a refused entry
# costs nothing. An exit is the other way round. A rule that stops running
# because a table expired keeps a position past its limit, so nothing below
# raises: when the table cannot answer, the clock alone decides, and the
# answer says so.

# An exit sent in the last moments of a session can land after the bell. The
# market sell then waits for the next open with the stop already cancelled,
# which is the very state the guard exists to prevent.
EXIT_CUTOFF_SECONDS = 120


def _session(now_et: datetime) -> tuple[dict, time | None]:
    d = now_et.date()
    info = {
        "date": d.isoformat(), "weekday": f"{d:%A}",
        "calendar": "ok", "trading_day": None, "early_close": None,
        "hours_et": None, "market_open": False, "detail": "",
    }
    try:
        open_now, why = is_market_open(now_et)
        trading = is_trading_day(d)
        close = session_close(d) if trading else None
        info["early_close"] = bool(trading and close == EARLY_CLOSE)
    except Exception as exc:  # noqa: BLE001 -- e.g. CalendarExpired
        trading = d.weekday() < 5
        close = REGULAR_CLOSE if trading else None
        open_now = trading and REGULAR_OPEN <= now_et.time() < REGULAR_CLOSE
        info["calendar"] = (
            f"unavailable ({type(exc).__name__}): judged by the clock alone, "
            "holidays and early closes unknown")
        why = ("weekday regular hours by the clock" if open_now
               else "outside weekday regular hours by the clock")
    info["trading_day"] = bool(trading)
    if close is not None:
        info["hours_et"] = f"{REGULAR_OPEN:%H:%M}-{close:%H:%M}"
    info["market_open"] = bool(open_now)
    info["detail"] = why
    return info, close


def session_info(now_et: datetime | None = None) -> dict:
    """Today's session as plain facts, as of `now_et`. Never raises.

    `calendar` is "ok" when the table answered. Otherwise it says the answer
    came from the clock alone, and `early_close` stays None (unknown).
    """
    now_et = (now_et or datetime.now(ET)).astimezone(ET)
    return _session(now_et)[0]


def exit_window(now_et: datetime | None = None) -> tuple[bool, str, dict]:
    """May an exit order be sent right now? -> (yes?, why, session facts).

    No while the market is closed, and no in the last EXIT_CUTOFF_SECONDS of
    a session. Never raises.
    """
    now_et = (now_et or datetime.now(ET)).astimezone(ET)
    info, close = _session(now_et)
    if not info["market_open"]:
        return False, f"market is closed ({info['detail']})", info
    if close is not None:
        end = datetime.combine(now_et.date(), close, tzinfo=ET)
        left = (end - now_et).total_seconds()
        if left < EXIT_CUTOFF_SECONDS:
            return False, (
                f"{max(int(left), 0)}s before the {close:%H:%M} ET close, too "
                "late to be sure an exit fills this session"), info
    return True, info["detail"], info


def session_fact(now_et: datetime | None = None) -> str:
    """One line on today's session, injected into every brain window by
    scripts/brain_run.sh. Stated as a fact for the same reason the weekday
    is: the brain should not have to remember that a date is a half day."""
    info = session_info(now_et)
    if info["calendar"] != "ok":
        return (f"UNKNOWN. The trading calendar could not answer for "
                f"{info['date']}. Read `session` in the manage-positions "
                "output, and say so in the digest.")
    if not info["trading_day"]:
        kind = "weekend" if info["weekday"] in ("Saturday", "Sunday") \
            else "market holiday"
        return (f"MARKET CLOSED all day ({info['weekday']} {info['date']} "
                f"is a {kind}). No order can execute today.")
    if info["early_close"]:
        return (f"EARLY CLOSE. Regular session {info['hours_et']} ET: the "
                f"market shuts at {EARLY_CLOSE:%H:%M} ET today.")
    return f"regular session, {info['hours_et']} ET"
