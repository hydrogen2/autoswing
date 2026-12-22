"""`manage-positions --enforce` must never send an exit into a closed market.

Found 2026-12-22, two sessions ahead of it mattering. HQY (entered 12-03)
reaches its 15-session time-box on Thursday 2026-12-24, an early close: the
market shuts at 13:00 ET and the preclose window, which carries the enforce
pass, fires at 15:30 ET. The command had no idea whether the market was open.
It would have cancelled HQY's stop and target, deleted its row from
positions.json and sent a market sell that could not fill. Best case IB
holds the order for Monday's open. Worst case it refuses it, and the
position sits open with no stop and no record. The path had never run: the
one earlier early close (2026-11-27) had no exit due.

Two changes, both tested here:
  - the guard: out of session the pass closes nothing, leaves the bracket
    and the row alone, and reports the exit as deferred;
  - the schedule: on an early close the brain runs the pass at midday
    (12:30 ET), told by a session line that scripts/brain_run.sh injects.
    (The script itself is tested in test_brain_run_script.py.)
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

import autoswing.calendar as cal
import autoswing.commands.trading as trading
import autoswing.data.earnings as earnings
from autoswing.calendar import (
    ET, EXIT_CUTOFF_SECONDS, exit_window, session_fact, session_info,
)
from autoswing.commands.trading import _manage_positions
from autoswing.journal import Journal
from autoswing.lessons import extract_closed_trades
from autoswing.manage import PositionMeta, load_meta, save_meta

ROOT = Path(__file__).resolve().parents[1]
STRAT = {"max_hold_days": 15, "exit_before_earnings_days": 2}


def et(stamp: str) -> datetime:
    fmt = "%Y-%m-%d %H:%M:%S" if stamp.count(":") == 2 else "%Y-%m-%d %H:%M"
    return datetime.strptime(stamp, fmt).replace(tzinfo=ET)


# Named moments. Christmas Eve 2026 is the early close that started this.
REGULAR_PRECLOSE = "2026-12-22 15:30"     # Tuesday, ordinary session
HALF_DAY_MIDDAY = "2026-12-24 12:30"      # 30 minutes before the 13:00 bell
HALF_DAY_PRECLOSE = "2026-12-24 15:30"    # 2.5 hours after it
HOLIDAY_PRECLOSE = "2026-12-25 15:30"     # Christmas Day, a Friday
NEXT_SESSION_PRECLOSE = "2026-12-28 15:30"
PAST_COVERAGE_PRECLOSE = "2028-01-03 15:30"   # a Monday the table does not know


# ---------------------------------------------------------------- the calendar

class TestSessionFacts:
    def test_ordinary_session(self):
        s = session_info(et(REGULAR_PRECLOSE))
        assert s["market_open"] is True
        assert s["trading_day"] is True
        assert s["early_close"] is False
        assert s["hours_et"] == "09:30-16:00"
        assert s["calendar"] == "ok"
        assert (s["date"], s["weekday"]) == ("2026-12-22", "Tuesday")

    def test_half_day_before_the_bell(self):
        s = session_info(et(HALF_DAY_MIDDAY))
        assert s["market_open"] is True
        assert s["early_close"] is True
        assert s["hours_et"] == "09:30-13:00"

    def test_half_day_after_the_bell(self):
        s = session_info(et(HALF_DAY_PRECLOSE))
        assert s["market_open"] is False
        assert s["early_close"] is True      # still a fact about the day
        assert "EARLY CLOSE" in s["detail"]

    def test_holiday(self):
        s = session_info(et(HOLIDAY_PRECLOSE))
        assert s["market_open"] is False
        assert s["trading_day"] is False
        assert s["early_close"] is False
        assert s["hours_et"] is None
        assert "holiday" in s["detail"]

    def test_weekend(self):
        s = session_info(et("2026-12-26 12:00"))
        assert s["market_open"] is False and s["trading_day"] is False

    def test_before_the_open(self):
        s = session_info(et("2026-12-22 08:00"))
        assert s["market_open"] is False and s["trading_day"] is True
        assert "pre-open" in s["detail"]

    def test_other_time_zones_are_converted(self):
        from datetime import timezone
        utc = datetime(2026, 12, 24, 17, 30, tzinfo=timezone.utc)  # 12:30 ET
        assert session_info(utc)["market_open"] is True
        utc = datetime(2026, 12, 24, 20, 30, tzinfo=timezone.utc)  # 15:30 ET
        assert session_info(utc)["market_open"] is False

    def test_past_coverage_falls_back_to_the_clock(self):
        # The gate fails closed past the table. An exit must not: a weekday
        # in regular hours counts as open, and the answer says how it knows.
        s = session_info(et(PAST_COVERAGE_PRECLOSE))
        assert s["market_open"] is True
        assert s["calendar"].startswith("unavailable (CalendarExpired)")
        assert s["early_close"] is None          # unknown, not "no"
        assert session_info(et("2028-01-03 17:00"))["market_open"] is False
        assert session_info(et("2028-01-08 12:00"))["market_open"] is False

    def test_never_raises_on_a_broken_table(self, monkeypatch):
        def boom(now):
            raise ValueError("table corrupt")
        monkeypatch.setattr(cal, "is_market_open", boom)
        s = session_info(et(REGULAR_PRECLOSE))
        assert s["market_open"] is True
        assert "ValueError" in s["calendar"]


class TestExitWindow:
    @pytest.mark.parametrize("stamp", [REGULAR_PRECLOSE, HALF_DAY_MIDDAY,
                                       "2026-12-22 09:30", "2026-12-22 10:00"])
    def test_open_in_session(self, stamp):
        ok, _, _ = exit_window(et(stamp))
        assert ok is True

    @pytest.mark.parametrize("stamp, expect", [
        (HALF_DAY_PRECLOSE, "EARLY CLOSE"),
        (HOLIDAY_PRECLOSE, "holiday"),
        ("2026-12-26 12:00", "weekend"),
        ("2026-12-22 08:00", "pre-open"),
        ("2026-12-22 16:00", "after close"),
        ("2026-12-24 13:00", "EARLY CLOSE"),
    ])
    def test_shut_out_of_session(self, stamp, expect):
        ok, why, _ = exit_window(et(stamp))
        assert ok is False
        assert why.startswith("market is closed") and expect in why

    def test_the_last_two_minutes_are_too_late(self):
        assert EXIT_CUTOFF_SECONDS == 120
        assert exit_window(et("2026-12-22 15:57:59"))[0] is True
        assert exit_window(et("2026-12-22 15:58:00"))[0] is True   # exactly 120s
        ok, why, info = exit_window(et("2026-12-22 15:58:01"))
        assert ok is False and "16:00 ET close" in why
        assert info["market_open"] is True       # open, but too late to send

    def test_the_cutoff_follows_the_early_close(self):
        assert exit_window(et("2026-12-24 12:57:59"))[0] is True
        ok, why, _ = exit_window(et("2026-12-24 12:58:01"))
        assert ok is False and "13:00 ET close" in why

    def test_past_coverage_exits_still_run_in_hours(self):
        assert exit_window(et(PAST_COVERAGE_PRECLOSE))[0] is True
        assert exit_window(et("2028-01-03 17:00"))[0] is False
        assert exit_window(et("2028-01-03 15:59"))[0] is False   # cutoff too


class TestSessionFact:
    """The line scripts/brain_run.sh injects into every window."""

    def test_ordinary_day(self):
        assert session_fact(et("2026-12-22 08:00")) == \
            "regular session, 09:30-16:00 ET"

    @pytest.mark.parametrize("stamp", ["2026-12-24 08:00", HALF_DAY_MIDDAY,
                                       HALF_DAY_PRECLOSE])
    def test_half_day_says_so_in_every_window(self, stamp):
        fact = session_fact(et(stamp))
        assert fact.startswith("EARLY CLOSE")
        assert "09:30-13:00" in fact and "13:00 ET" in fact

    def test_the_next_half_day_too(self):
        assert session_fact(et("2027-11-26 12:30")).startswith("EARLY CLOSE")

    def test_holiday(self):
        fact = session_fact(et(HOLIDAY_PRECLOSE))
        assert fact.startswith("MARKET CLOSED")
        assert "Friday 2026-12-25" in fact and "market holiday" in fact

    def test_weekend(self):
        assert "weekend" in session_fact(et("2026-12-26 12:00"))

    def test_unknown_is_said_not_guessed(self):
        fact = session_fact(et(PAST_COVERAGE_PRECLOSE))
        assert fact.startswith("UNKNOWN")
        assert "regular session" not in fact and "EARLY CLOSE" not in fact

    def test_one_line(self):
        for stamp in (REGULAR_PRECLOSE, HALF_DAY_MIDDAY, HOLIDAY_PRECLOSE,
                      PAST_COVERAGE_PRECLOSE):
            assert "\n" not in session_fact(et(stamp))


# ------------------------------------------------------------------ the guard

LEGS = [
    {"order_id": 601, "symbol": "HQY", "action": "SELL", "type": "LMT",
     "quantity": 51.0, "limit_price": 108.0, "stop_price": 0.0,
     "status": "PreSubmitted"},
    {"order_id": 602, "symbol": "HQY", "action": "SELL", "type": "STP",
     "quantity": 51.0, "limit_price": 0.0, "stop_price": 92.0,
     "status": "PreSubmitted"},
]


class StubConfig:
    strategy = STRAT


class StubBroker:
    """Records every close it is asked for. A close here stands for the real
    thing: cancel the stop and the target, then sell at market."""

    def __init__(self, journal, positions, open_orders):
        self.journal = journal
        self.config = StubConfig()
        self._snapshot = {"positions": positions, "open_orders": open_orders}
        self.closed = []

    def get_positions(self):
        return self._snapshot

    def close_position(self, symbol):
        self.closed.append(symbol)
        result = {"symbol": symbol, "cancelled_order_ids": [601, 602],
                  "closing_order": {"order_id": 700, "action": "SELL"}}
        self.journal.record("broker.close_position", result=result)
        return result


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    monkeypatch.setattr(earnings, "next_ex_dividend_date", lambda sym: "none")
    # "none" = verified no print ahead, so only the time-box can fire.
    monkeypatch.setattr(earnings, "next_earnings_date", lambda sym: "none")


@pytest.fixture
def journal(tmp_path):
    return Journal(tmp_path / "journal")


def at(monkeypatch, *stamps):
    """Pin the exit clock. Several stamps are read in turn, the last one
    repeating, to walk the clock across a bell during one pass."""
    seq = [et(s) for s in stamps]
    seen = []

    def clock():
        now = seq[min(len(seen), len(seq) - 1)]
        seen.append(now)
        return now
    monkeypatch.setattr(trading, "_exit_clock", clock)
    return seen


def book(tmp_path, *symbols, placed="2026-07-10"):
    """Positions opened long ago: past the 15-session time-box on any date."""
    path = tmp_path / "positions.json"
    save_meta(path, {
        s: PositionMeta(symbol=s, placed_date=placed, entry_limit=100.0,
                        stop_loss=92.0, take_profit=108.0, rationale="test")
        for s in symbols})
    return path


def broker_for(journal, *symbols, orders=LEGS):
    return StubBroker(
        journal,
        positions=[{"symbol": s, "quantity": 51.0, "avg_cost": 100.0,
                    "market_price": 101.0, "unrealized_pnl": 51.0}
                   for s in symbols],
        open_orders=orders)


def events(journal):
    rows = [json.loads(l) for f in sorted(journal.dir.glob("*.jsonl"))
            for l in f.read_text().splitlines()]
    return [r["event"] for r in rows], rows


class TestHalfDay:
    def test_preclose_after_the_early_bell_closes_nothing(
            self, journal, tmp_path, monkeypatch):
        at(monkeypatch, HALF_DAY_PRECLOSE)
        path = book(tmp_path, "HQY")
        before = load_meta(path)["HQY"]
        broker = broker_for(journal, "HQY")

        result = _manage_positions(broker, enforce=True, meta_path=path)

        assert broker.closed == []                      # no cancel, no sell
        assert load_meta(path)["HQY"] == before         # row untouched
        row = result["positions"][0]
        assert row["action"] == "exit_timebox"          # still due, and shown
        assert row["enforced"] is False
        assert "close_result" not in row
        assert "EARLY CLOSE" in row["exit_deferred"]
        assert "no order sent" in row["exit_deferred"]
        assert result["deferred_exits"] == ["HQY"]
        assert result["session"]["early_close"] is True
        assert result["session"]["market_open"] is False
        names, rows = events(journal)
        assert "broker.close_position" not in names
        deferral = next(r for r in rows if r["event"] == "manage.exit_deferred")
        assert deferral["symbol"] == "HQY"
        assert deferral["action"] == "exit_timebox"
        assert "EARLY CLOSE" in deferral["reason"]

    def test_midday_before_the_bell_closes_it(
            self, journal, tmp_path, monkeypatch):
        at(monkeypatch, HALF_DAY_MIDDAY)
        path = book(tmp_path, "HQY")
        broker = broker_for(journal, "HQY")

        result = _manage_positions(broker, enforce=True, meta_path=path)

        assert broker.closed == ["HQY"]
        assert load_meta(path) == {}
        row = result["positions"][0]
        assert row["enforced"] is True and row["exit_deferred"] is None
        assert result["deferred_exits"] == []
        assert result["session"]["early_close"] is True
        assert "manage.exit_deferred" not in events(journal)[0]

    def test_a_deferred_exit_runs_at_the_next_session(
            self, journal, tmp_path, monkeypatch):
        path = book(tmp_path, "HQY")
        broker = broker_for(journal, "HQY")
        at(monkeypatch, HALF_DAY_PRECLOSE)
        _manage_positions(broker, enforce=True, meta_path=path)
        assert broker.closed == [] and "HQY" in load_meta(path)

        at(monkeypatch, NEXT_SESSION_PRECLOSE)
        result = _manage_positions(broker, enforce=True, meta_path=path)
        assert broker.closed == ["HQY"]
        assert load_meta(path) == {}
        assert result["positions"][0]["enforced"] is True

    def test_report_mode_shows_the_half_day_and_changes_nothing(
            self, journal, tmp_path, monkeypatch):
        # What the midday window reads before it decides to enforce.
        at(monkeypatch, HALF_DAY_MIDDAY)
        path = book(tmp_path, "HQY")
        broker = broker_for(journal, "HQY")
        result = _manage_positions(broker, enforce=False, meta_path=path)
        assert broker.closed == [] and "HQY" in load_meta(path)
        assert result["session"]["early_close"] is True
        assert result["session"]["hours_et"] == "09:30-13:00"
        assert result["positions"][0]["action"] == "exit_timebox"


class TestOutOfSession:
    @pytest.mark.parametrize("stamp, expect", [
        (HOLIDAY_PRECLOSE, "holiday"),
        ("2026-12-22 08:00", "pre-open"),
        ("2026-12-22 16:05", "after close"),
        ("2026-12-26 12:00", "weekend"),
    ])
    def test_every_closed_state_defers(
            self, journal, tmp_path, monkeypatch, stamp, expect):
        at(monkeypatch, stamp)
        path = book(tmp_path, "HQY")
        broker = broker_for(journal, "HQY")
        result = _manage_positions(broker, enforce=True, meta_path=path)
        assert broker.closed == []
        assert "HQY" in load_meta(path)
        assert expect in result["positions"][0]["exit_deferred"]

    def test_the_earnings_exit_defers_too(self, journal, tmp_path, monkeypatch):
        monkeypatch.setattr(earnings, "next_earnings_date",
                            lambda sym: "unknown")
        at(monkeypatch, HALF_DAY_PRECLOSE)
        from datetime import date
        path = book(tmp_path, "HQY", placed=date.today().isoformat())
        broker = broker_for(journal, "HQY")
        result = _manage_positions(broker, enforce=True, meta_path=path)
        assert broker.closed == []
        row = result["positions"][0]
        assert row["action"] == "exit_earnings" and row["exit_deferred"]

    def test_report_mode_defers_nothing(self, journal, tmp_path, monkeypatch):
        # Nothing was attempted, so nothing was deferred. The row still shows
        # the exit as due.
        at(monkeypatch, HALF_DAY_PRECLOSE)
        path = book(tmp_path, "HQY")
        broker = broker_for(journal, "HQY")
        result = _manage_positions(broker, enforce=False, meta_path=path)
        row = result["positions"][0]
        assert row["action"] == "exit_timebox"
        assert row["exit_deferred"] is None
        assert result["deferred_exits"] == []
        assert "manage.exit_deferred" not in events(journal)[0]

    def test_only_due_rows_are_marked(self, journal, tmp_path, monkeypatch):
        from datetime import date
        at(monkeypatch, HALF_DAY_PRECLOSE)
        path = tmp_path / "positions.json"
        save_meta(path, {
            "OLD": PositionMeta("OLD", "2026-07-10", 100.0, 92.0, 108.0, "t"),
            "NEW": PositionMeta("NEW", date.today().isoformat(),
                                100.0, 92.0, 108.0, "t"),
        })
        broker = broker_for(journal, "OLD", "NEW", orders=[])
        result = _manage_positions(broker, enforce=True, meta_path=path)
        rows = {r["symbol"]: r for r in result["positions"]}
        assert rows["OLD"]["exit_deferred"] and rows["NEW"]["action"] == "hold"
        assert rows["NEW"]["exit_deferred"] is None
        assert result["deferred_exits"] == ["OLD"]
        assert set(load_meta(path)) == {"OLD", "NEW"}


class TestInSession:
    def test_an_ordinary_preclose_still_closes(
            self, journal, tmp_path, monkeypatch):
        at(monkeypatch, REGULAR_PRECLOSE)
        path = book(tmp_path, "AAA", "BBB")
        broker = broker_for(journal, "AAA", "BBB", orders=[])
        result = _manage_positions(broker, enforce=True, meta_path=path)
        assert sorted(broker.closed) == ["AAA", "BBB"]
        assert load_meta(path) == {}
        assert result["deferred_exits"] == []
        assert result["session"]["early_close"] is False

    def test_the_bell_ringing_mid_pass_stops_the_rest(
            self, journal, tmp_path, monkeypatch):
        # One clock read for the pass, then one per exit. The first exit goes
        # out with three minutes left, the second would go out with ninety
        # seconds left and is held.
        seen = at(monkeypatch, "2026-12-24 12:56:30", "2026-12-24 12:57:00",
                  "2026-12-24 12:58:30")
        path = book(tmp_path, "AAA", "BBB")
        broker = broker_for(journal, "AAA", "BBB", orders=[])
        result = _manage_positions(broker, enforce=True, meta_path=path)
        assert broker.closed == ["AAA"]
        assert set(load_meta(path)) == {"BBB"}
        assert result["deferred_exits"] == ["BBB"]
        assert "13:00 ET close" in result["positions"][1]["exit_deferred"]
        assert len(seen) == 3

    def test_the_last_two_minutes_hold_the_exit(
            self, journal, tmp_path, monkeypatch):
        at(monkeypatch, "2026-12-22 15:58:30")
        path = book(tmp_path, "HQY")
        broker = broker_for(journal, "HQY")
        result = _manage_positions(broker, enforce=True, meta_path=path)
        assert broker.closed == []
        assert "16:00 ET close" in result["positions"][0]["exit_deferred"]


class TestCalendarTrouble:
    """The guard holds an exit only when it KNOWS the market is closed."""

    def test_an_expired_table_does_not_stop_exits_in_hours(
            self, journal, tmp_path, monkeypatch):
        at(monkeypatch, PAST_COVERAGE_PRECLOSE)
        path = book(tmp_path, "HQY")
        broker = broker_for(journal, "HQY")
        result = _manage_positions(broker, enforce=True, meta_path=path)
        assert broker.closed == ["HQY"]
        assert result["session"]["calendar"].startswith("unavailable")

    def test_an_expired_table_still_defers_at_night(
            self, journal, tmp_path, monkeypatch):
        at(monkeypatch, "2028-01-03 17:00")
        path = book(tmp_path, "HQY")
        broker = broker_for(journal, "HQY")
        _manage_positions(broker, enforce=True, meta_path=path)
        assert broker.closed == []

    def test_an_unreadable_session_lets_the_exit_through(
            self, journal, tmp_path, monkeypatch):
        def boom(now=None):
            raise RuntimeError("calendar module broken")
        monkeypatch.setattr(cal, "exit_window", boom)
        at(monkeypatch, HALF_DAY_PRECLOSE)
        path = book(tmp_path, "HQY")
        broker = broker_for(journal, "HQY")
        result = _manage_positions(broker, enforce=True, meta_path=path)
        assert broker.closed == ["HQY"]
        assert result["session"]["market_open"] is None
        assert "RuntimeError" in result["session"]["detail"]


class TestClosedTradeCount:
    """The 100-trade gate counts closes from `manage.review` rows. A deferred
    exit must not read as a closed trade."""

    def _entered(self, journal):
        journal.record("gate.decision", dry_run=False,
                       decision={"approved": True},
                       proposal={"symbol": "HQY", "entry_limit": 100.0,
                                 "stop_loss": 92.0, "take_profit": 108.0,
                                 "rationale": "clean beat",
                                 "strategy": "pead-v1"})
        journal.record("broker.place_bracket_order", result={
            "symbol": "HQY",
            "orders": [{"role": "entry", "status": "Filled"}]})

    def test_deferred_is_not_closed_and_the_later_close_is(
            self, journal, tmp_path, monkeypatch):
        self._entered(journal)
        path = book(tmp_path, "HQY")
        broker = broker_for(journal, "HQY")

        at(monkeypatch, HALF_DAY_PRECLOSE)
        _manage_positions(broker, enforce=True, meta_path=path)
        assert extract_closed_trades(journal.dir) == []

        at(monkeypatch, NEXT_SESSION_PRECLOSE)
        _manage_positions(broker, enforce=True, meta_path=path)
        closed = extract_closed_trades(journal.dir)
        assert [(t.symbol, t.exit_kind) for t in closed] == [("HQY", "timebox")]


# ----------------------------------------------------------------- the prompts

def _section(text: str, start: str, end: str) -> str:
    return text.split(start, 1)[1].split(end, 1)[0]


class TestPlaybook:
    """The schedule half lives in the brain's playbook. Pin the rule so an
    edit elsewhere in that file cannot drop it silently."""

    @pytest.fixture
    def brain(self):
        return (ROOT / "prompts" / "brain.md").read_text()

    def test_midday_runs_the_exit_pass_on_an_early_close(self, brain):
        midday = _section(brain, "### midday", "### preclose")
        assert "EARLY CLOSE" in midday
        assert "manage-positions --enforce" in midday
        assert "13:00 ET" in midday

    def test_preclose_knows_what_a_deferred_exit_is(self, brain):
        preclose = _section(brain, "### preclose", "## Tone of the journal")
        assert "exit_deferred" in preclose
        assert "flatten-all" in preclose      # named, as the thing not to do

    def test_the_session_line_is_explained(self, brain):
        windows = _section(brain, "## Run windows", "### premarket")
        for word in ("TODAY'S SESSION", "EARLY CLOSE", "MARKET CLOSED",
                     "UNKNOWN"):
            assert word in windows

    def test_the_manager_can_read_a_deferral(self):
        manager = (ROOT / "prompts" / "manager.md").read_text()
        assert "manage.exit_deferred" in manager
