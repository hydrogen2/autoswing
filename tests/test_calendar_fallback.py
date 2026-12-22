"""The earnings calendar's second source (owner ruling 2026-12-22).

Nasdaq's edge began refusing this host on 2026-12-17 and the scan, the
movers exclusion, the upcoming list and forecast scoring went dark for
five days. fetch_calendar_day now reads Nasdaq when it answers and Yahoo
(through yfinance) when it does not. These tests pin the three things
that make that safe:

  * a Yahoo row is parsed honestly (what Yahoo does not say stays unknown);
  * the switch is visible (every row and every scan names its source);
  * a dead calendar is never rendered as a quiet day.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timezone

import pandas as pd
import pytest
import requests

from autoswing.data import candidates, earnings
from autoswing.data.earnings import (
    CalendarUnavailable, Report, _yahoo_calendar_rows as real_yahoo_rows,
    calendar_provenance, calendar_span, fetch_calendar_day, parse_yahoo_rows,
    quality_flags, recent_reporters,
)

NAN = float("nan")
D = date(2026, 12, 16)          # a Wednesday, EST (UTC-5)


def utc(y, mo, d, h, mi=0):
    return pd.Timestamp(datetime(y, mo, d, h, mi, tzinfo=timezone.utc))


def yrow(symbol="TTC", start=None, code="TAS", est=0.98, act=1.03,
         surprise=5.64, cap=8.4e9, company="The Toro Company"):
    """One row as yfinance's earnings calendar hands it over."""
    return {"Symbol": symbol, "Company": company, "Marketcap": cap,
            "Event Name": NAN,
            "Event Start Date": start if start is not None else utc(2026, 12, 16, 13, 7),
            "Timing": code, "EPS Estimate": est, "Reported EPS": act,
            "Surprise(%)": surprise}


def one(rows, day=D):
    out = parse_yahoo_rows(rows, day, day)[day]
    assert len(out) == 1, out
    return out[0]


class TestYahooRowParsing:
    def test_reported_row_carries_the_print_and_its_origin(self):
        r = one([yrow()])
        assert (r.symbol, r.report_date, r.company) == (
            "TTC", "2026-12-16", "The Toro Company")
        assert (r.eps_actual, r.eps_forecast, r.surprise_pct) == (1.03, 0.98, 5.64)
        assert r.market_cap == 8.4e9
        assert r.source == "yahoo"

    def test_release_before_the_open_is_bmo(self):
        r = one([yrow(start=utc(2026, 12, 16, 13, 7))])      # 08:07 ET
        assert r.timing == "bmo"
        assert r.announced_at == "2026-12-16T08:07:00-05:00"

    def test_release_after_the_close_is_amc(self):
        r = one([yrow(start=utc(2026, 12, 16, 21, 34))])     # 16:34 ET
        assert r.timing == "amc"

    def test_release_at_the_closing_bell_is_amc(self):
        assert one([yrow(start=utc(2026, 12, 16, 21, 0))]).timing == "amc"

    def test_release_one_minute_before_the_open_is_bmo(self):
        assert one([yrow(start=utc(2026, 12, 16, 14, 29))]).timing == "bmo"

    def test_release_during_the_session_is_unknown_with_its_time_kept(self):
        # Neither before the open nor after the close: the reaction day is
        # not ours to assert, so it takes the unknown path, and the stated
        # time rides along for whoever reads the row.
        r = one([yrow(start=utc(2026, 12, 16, 15, 2))])      # 10:02 ET
        assert r.timing == "unknown"
        assert r.announced_at == "2026-12-16T10:02:00-05:00"

    @pytest.mark.parametrize("code,expected", [("BMO", "bmo"), ("AMC", "amc")])
    def test_yahoo_labels_are_taken_as_given(self, code, expected):
        # Scheduled rows carry placeholder clock times (13:30Z / 21:00Z);
        # the label is the information, the time is not an announcement.
        r = one([yrow(start=utc(2026, 12, 16, 10), code=code, act=NAN, surprise=NAN)])
        assert r.timing == expected
        assert r.announced_at is None

    def test_time_not_supplied_is_unknown(self):
        r = one([yrow(start=utc(2026, 12, 16, 10), code="TNS", act=NAN, surprise=NAN)])
        assert r.timing == "unknown"
        assert r.announced_at is None

    def test_unrecognised_code_is_unknown_not_a_guess(self):
        assert one([yrow(code="???")]).timing == "unknown"

    def test_evening_release_belongs_to_its_et_day(self):
        # 19:03 ET on the 16th is 00:03 UTC on the 17th (OGI, 2026-12-16).
        r = one([yrow(symbol="OGI", start=utc(2026, 12, 17, 0, 3))])
        assert r.report_date == "2026-12-16"
        assert r.timing == "amc"

    def test_et_day_follows_daylight_time(self):
        # 2026-08-06 is EDT (UTC-4): 03:30 UTC on the 7th is 23:30 ET on
        # the 6th; 04:30 UTC is already the 7th.
        d6, d7 = date(2026, 8, 6), date(2026, 8, 7)
        out = parse_yahoo_rows([
            yrow(symbol="LATE", start=utc(2026, 8, 7, 3, 30)),
            yrow(symbol="NEXT", start=utc(2026, 8, 7, 4, 30)),
        ], d6, d7)
        assert [r.symbol for r in out[d6]] == ["LATE"]
        assert [r.symbol for r in out[d7]] == ["NEXT"]
        assert out[d7][0].timing == "bmo"                     # 00:30 ET

    def test_naive_timestamp_is_read_as_utc(self):
        r = one([yrow(start=pd.Timestamp("2026-12-16 21:34:00"))])
        assert (r.report_date, r.timing) == ("2026-12-16", "amc")

    def test_rows_outside_the_asked_days_are_dropped(self):
        out = parse_yahoo_rows([
            yrow(symbol="IN"),
            yrow(symbol="BEFORE", start=utc(2026, 12, 15, 13)),
            yrow(symbol="AFTER", start=utc(2026, 12, 17, 13)),
        ], D, D)
        assert list(out) == [D]
        assert [r.symbol for r in out[D]] == ["IN"]

    def test_every_asked_day_has_a_key_even_when_empty(self):
        out = parse_yahoo_rows([], date(2026, 12, 14), D)
        assert out == {date(2026, 12, 14): [], date(2026, 12, 15): [], D: []}

    def test_share_class_symbol_uses_the_dotted_form(self):
        # prices.py turns BRK.B back into BRK-B for the Yahoo price fetch.
        assert one([yrow(symbol="PBR-A")]).symbol == "PBR.A"

    def test_missing_figures_stay_unknown(self):
        r = one([yrow(est=NAN, act=NAN, surprise=NAN, cap=NAN, company=NAN)])
        assert (r.eps_actual, r.eps_forecast, r.surprise_pct) == (None, None, None)
        assert r.market_cap is None
        assert r.company == ""
        assert "incomplete_eps" in r.quality_flags

    def test_inline_print_gets_its_zero_surprise_back(self):
        # yfinance turns Yahoo's 0.0 surprise into NaN. With both EPS
        # figures present the surprise is arithmetic, and an inline print
        # must not read as "no surprise figure".
        assert one([yrow(est=1.25, act=1.25, surprise=NAN)]).surprise_pct == 0.0

    def test_missing_surprise_is_derived_from_the_two_figures(self):
        assert one([yrow(est=-0.50, act=-0.25, surprise=NAN)]).surprise_pct == 50.0

    def test_surprise_is_not_invented_without_an_estimate(self):
        assert one([yrow(est=NAN, act=1.0, surprise=NAN)]).surprise_pct is None

    def test_yahoos_own_surprise_wins_when_present(self):
        assert one([yrow(est=1.0, act=1.1, surprise=9.7)]).surprise_pct == 9.7

    def test_rows_without_symbol_or_date_are_skipped(self):
        out = parse_yahoo_rows([
            yrow(symbol=""), yrow(symbol="NAT", start=pd.NaT), yrow(symbol="OK"),
        ], D, D)
        assert [r.symbol for r in out[D]] == ["OK"]

    def test_duplicate_symbol_keeps_the_row_with_the_print(self):
        scheduled = yrow(start=utc(2026, 12, 16, 21), code="AMC", act=NAN, surprise=NAN)
        released = yrow(start=utc(2026, 12, 16, 21, 6))
        for rows in ([scheduled, released], [released, scheduled]):
            r = one(rows)
            assert r.eps_actual == 1.03
            assert r.announced_at == "2026-12-16T16:06:00-05:00"


class TestCoverageFlag:
    def test_yahoo_row_says_coverage_unknown_not_thin(self):
        flags = one([yrow()]).quality_flags
        assert "coverage_unknown" in flags
        assert "thin_coverage" not in flags

    def test_nasdaq_row_without_a_count_is_still_thin(self):
        # Unchanged behaviour: only the source that cannot know says unknown.
        r = Report(symbol="T", report_date="2026-12-16", timing="amc",
                   eps_actual=1.0, eps_forecast=0.8, surprise_pct=25.0,
                   num_estimates=None, market_cap=2e9)
        assert r.source == "nasdaq"
        assert quality_flags(r) == ["thin_coverage"]

    def test_nasdaq_row_with_coverage_is_clean(self):
        r = Report(symbol="T", report_date="2026-12-16", timing="amc",
                   eps_actual=1.0, eps_forecast=0.8, surprise_pct=25.0,
                   num_estimates=5, market_cap=2e9)
        assert quality_flags(r) == []


NASDAQ_ROW = {"symbol": "ABM", "name": "ABM Industries", "time": "time-pre-market",
              "eps": "$1.34", "epsForecast": "$1.25", "surprise": "7.2",
              "noOfEsts": "6", "marketCap": "$3,067,767,000"}


class Sources:
    """Stand-ins for both network calls, with a record of who was asked."""

    def __init__(self, monkeypatch, *, nasdaq=None, yahoo=None):
        self.nasdaq_calls: list[date] = []
        self.yahoo_calls: list[tuple[date, date]] = []
        self._nasdaq = nasdaq if nasdaq is not None else (lambda day: [NASDAQ_ROW])
        self._yahoo = yahoo if yahoo is not None else (
            lambda first, last: [yrow(start=utc(first.year, first.month, first.day, 13, 7))])
        monkeypatch.setattr(earnings, "fetch_calendar_rows", self.nasdaq_rows)
        monkeypatch.setattr(earnings, "_yahoo_calendar_rows", self.yahoo_rows)

    def nasdaq_rows(self, day, session=None):
        self.nasdaq_calls.append(day)
        return self._nasdaq(day)

    def yahoo_rows(self, first, last):
        self.yahoo_calls.append((first, last))
        return self._yahoo(first, last)


def refused(day):
    raise requests.exceptions.ReadTimeout(
        "HTTPSConnectionPool(host='api.nasdaq.com', port=443): Read timed out.")


class TestFallback:
    def test_nasdaq_answers_and_yahoo_is_never_asked(self, monkeypatch):
        src = Sources(monkeypatch)
        reports = fetch_calendar_day(D)
        assert [(r.symbol, r.source, r.num_estimates) for r in reports] == [
            ("ABM", "nasdaq", 6)]
        assert src.yahoo_calls == []
        assert calendar_provenance() == {
            "source": "nasdaq", "by_day": {"2026-12-16": "nasdaq"},
            "nasdaq_error": None}

    def test_refused_nasdaq_falls_back_to_yahoo(self, monkeypatch):
        src = Sources(monkeypatch, nasdaq=refused)
        reports = fetch_calendar_day(D)
        assert [(r.symbol, r.source) for r in reports] == [("TTC", "yahoo")]
        assert src.yahoo_calls == [(D, D)]
        p = calendar_provenance()
        assert p["source"] == "yahoo"
        assert p["by_day"] == {"2026-12-16": "yahoo"}
        assert p["nasdaq_error"].startswith("ReadTimeout: ")

    @pytest.mark.parametrize("failure", [
        requests.exceptions.ConnectionError("stream reset"),
        requests.exceptions.HTTPError("403 Client Error: Forbidden"),
        ValueError("Expecting value: line 1 column 1 (char 0)"),
        AttributeError("'list' object has no attribute 'get'"),
    ])
    def test_any_failure_to_obtain_nasdaq_rows_counts(self, monkeypatch, failure):
        def broken(day):
            raise failure
        Sources(monkeypatch, nasdaq=broken)
        assert fetch_calendar_day(D)[0].source == "yahoo"

    def test_empty_nasdaq_day_is_a_real_empty_day(self, monkeypatch):
        # No reporters is an answer. Only a failure to answer falls back.
        src = Sources(monkeypatch, nasdaq=lambda day: [])
        assert fetch_calendar_day(D) == []
        assert src.yahoo_calls == []
        assert calendar_provenance()["source"] == "nasdaq"

    def test_parser_fault_on_rows_that_arrived_stays_loud(self, monkeypatch):
        src = Sources(monkeypatch)

        def boom(rows, day):
            raise KeyError("parser bug")
        monkeypatch.setattr(earnings, "parse_calendar_rows", boom)
        with pytest.raises(KeyError):
            fetch_calendar_day(D)
        assert src.yahoo_calls == []

    def test_nasdaq_is_tried_once_per_process(self, monkeypatch):
        # A refused request costs a 20s timeout. One is enough to know.
        src = Sources(monkeypatch, nasdaq=refused)
        for day in (D, date(2026, 12, 15), date(2026, 12, 14)):
            fetch_calendar_day(day)
        assert src.nasdaq_calls == [D]
        assert len(src.yahoo_calls) == 3

    def test_yahoo_day_is_fetched_once(self, monkeypatch):
        src = Sources(monkeypatch, nasdaq=refused)
        first = fetch_calendar_day(D)
        second = fetch_calendar_day(D)
        assert src.yahoo_calls == [(D, D)]
        assert first == second and first is not second

    def test_both_sources_down_is_an_error_naming_both(self, monkeypatch):
        def yahoo_down(first, last):
            raise RuntimeError("Too Many Requests")
        Sources(monkeypatch, nasdaq=refused, yahoo=yahoo_down)
        with pytest.raises(CalendarUnavailable) as e:
            fetch_calendar_day(D)
        msg = str(e.value)
        assert "nasdaq: ReadTimeout" in msg
        assert "yahoo: RuntimeError: Too Many Requests" in msg

    def test_a_dead_calendar_is_never_an_empty_day(self, monkeypatch):
        # The recurring bug family: a failure that renders as a quiet day.
        def yahoo_down(first, last):
            raise CalendarUnavailable("Yahoo calendar changed shape: missing columns ['Timing']")
        Sources(monkeypatch, nasdaq=refused, yahoo=yahoo_down)
        with pytest.raises(CalendarUnavailable, match="changed shape"):
            recent_reporters(2, today=D)

    def test_a_failed_yahoo_load_is_retried_not_cached(self, monkeypatch):
        attempts = []

        def flaky(first, last):
            attempts.append((first, last))
            if len(attempts) == 1:
                raise RuntimeError("Too Many Requests")
            return [yrow()]
        Sources(monkeypatch, nasdaq=refused, yahoo=flaky)
        with pytest.raises(CalendarUnavailable):
            fetch_calendar_day(D)
        assert [r.symbol for r in fetch_calendar_day(D)] == ["TTC"]


class TestLookbackSpan:
    def test_whole_lookback_is_one_yahoo_query(self, monkeypatch):
        def yahoo(first, last):
            return [yrow(symbol="MON", start=utc(2026, 12, 14, 13)),
                    yrow(symbol="TUE", start=utc(2026, 12, 15, 21, 30)),
                    yrow(symbol="WED", start=utc(2026, 12, 16, 13))]
        src = Sources(monkeypatch, nasdaq=refused, yahoo=yahoo)
        reports = recent_reporters(2, today=D)
        assert src.nasdaq_calls == [D]
        assert src.yahoo_calls == [(date(2026, 12, 14), D)]
        # Newest day first, exactly as the Nasdaq path orders them.
        assert [(r.symbol, r.report_date) for r in reports] == [
            ("WED", "2026-12-16"), ("TUE", "2026-12-15"), ("MON", "2026-12-14")]
        assert calendar_provenance()["by_day"] == {
            "2026-12-14": "yahoo", "2026-12-15": "yahoo", "2026-12-16": "yahoo"}

    def test_span_crosses_the_weekend_in_one_query(self, monkeypatch):
        # Monday 12-21 with a 2-session lookback reaches Thursday 12-17;
        # the weekend sits inside the span and is simply never asked for.
        src = Sources(monkeypatch, nasdaq=refused, yahoo=lambda f, l: [])
        recent_reporters(2, today=date(2026, 12, 21))
        assert src.yahoo_calls == [(date(2026, 12, 17), date(2026, 12, 21))]
        assert sorted(calendar_provenance()["by_day"]) == [
            "2026-12-17", "2026-12-18", "2026-12-21"]

    def test_nasdaq_failing_mid_scan_is_reported_as_mixed(self, monkeypatch):
        def flapping(day):
            if day == D:
                return [NASDAQ_ROW]
            raise requests.exceptions.ReadTimeout("Read timed out.")
        src = Sources(monkeypatch, nasdaq=flapping, yahoo=lambda f, l: [])
        recent_reporters(2, today=D)
        assert src.nasdaq_calls == [D, date(2026, 12, 15)]
        p = calendar_provenance()
        assert p["source"] == "mixed"
        assert p["by_day"] == {"2026-12-14": "yahoo", "2026-12-15": "yahoo",
                               "2026-12-16": "nasdaq"}

    def test_day_outside_the_declared_span_gets_its_own_query(self, monkeypatch):
        src = Sources(monkeypatch, nasdaq=refused, yahoo=lambda f, l: [])
        with calendar_span(date(2026, 12, 14), D):
            fetch_calendar_day(date(2026, 12, 9))
        assert src.yahoo_calls == [(date(2026, 12, 9), date(2026, 12, 9))]

    def test_span_does_not_outlive_its_block(self, monkeypatch):
        src = Sources(monkeypatch, nasdaq=refused, yahoo=lambda f, l: [])
        with calendar_span(date(2026, 12, 14), D):
            pass
        fetch_calendar_day(D)
        assert src.yahoo_calls == [(D, D)]


class FakeCalendars:
    """yfinance.Calendars as far as _yahoo_calendar_rows uses it."""

    total = 0
    calls: list[dict] = []
    drop_column: str | None = None

    def __init__(self, start=None, end=None, session=None):
        self.start, self.end = start, end

    def get_earnings_calendar(self, market_cap=None, filter_most_active=True,
                              start=None, end=None, limit=12, offset=0,
                              force=False):
        type(self).calls.append(dict(
            init=(self.start, self.end), start=start, end=end, limit=limit,
            offset=offset, filter_most_active=filter_most_active, force=force))
        n = max(0, min(limit, type(self).total - offset))
        if n == 0:
            # What yfinance returns past the end: empty, columns unrenamed.
            return pd.DataFrame(columns=["Symbol", "Company Name"])
        df = pd.DataFrame({
            "Symbol": [f"S{offset + i}" for i in range(n)],
            "Company": ["Co"] * n, "Marketcap": [1e9] * n,
            "Event Name": [None] * n,
            "Event Start Date": [utc(2026, 12, 16, 13)] * n,
            "Timing": ["TAS"] * n, "EPS Estimate": [1.0] * n,
            "Reported EPS": [1.1] * n, "Surprise(%)": [10.0] * n,
        }).set_index("Symbol")
        if type(self).drop_column:
            df = df.drop(columns=[type(self).drop_column])
        return df


@pytest.fixture
def fake_yf(monkeypatch):
    import yfinance
    FakeCalendars.total, FakeCalendars.calls, FakeCalendars.drop_column = 0, [], None
    monkeypatch.setattr(yfinance, "Calendars", FakeCalendars, raising=False)
    return FakeCalendars


class TestYahooPaging:
    def test_pages_until_a_short_page(self, fake_yf):
        fake_yf.total = 250
        rows = real_yahoo_rows(date(2026, 12, 14), D)
        assert len(rows) == 250
        assert [c["offset"] for c in fake_yf.calls] == [0, 100, 200]
        assert rows[0]["Symbol"] == "S0" and rows[-1]["Symbol"] == "S249"

    def test_window_is_the_et_days_with_an_exclusive_end(self, fake_yf):
        fake_yf.total = 1
        real_yahoo_rows(date(2026, 12, 14), D)
        call = fake_yf.calls[0]
        assert call["init"] == ("2026-12-14", "2026-12-17")
        assert (call["start"], call["end"]) == ("2026-12-14", "2026-12-17")

    def test_most_active_filter_is_always_off(self, fake_yf):
        # yfinance defaults it ON, which would quietly shrink the calendar
        # to a screener's most-active names.
        fake_yf.total = 150
        real_yahoo_rows(D, D)
        assert all(c["filter_most_active"] is False for c in fake_yf.calls)
        assert all(c["limit"] == 100 and c["force"] for c in fake_yf.calls)

    def test_exact_multiple_ends_on_the_empty_page(self, fake_yf):
        fake_yf.total = 200
        assert len(real_yahoo_rows(D, D)) == 200
        assert [c["offset"] for c in fake_yf.calls] == [0, 100, 200]

    def test_empty_window_is_an_empty_list(self, fake_yf):
        assert real_yahoo_rows(D, D) == []

    def test_changed_shape_is_an_error_not_a_quiet_day(self, fake_yf):
        fake_yf.total, fake_yf.drop_column = 5, "Reported EPS"
        with pytest.raises(CalendarUnavailable, match="Reported EPS"):
            real_yahoo_rows(D, D)

    def test_endless_calendar_is_refused_not_truncated(self, fake_yf, monkeypatch):
        monkeypatch.setattr(earnings, "YAHOO_MAX_PAGES", 3)
        fake_yf.total = 10_000
        with pytest.raises(CalendarUnavailable, match="truncated"):
            real_yahoo_rows(D, D)

    def test_old_yfinance_without_a_calendar_says_so(self, monkeypatch):
        import yfinance
        monkeypatch.delattr(yfinance, "Calendars", raising=False)
        with pytest.raises(CalendarUnavailable, match="no earnings calendar"):
            real_yahoo_rows(D, D)

    def test_paged_rows_parse_end_to_end(self, fake_yf):
        fake_yf.total = 101
        rows = real_yahoo_rows(D, D)
        reports = parse_yahoo_rows(rows, D, D)[D]
        assert len(reports) == 101
        assert all(r.source == "yahoo" and r.timing == "bmo" for r in reports)
        assert not any(math.isnan(r.eps_actual) for r in reports)


class TestScanStamp:
    def _scan(self, monkeypatch):
        from autoswing.data.prices import Reaction
        monkeypatch.setattr(candidates, "fetch_history",
                            lambda syms: {s: object() for s in syms})
        monkeypatch.setattr(
            candidates, "reaction_metrics",
            lambda sym, df, d, timing: Reaction(
                symbol=sym, reaction_date="2026-12-16", prior_close=100.0,
                gap_pct=6.0, move_pct=8.0, drift_since_pct=1.0,
                volume_ratio=4.0, adv_dollar_20d=50_000_000.0,
                last_close=108.0, days_since_reaction=1))
        return candidates.scan(
            {"min_avg_dollar_volume": 5_000_000, "min_price": 5.0},
            days_back=0, today=D)

    def test_nasdaq_scan_says_nasdaq(self, monkeypatch):
        Sources(monkeypatch)
        result = self._scan(monkeypatch)
        assert result["calendar_source"] == "nasdaq"
        assert result["calendar_days"] == {"2026-12-16": "nasdaq"}
        assert result["calendar_fallback_reason"] is None
        c = result["candidates"][0]
        assert (c["symbol"], c["calendar_source"], c["announced_at"]) == (
            "ABM", "nasdaq", None)

    def test_yahoo_scan_says_yahoo_and_why(self, monkeypatch):
        Sources(monkeypatch, nasdaq=refused)
        result = self._scan(monkeypatch)
        assert result["calendar_source"] == "yahoo"
        assert result["calendar_days"] == {"2026-12-16": "yahoo"}
        assert result["calendar_fallback_reason"].startswith("ReadTimeout")
        c = result["candidates"][0]
        assert c["calendar_source"] == "yahoo"
        assert c["announced_at"] == "2026-12-16T08:07:00-05:00"
        assert c["num_estimates"] is None
        assert "coverage_unknown" in c["quality_flags"]

    def test_scan_with_no_calendar_raises(self, monkeypatch):
        def down(first, last):
            raise RuntimeError("Too Many Requests")
        Sources(monkeypatch, nasdaq=refused, yahoo=down)
        with pytest.raises(CalendarUnavailable):
            self._scan(monkeypatch)


class TestBacktestStaysNasdaqOnly:
    def test_frozen_cache_never_takes_yahoo_rows(self, monkeypatch, tmp_path):
        # The backtest caches calendar days forever as the Nasdaq record.
        # A blocked Nasdaq must fail the fetch, not seed the cache from a
        # source that grades EPS on a different basis.
        from autoswing import backtest
        src = Sources(monkeypatch, nasdaq=refused)
        monkeypatch.setattr(backtest, "fetch_calendar_rows", src.nasdaq_rows)
        with pytest.raises(requests.exceptions.ReadTimeout):
            backtest.cached_calendar_day(D, tmp_path)
        assert src.yahoo_calls == []
        assert list(tmp_path.iterdir()) == []


class TestUpcomingAndForecastPaths:
    """The same fallback feeds scan-upcoming and forecast scoring. Both
    were dark with the scan from 2026-12-17."""

    def test_scan_upcoming_names_its_source_and_asks_yahoo_once(
            self, monkeypatch, tmp_path):
        from datetime import timedelta

        from autoswing.commands import research
        from autoswing.data import prices
        from autoswing.journal import Journal

        def a_reporter_every_day(first, last):
            return [
                yrow(symbol=f"U{i}", code="AMC", act=NAN, surprise=NAN,
                     start=pd.Timestamp(datetime(
                         d.year, d.month, d.day, 21, tzinfo=timezone.utc)))
                for i, d in enumerate(
                    first + timedelta(days=k)
                    for k in range((last - first).days + 1))
            ]
        src = Sources(monkeypatch, nasdaq=refused, yahoo=a_reporter_every_day)
        monkeypatch.setattr(prices, "fetch_history",
                            lambda symbols, period="1mo": {})
        today = date.today()
        out = research._scan_upcoming(6, Journal(tmp_path / "journal"))

        assert src.yahoo_calls == [(today, today + timedelta(days=6))]
        assert out["calendar_source"] == "yahoo"
        assert out["calendar_fallback_reason"].startswith("ReadTimeout")
        weekdays = [today + timedelta(days=k) for k in range(7)
                    if (today + timedelta(days=k)).weekday() < 5]
        assert out["count"] == len(weekdays) == 5
        assert {r["report_date"] for r in out["reporters"]} == {
            d.isoformat() for d in weekdays}
        assert all(r["calendar_source"] == "yahoo" and r["timing"] == "amc"
                   and r["num_estimates"] is None for r in out["reporters"])

    def test_scan_upcoming_on_nasdaq_says_nasdaq(self, monkeypatch, tmp_path):
        from autoswing.commands import research
        from autoswing.data import prices
        from autoswing.journal import Journal

        src = Sources(monkeypatch)
        monkeypatch.setattr(prices, "fetch_history",
                            lambda symbols, period="1mo": {})
        out = research._scan_upcoming(6, Journal(tmp_path / "journal"))
        assert out["calendar_source"] == "nasdaq"
        assert out["calendar_fallback_reason"] is None
        assert src.yahoo_calls == []
        assert all(r["calendar_source"] == "nasdaq" for r in out["reporters"])

    def test_forecast_scores_from_the_yahoo_row_when_nasdaq_is_refused(
            self, monkeypatch, tmp_path):
        import json
        from datetime import timedelta
        from types import SimpleNamespace

        from autoswing.commands import research
        from autoswing.data import prices
        from autoswing.journal import Journal

        rdate = date.today() - timedelta(days=3)
        forecast = {
            "id": f"TTC-{rdate.isoformat()}", "symbol": "TTC",
            "made_at": "2026-12-10T12:00:00+00:00",
            "report_date": rdate.isoformat(), "timing": "bmo",
            "tier": "quick", "eps_call": "beat", "reaction_call": None,
            "confidence": 0.6, "reasoning": "test", "eps_consensus": 0.98,
        }
        fpath, spath = tmp_path / "forecasts.jsonl", tmp_path / "scores.jsonl"
        fpath.write_text(json.dumps(forecast) + "\n")
        monkeypatch.setattr(research, "_forecast_paths", lambda: (fpath, spath))

        def released(first, last):
            return [yrow(start=pd.Timestamp(datetime(
                rdate.year, rdate.month, rdate.day, 13, 7, tzinfo=timezone.utc)))]
        src = Sources(monkeypatch, nasdaq=refused, yahoo=released)

        def not_needed(*a, **k):
            raise AssertionError("the calendar row already carried the print")
        monkeypatch.setattr(earnings, "reported_surprise", not_needed)
        monkeypatch.setattr(prices, "fetch_history",
                            lambda symbols, period="1mo": {"TTC": object()})
        monkeypatch.setattr(
            prices, "reaction_metrics",
            lambda symbol, df, rd, timing, now=None: SimpleNamespace(move_pct=4.2))

        out = research._forecast_score(Journal(tmp_path / "journal"))
        scores = [json.loads(line) for line in spath.read_text().splitlines()]
        assert out["scored"] == 1
        assert out["calendar_source"] == "yahoo"
        assert src.yahoo_calls == [(rdate, rdate)]
        assert scores[0]["eps_actual"] == "beat"
        assert scores[0]["eps_correct"] is True
        assert scores[0]["surprise_pct"] == 5.64
