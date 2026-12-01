"""Tests for deterministic position management."""

from datetime import date

from autoswing.manage import (
    SESSION_COUNT_FROM,
    PositionMeta,
    evaluate_position,
    load_meta,
    save_meta,
    trading_days_between,
)

STRAT = {"max_hold_days": 15, "exit_before_earnings_days": 2}
TODAY = date(2026, 7, 9)  # Thursday


class TestTradingDays:
    def test_same_day_zero(self):
        assert trading_days_between(TODAY, TODAY) == 0

    def test_weekend_skipped(self):
        # Fri 2026-07-10 -> Mon 2026-07-13 = 1 trading day
        assert trading_days_between(date(2026, 7, 10), date(2026, 7, 13)) == 1

    def test_full_week(self):
        assert trading_days_between(date(2026, 7, 6), date(2026, 7, 13)) == 5


class TestSessionCount:
    """Owner's ruling 2026-12-01: sessions, not weekdays, for anything that
    starts on or after SESSION_COUNT_FROM; earlier starts are untouched."""

    def test_cutover_date(self):
        assert SESSION_COUNT_FROM == date(2026, 12, 1)

    def test_before_cutover_holiday_still_counts(self):
        # ELAN: entered 2026-11-10, reached 15 on 2026-12-01 with Thanksgiving
        # (11-26) counted. That row must reproduce.
        assert trading_days_between(date(2026, 11, 10), date(2026, 12, 1)) == 15
        assert trading_days_between(date(2026, 11, 10), date(2026, 11, 30)) == 14

    def test_after_cutover_holiday_does_not_count(self):
        # Mon 12-21 -> Mon 12-28: Tue, Wed, Thu, [Fri 12-25 closed], Mon.
        assert trading_days_between(date(2026, 12, 21), date(2026, 12, 28)) == 4

    def test_early_close_day_is_a_session(self):
        # 2026-12-24 closes at 13:00 ET; it is still a session.
        assert trading_days_between(date(2026, 12, 23), date(2026, 12, 24)) == 1

    def test_holiday_itself_adds_nothing(self):
        assert trading_days_between(date(2026, 12, 24), date(2026, 12, 25)) == 0

    def test_two_holidays_in_one_hold(self):
        # Opened Thu 2026-12-10. Weekdays reach 15 on 12-31; sessions reach
        # 14 that day (12-25 out) and 15 on Mon 2027-01-04 (01-01 out too).
        start = date(2026, 12, 10)
        assert trading_days_between(start, date(2026, 12, 31)) == 14
        assert trading_days_between(start, date(2027, 1, 1)) == 14
        assert trading_days_between(start, date(2027, 1, 4)) == 15

    def test_boundary_is_the_start_date_not_today(self):
        # Same end date, starts one day apart across the switch.
        end = date(2026, 12, 25)
        assert trading_days_between(date(2026, 11, 30), end) == 19   # weekdays
        assert trading_days_between(date(2026, 12, 1), end) == 17    # 18 less 12-25

    def test_weekends_never_count(self):
        # Fri 12-04 -> Mon 12-07
        assert trading_days_between(date(2026, 12, 4), date(2026, 12, 7)) == 1

    def test_past_calendar_coverage_counts_the_weekday_and_does_not_raise(self):
        # The exit rule must keep running when the calendar table has
        # expired: any 14 consecutive days hold exactly 10 weekdays, and past
        # coverage every one of them counts.
        from datetime import timedelta

        from autoswing.calendar import COVERAGE_THROUGH
        start = COVERAGE_THROUGH + timedelta(days=1)
        assert trading_days_between(start, start + timedelta(days=14)) == 10

    def test_hold_that_straddles_the_end_of_coverage(self):
        # Mon 2027-12-27 -> Tue 2028-01-04: Tue-Fri are known sessions, the
        # Monday and Tuesday after are weekdays (and real sessions: New
        # Year's Day 2028 falls on a Saturday and is not observed).
        assert trading_days_between(date(2027, 12, 27), date(2028, 1, 4)) == 6

    def test_no_holiday_means_both_counts_agree(self):
        # 2026-12-01 -> 2026-12-18: no closure in between.
        d0, d1 = date(2026, 12, 1), date(2026, 12, 18)
        weekdays = sum(1 for i in range(1, (d1 - d0).days + 1)
                       if date.fromordinal(d0.toordinal() + i).weekday() < 5)
        assert trading_days_between(d0, d1) == weekdays == 13


class TestTimeboxAcrossHolidays:
    FAR = "2027-03-15"   # earnings far away: only the time-box can fire

    def test_new_position_gets_fifteen_real_sessions(self):
        action, detail = evaluate_position(
            "XOM", "2026-12-10", self.FAR, STRAT, today=date(2026, 12, 31))
        assert action == "hold"
        assert "held 14d of 15" in detail
        action, detail = evaluate_position(
            "XOM", "2026-12-10", self.FAR, STRAT, today=date(2027, 1, 4))
        assert action == "exit_timebox"
        assert "held 15 trading days" in detail

    def test_position_opened_before_the_switch_exits_on_the_old_count(self):
        # ELAN on the day of the ruling: still exits, exactly as flagged.
        action, _ = evaluate_position(
            "ELAN", "2026-11-10", "2027-02-23", STRAT, today=date(2026, 11, 30))
        assert action == "hold"
        action, detail = evaluate_position(
            "ELAN", "2026-11-10", "2027-02-23", STRAT, today=date(2026, 12, 1))
        assert action == "exit_timebox"
        assert "held 15 trading days" in detail


class TestEvaluatePosition:
    def test_healthy_hold(self):
        action, _ = evaluate_position(
            "XOM", "2026-07-06", "2026-10-30", STRAT, today=TODAY
        )
        assert action == "hold"

    def test_timebox_exit(self):
        action, detail = evaluate_position(
            "XOM", "2026-06-15", "2026-10-30", STRAT, today=TODAY
        )
        assert action == "exit_timebox"

    def test_earnings_buffer_exit(self):
        action, _ = evaluate_position(
            "XOM", "2026-07-06", "2026-07-10", STRAT, today=TODAY
        )
        assert action == "exit_earnings"

    def test_earnings_today_exit(self):
        action, _ = evaluate_position(
            "XOM", "2026-07-06", "2026-07-09", STRAT, today=TODAY
        )
        assert action == "exit_earnings"

    def test_same_day_reaction_entry_holds(self):
        # 2026-07-21 MMM regression: entered on the post-print reaction, so
        # placed_date == next_earnings == today. The print is behind us; a
        # stale feed pinning next_earnings to today must NOT force an exit.
        action, detail = evaluate_position(
            "MMM", "2026-07-09", "2026-07-09", STRAT, today=TODAY
        )
        assert action == "hold", detail

    def test_past_earnings_date_holds(self):
        # Stale feed still shows a now-past print date; it is behind us, so
        # no upcoming gap exposure — hold, don't exit.
        action, detail = evaluate_position(
            "MMM", "2026-07-06", "2026-07-07", STRAT, today=TODAY
        )
        assert action == "hold", detail

    def test_unknown_earnings_forces_exit(self):
        action, detail = evaluate_position(
            "XOM", "2026-07-06", "unknown", STRAT, today=TODAY
        )
        assert action == "exit_earnings"
        assert "unverifiable" in detail

    def test_verified_none_holds(self):
        action, _ = evaluate_position(
            "XOM", "2026-07-06", "none", STRAT, today=TODAY
        )
        assert action == "hold"

    def test_garbage_earnings_date_forces_exit(self):
        action, _ = evaluate_position(
            "XOM", "2026-07-06", "next month", STRAT, today=TODAY
        )
        assert action == "exit_earnings"

    def test_timebox_beats_earnings_check(self):
        # Both apply; time-box fires first, order is deterministic.
        action, _ = evaluate_position(
            "XOM", "2026-06-01", "unknown", STRAT, today=TODAY
        )
        assert action == "exit_timebox"


class TestMetaRoundtrip:
    def test_save_load(self, tmp_path):
        path = tmp_path / "positions.json"
        meta = {
            "XOM": PositionMeta(
                symbol="XOM", placed_date="2026-07-06", entry_limit=100.0,
                stop_loss=97.0, take_profit=112.0, rationale="test",
            )
        }
        save_meta(path, meta)
        loaded = load_meta(path)
        assert loaded["XOM"].placed_date == "2026-07-06"
        assert loaded["XOM"].stop_loss == 97.0

    def test_missing_file_empty(self, tmp_path):
        assert load_meta(tmp_path / "nope.json") == {}
