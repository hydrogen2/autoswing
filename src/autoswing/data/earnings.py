"""Earnings calendar via Nasdaq's public API (free, no key), with Yahoo's
calendar (through yfinance) as the second source when Nasdaq does not
answer, and per-symbol next-report lookup via yfinance.

Data honesty rule: when a source doesn't know, we say "unknown" — never
guess. The risk gate treats "unknown" as a rejection, which is the point.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from ..calendar import is_trading_day

ET = ZoneInfo("America/New_York")

NASDAQ_URL = "https://api.nasdaq.com/api/calendar/earnings"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
    "Accept": "application/json",
}

TIMING = {
    "time-pre-market": "bmo",     # before market open -> reaction same day
    "time-after-hours": "amc",    # after close -> reaction next trading day
    "time-not-supplied": "unknown",
}


@dataclass
class Report:
    symbol: str
    report_date: str          # YYYY-MM-DD
    timing: str               # bmo | amc | unknown
    eps_actual: float | None
    eps_forecast: float | None
    surprise_pct: float | None
    num_estimates: int | None
    market_cap: float | None
    company: str = ""
    # Populated by parse_calendar_rows; see quality_flags() for the meanings.
    quality_flags: list[str] = field(default_factory=list)
    # Which calendar produced the row: "nasdaq" or "yahoo". The two disagree
    # often enough (see the Yahoo section below) that every row carries its
    # origin and nothing downstream has to guess.
    source: str = "nasdaq"
    # Yahoo's stated event time, ET ISO-8601, when it gives a real one (the
    # release time once a company has reported). None on Nasdaq rows and on
    # Yahoo's before-open / after-close / unspecified placeholders.
    announced_at: str | None = None


def _money(s: str | None) -> float | None:
    """'$0.71' / '($0.30)' / '-$1.00' / '$3,182,376,227' -> float; '' -> None.

    Nasdaq formats negatives BOTH ways: parens in most rows, but a bare
    minus in some (ECOR 2023-08-09 forecast '-$1.00' parsed as +1.0 until
    2026-08-11, flipping a loss estimate into a beat denominator)."""
    if not s:
        return None
    neg = "(" in s or s.lstrip().startswith("-")
    cleaned = re.sub(r"[^0-9.]", "", s)
    if not cleaned:
        return None
    value = float(cleaned)
    return -value if neg else value


def _number(v) -> float | None:
    """Tolerant float: 'N/A', '', None, or junk -> None. The calendar feed
    uses 'N/A' freely and a missing datum must never crash the scan."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _int(v) -> int | None:
    f = _number(v)
    return int(f) if f is not None else None


# -- data-quality flags --------------------------------------------------------
#
# The calendar feed reports GAAP EPS against a consensus of unknown vintage
# and unknown depth. Three times in a week (2026-08-14 EROC/KTB, 08-17,
# 08-20 DUOT) it produced a surprise_pct that was arithmetically fine and
# economically meaningless, and only the brain's manual news cross-check
# caught it. These flags make the same doubt structural: they never suppress
# a candidate, they label WHY the headline number may not mean what it says.
#
# DUOT 2026-08-20 is the worked example: forecast -$0.02, reported -$0.13
# on ONE estimate -> "-550% miss", while the company actually printed $1.61
# including a $53.2M asset-sale gain and announced a 55MW hosting deal.
# Flags raised: thin_coverage, tiny_denominator, extreme_surprise_ratio.

TINY_DENOMINATOR = 0.10       # |forecast| below this makes the % unstable
EXTREME_SURPRISE_PCT = 200.0  # beyond this the ratio is noise, not signal
SURPRISE_TOLERANCE_PCT = 5.0  # feed's own surprise vs derived, rounding slack


def quality_flags(r: "Report") -> list[str]:
    """Reasons the headline surprise may mislead. Never a rejection —
    the brain decides; this only ensures it cannot be surprised silently."""
    flags = []
    if r.num_estimates is None and r.source == "yahoo":
        # Yahoo's calendar carries no analyst count at all. "thin" would be
        # a claim; this says the depth of the consensus was not available.
        flags.append("coverage_unknown")
    elif (r.num_estimates or 0) < 3:
        flags.append("thin_coverage")
    a, f = r.eps_actual, r.eps_forecast
    if a is None or f is None:
        flags.append("incomplete_eps")
        return flags
    if abs(f) < TINY_DENOMINATOR:
        flags.append("tiny_denominator")
    if (a < 0) != (f < 0):
        flags.append("sign_flip")
    if r.surprise_pct is not None:
        if abs(r.surprise_pct) > EXTREME_SURPRISE_PCT:
            flags.append("extreme_surprise_ratio")
        if f != 0:
            derived = 100.0 * (a - f) / abs(f)
            if abs(derived - r.surprise_pct) > SURPRISE_TOLERANCE_PCT:
                flags.append("surprise_inconsistent")
    return flags


def parse_calendar_rows(rows: list[dict], day: date) -> list[Report]:
    reports = []
    for r in rows:
        symbol = (r.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        reports.append(
            Report(
                symbol=symbol,
                report_date=day.isoformat(),
                timing=TIMING.get(r.get("time"), "unknown"),
                eps_actual=_money(r.get("eps")),
                eps_forecast=_money(r.get("epsForecast")),
                surprise_pct=_number(r.get("surprise")),
                num_estimates=_int(r.get("noOfEsts")),
                market_cap=_money(r.get("marketCap")),
                company=r.get("name", ""),
            )
        )
        reports[-1].quality_flags = quality_flags(reports[-1])
    return reports


def fetch_calendar_rows(day: date, session: requests.Session | None = None) -> list[dict]:
    """Raw calendar rows for one day, unparsed. The backtest caches these
    verbatim so parser fixes apply retroactively on reread."""
    s = session or requests.Session()
    resp = s.get(
        NASDAQ_URL, params={"date": day.isoformat()}, headers=HEADERS, timeout=20
    )
    resp.raise_for_status()
    return ((resp.json().get("data") or {}).get("rows")) or []


# -- second source: Yahoo's earnings calendar -------------------------------------
#
# 2026-12-17 15:45 UTC: Nasdaq's edge began refusing every request from this
# host. TLS completes, then the HTTP/2 stream is reset or HTTP/1.1 hangs, on
# api.nasdaq.com and www.nasdaq.com alike, IPv4 and IPv6, whatever the
# headers. That is a block, not an outage, and it is not ours to get around.
# For five days the scan, the movers exclusion, the upcoming list and
# forecast scoring were all dark. Owner ruling 2026-12-22: Nasdaq when it
# answers, Yahoo when it does not, every result stamped with its source.
#
# The two calendars are NOT interchangeable. Measured against cached Nasdaq
# days before shipping:
#   * coverage: Yahoo listed 355 of the 393 names >= $300M cap on
#     2026-08-06 and 15 of 16 on 2026-09-10;
#   * EPS basis: reported EPS agreed within 2 cents on only 58% of shared
#     names (203/353); the surprise had the same sign on 89% (271/304);
#   * no analyst count, so thin coverage cannot be judged (coverage_unknown);
#   * Yahoo states the actual release time, which Nasdaq does not.
# So a Yahoo row is never passed off as a Nasdaq row: Report.source says
# which it is, results after the switch are a different measurement from
# the months before it, and the backtest's frozen calendar cache stays
# Nasdaq-only (it calls fetch_calendar_rows directly and fails loudly).

class CalendarUnavailable(RuntimeError):
    """No calendar source answered. Never to be read as an empty day."""


YAHOO_PAGE_ROWS = 100   # Yahoo's hard cap per request
YAHOO_MAX_PAGES = 80    # 8,000 rows; a peak-season week is about 3,000
_YAHOO_COLUMNS = ("Symbol", "Company", "Marketcap", "Event Start Date",
                  "Timing", "EPS Estimate", "Reported EPS", "Surprise(%)")
_RTH_OPEN_MIN = 9 * 60 + 30
_RTH_CLOSE_MIN = 16 * 60


def _yahoo_calendar_rows(first: date, last: date) -> list[dict]:
    """Every Yahoo earnings-calendar row for ET days first..last, one plain
    dict per row. The only network call of the Yahoo path; tests replace it.

    Yahoo reads the bounds as ET days with the end exclusive: [D, D+1]
    returned exactly the 494 rows dated 2026-08-06 ET, a late-evening
    release (19:03 ET) included. parse_yahoo_rows re-checks every row's ET
    date regardless.
    """
    import yfinance as yf

    calendars = getattr(yf, "Calendars", None)
    if calendars is None:
        raise CalendarUnavailable(
            "installed yfinance has no earnings calendar (yf.Calendars)")
    start, end = first.isoformat(), (last + timedelta(days=1)).isoformat()
    cal = calendars(start=start, end=end)
    rows: list[dict] = []
    for page in range(YAHOO_MAX_PAGES):
        # filter_most_active defaults to True, which silently narrows the
        # calendar to a screener's "most active" names: always off here.
        df = cal.get_earnings_calendar(
            filter_most_active=False, start=start, end=end,
            limit=YAHOO_PAGE_ROWS, offset=page * YAHOO_PAGE_ROWS, force=True)
        if df is None or df.empty:
            return rows
        df = df.reset_index()
        missing = [c for c in _YAHOO_COLUMNS if c not in df.columns]
        if missing:
            # A renamed column would otherwise parse as "every figure
            # unknown" and render as a quiet day.
            raise CalendarUnavailable(
                f"Yahoo calendar changed shape: missing columns {missing}")
        rows.extend(df.to_dict("records"))
        if len(df) < YAHOO_PAGE_ROWS:
            return rows
    # Pages come largest market cap first, so a silent cut here would drop
    # the small caps and look like a complete calendar.
    raise CalendarUnavailable(
        f"Yahoo calendar for {start}..{end} did not end within "
        f"{YAHOO_MAX_PAGES} pages; refusing a truncated calendar")


def _yahoo_number(v) -> float | None:
    """Yahoo figure -> float, None when absent. yfinance hands missing
    values over as NaN, and it also turns an exact 0.0 into NaN (Yahoo
    fills unreported surprise cells with a placeholder zero, so a zero is
    ambiguous at the source). An exact-zero EPS therefore reads as unknown
    here, never as a guess."""
    f = _number(v)
    return None if f is None or f != f else f


def _yahoo_timing(code, minute_of_day: int) -> str:
    """Yahoo's event-time type -> bmo | amc | unknown.

    BMO and AMC are Yahoo's own labels (their timestamps are placeholders).
    TAS, "time as specified", carries a real clock time: before the open is
    bmo, at or after the regular close is amc. A release DURING the session
    is neither, and so is TNS (not supplied): both stay "unknown" and take
    the bigger-move-of-two-sessions path, with the stated time riding along
    in announced_at for whoever reads the row.
    """
    code = str(code or "").strip().upper()
    if code in ("BMO", "AMC"):
        return code.lower()
    if code == "TAS":
        if minute_of_day < _RTH_OPEN_MIN:
            return "bmo"
        if minute_of_day >= _RTH_CLOSE_MIN:
            return "amc"
    return "unknown"


def parse_yahoo_rows(rows: list[dict], first: date, last: date) -> dict[date, list[Report]]:
    """Yahoo calendar rows -> Reports bucketed by ET report date. Every day
    in first..last gets a key (an empty list is a real empty day); rows
    dated outside the range are dropped."""
    days: dict[date, dict[str, Report]] = {
        first + timedelta(days=i): {} for i in range((last - first).days + 1)
    }
    for row in rows:
        # Yahoo spells share classes with dashes (BRK-B); the rest of the
        # pipeline keys on the dotted form and translates back for prices.
        symbol = str(row.get("Symbol") or "").strip().upper().replace("-", ".")
        ts = row.get("Event Start Date")
        if not symbol or ts is None or ts != ts:   # NaT != NaT
            continue
        if hasattr(ts, "to_pydatetime"):
            ts = ts.to_pydatetime()
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        et = ts.astimezone(ET)
        bucket = days.get(et.date())
        if bucket is None:
            continue
        code = str(row.get("Timing") or "").strip().upper()
        actual = _yahoo_number(row.get("Reported EPS"))
        estimate = _yahoo_number(row.get("EPS Estimate"))
        surprise = _yahoo_number(row.get("Surprise(%)"))
        if surprise is None and actual is not None and estimate:
            # Restores the inline print (0%) that the zero-to-NaN step
            # erased. Arithmetic on two known figures, not a guess.
            surprise = round(100.0 * (actual - estimate) / abs(estimate), 2)
        company = row.get("Company")
        report = Report(
            symbol=symbol,
            report_date=et.date().isoformat(),
            timing=_yahoo_timing(code, et.hour * 60 + et.minute),
            eps_actual=actual,
            eps_forecast=estimate,
            surprise_pct=surprise,
            num_estimates=None,
            market_cap=_yahoo_number(row.get("Marketcap")),
            company=company if isinstance(company, str) else "",
            source="yahoo",
            announced_at=(et.isoformat(timespec="seconds")
                          if code == "TAS" else None),
        )
        report.quality_flags = quality_flags(report)
        held = bucket.get(symbol)
        # One row per symbol per day; if Yahoo ever lists two, the one that
        # carries more of the print wins.
        if held is None or _yahoo_completeness(report) > _yahoo_completeness(held):
            bucket[symbol] = report
    return {day: list(by_symbol.values()) for day, by_symbol in days.items()}


def _yahoo_completeness(r: Report) -> tuple[bool, bool]:
    return (r.eps_actual is not None, r.eps_forecast is not None)


# Per-process state. Every CLI command is its own process, so this is "what
# happened during this command": the first Nasdaq failure (which stops
# further Nasdaq attempts, so a four-day scan pays one timeout and not
# four), the Yahoo days already fetched, and which source served each day.
_nasdaq_error: str | None = None
_yahoo_days: dict[date, list[Report]] = {}
_day_source: dict[date, str] = {}
_span: tuple[date, date] | None = None


def reset_calendar_state() -> None:
    """Forget the breaker, the Yahoo cache and the provenance (tests)."""
    global _nasdaq_error, _span
    _nasdaq_error = None
    _span = None
    _yahoo_days.clear()
    _day_source.clear()


@contextmanager
def calendar_span(first: date, last: date):
    """Declare the run of days about to be asked for, so the Yahoo source
    can answer all of them from one paged query instead of one per day."""
    global _span
    previous, _span = _span, (min(first, last), max(first, last))
    try:
        yield
    finally:
        _span = previous


def calendar_provenance() -> dict:
    """Which source served the calendar days this process asked for.

    source: "nasdaq", "yahoo", "mixed", or None when no day was fetched.
    A scan that reads Yahoo is a different measurement from one that reads
    Nasdaq; this is what lets the journal tell them apart afterwards.
    """
    by_day = {d.isoformat(): src for d, src in sorted(_day_source.items())}
    kinds = sorted(set(by_day.values()))
    return {
        "source": None if not kinds else kinds[0] if len(kinds) == 1 else "mixed",
        "by_day": by_day,
        "nasdaq_error": _nasdaq_error,
    }


def _yahoo_day(day: date) -> list[Report]:
    if day not in _yahoo_days:
        first, last = (_span if _span and _span[0] <= day <= _span[1]
                       else (day, day))
        try:
            loaded = parse_yahoo_rows(_yahoo_calendar_rows(first, last), first, last)
        except Exception as e:
            detail = str(e) if isinstance(e, CalendarUnavailable) \
                else f"{type(e).__name__}: {e}"
            raise CalendarUnavailable(
                f"earnings calendar unavailable. nasdaq: {_nasdaq_error}; "
                f"yahoo: {detail}") from e
        _yahoo_days.update(loaded)
    _day_source[day] = "yahoo"
    return list(_yahoo_days[day])


def fetch_calendar_day(day: date, session: requests.Session | None = None) -> list[Report]:
    """One day's reporters: Nasdaq when it answers, Yahoo when it does not.

    ANY failure to obtain Nasdaq's rows counts (timeout, refused stream,
    HTTP error, a body that is not the expected JSON); a parser fault on
    rows that did arrive stays loud. Raises CalendarUnavailable when
    neither source answers, which callers must not read as an empty day.
    """
    global _nasdaq_error
    if _nasdaq_error is None:
        try:
            rows = fetch_calendar_rows(day, session)
        except Exception as e:
            _nasdaq_error = f"{type(e).__name__}: {e}"
        else:
            _day_source[day] = "nasdaq"
            return parse_calendar_rows(rows, day)
    return _yahoo_day(day)


def recent_reporters(days_back: int, today: date | None = None) -> list[Report]:
    """Every report in the last `days_back` TRADING days, today included —
    after-close reporters from the prior session are this morning's
    freshest candidates.

    Counting calendar days and skipping weekends silently shrank the window
    whenever it crossed one: a Monday scan at the default 3 covered only
    Fri+Mon, so Thursday reporters — whose reaction day was Friday — never
    appeared at all (2026-09-14: 0 candidates vs 10 on a wider window).
    """
    today = today or date.today()
    session = requests.Session()
    days: list[date] = []
    day = today
    while len(days) < days_back + 1:
        if is_trading_day(day):
            days.append(day)
        day -= timedelta(days=1)
    reports: list[Report] = []
    # Newest first, as before. The span lets the Yahoo source serve the
    # whole lookback from one query once Nasdaq has failed.
    with calendar_span(days[-1], days[0]):
        for day in days:
            reports.extend(fetch_calendar_day(day, session))
    return reports


def next_earnings_date(symbol: str) -> str:
    """Next scheduled report as YYYY-MM-DD, 'none', or 'unknown'.

    'none' is only returned when it can be *derived*: the company reported
    within the last 30 days, so the next quarterly report cannot fall inside
    any sane blackout window. Everything else unverifiable is 'unknown'
    (which the gate rejects) — never a guess.
    """
    import yfinance as yf

    now_et = datetime.now(ET)
    today = now_et.date()
    ticker = yf.Ticker(symbol)
    known: list[date] = []
    stamped: list[datetime] = []   # rows that carry a report time

    try:
        known.extend(ticker.calendar.get("Earnings Date") or [])
    except Exception:
        pass
    try:
        df = ticker.get_earnings_dates(limit=8)
        if df is not None:
            for ts in df.index:
                known.append(ts.date())
                if getattr(ts, "tzinfo", None) is not None:
                    stamped.append(ts.to_pydatetime().astimezone(ET))
    except Exception:
        pass

    return resolve_next_earnings(known, stamped, now_et)


def reported_surprise(symbol: str, report_date: date,
                      window_days: int = 2,
                      fallback_estimate: float | None = None) -> float | None:
    """EPS surprise % from yfinance's per-symbol report history — the
    scoring fallback when the Nasdaq day-rows never backfill actuals.

    The calendar is a pre-print source: rows appear with forecasts, but
    for some symbols `eps`/`surprise` stay 'N/A' forever after a real,
    public print (DSGX/LPTH 2026-09-10 burned as eps_actual "unknown" six
    days later). Matches within ±window_days because feeds disagree by a
    day around AMC prints; derives the % from reported vs estimate rather
    than trusting a provider's own surprise column. Returns None when no
    complete row lands in the window — never a guess.

    `fallback_estimate` is the consensus the forecast was made against;
    it stands in ONLY for a missing provider estimate, never a missing
    reported number. Yahoo often carries the reported EPS but no estimate
    for single-analyst microcaps (NB 2026-09-11: a real ~-$0.19 print was
    skipped for its NaN estimate and the leg burned as "unknown").
    """
    import math

    import yfinance as yf

    try:
        df = yf.Ticker(symbol).get_earnings_dates(limit=12)
    except Exception:
        return None
    if df is None:
        return None
    best: tuple[int, float, float] | None = None  # (gap, reported, estimate)
    for ts, row in df.iterrows():
        try:
            gap = abs((ts.date() - report_date).days)
            reported = float(row.get("Reported EPS"))
        except (AttributeError, TypeError, ValueError):
            continue
        if gap > window_days or math.isnan(reported):
            continue
        try:
            estimate = float(row.get("EPS Estimate"))
        except (TypeError, ValueError):
            estimate = float("nan")
        if math.isnan(estimate):
            if fallback_estimate is None:
                continue
            estimate = float(fallback_estimate)
        if best is None or gap < best[0]:
            best = (gap, reported, estimate)
    if best is None or best[2] == 0:
        return None
    _, actual, forecast = best
    return 100.0 * (actual - forecast) / abs(forecast)


def next_ex_dividend_date(symbol: str) -> str:
    """Next ex-dividend date as YYYY-MM-DD, 'none', or 'unknown'.

    Surfaced per position so a protective stop sitting within gap distance
    of a dividend is visible BEFORE the open mechanically trades through it
    (HTHT 2026-09-08: an $0.87/ADS ex-div gap fired an unadjusted stop).
    'none' means no upcoming date is declared — Yahoo keeps the most recent
    past ex-div until the next is announced, and a past date is behind us.
    'unknown' means the lookup failed; never conflate the two.
    """
    import yfinance as yf

    try:
        raw = (yf.Ticker(symbol).calendar or {}).get("Ex-Dividend Date")
    except Exception:
        return "unknown"
    found = raw if isinstance(raw, (list, tuple)) else [raw]
    dates = []
    for x in found:
        if isinstance(x, datetime):
            dates.append(x.date())
        elif isinstance(x, date):
            dates.append(x)
        elif hasattr(x, "date") and callable(x.date):  # pandas.Timestamp
            dates.append(x.date())
    return resolve_next_ex_dividend(dates, datetime.now(ET).date())


def resolve_next_ex_dividend(dates: list[date], today: date) -> str:
    """Pure decision over fetched ex-div dates (unit-testable without
    yfinance). Ex-div TODAY still counts as upcoming: the gap lands at
    today's open, which is exactly when the stop trap fires."""
    future = sorted(d for d in dates if d >= today)
    return future[0].isoformat() if future else "none"


def resolve_next_earnings(known: list[date], stamped: list[datetime],
                          now_et: datetime) -> str:
    """Pure decision over the fetched dates (unit-testable without yfinance).

    Same-day BMO staleness (family instance #7, HTHT 2026-08-17): a report
    dated TODAY that already printed before the open is not "upcoming" —
    treating it as such trips the earnings blackout on legitimate day-0
    PEAD entries. Deterministic test: the row's own timestamp is at/before
    the open and that time has passed. AMC rows stay upcoming until they
    print; unstamped same-day rows stay upcoming (never guess)."""
    today = now_et.date()
    reported_today = {
        ts.date() for ts in stamped
        if ts.date() == today
        and (ts.hour, ts.minute) <= (9, 30)
        and now_et >= ts
    }

    future = sorted(d for d in known if d >= today and d not in reported_today)
    if future:
        return future[0].isoformat()
    past = [d for d in known if d < today or d in reported_today]
    if past and (today - max(past)).days <= 30:
        return "none"  # just reported; next report is a quarter away
    return "unknown"


def earnings_stamps(symbol: str, limit: int = 12) -> list[datetime]:
    """Past and upcoming report datetimes (ET) that carry a time of day.
    Unstamped rows are dropped: a date without a time cannot say whether the
    print landed before or after the session."""
    import yfinance as yf

    out: list[datetime] = []
    df = yf.Ticker(symbol).get_earnings_dates(limit=limit)
    if df is not None:
        for ts in df.index:
            if getattr(ts, "tzinfo", None) is not None:
                out.append(ts.to_pydatetime().astimezone(ET))
    return out
