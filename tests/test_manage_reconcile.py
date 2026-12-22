"""Regression: reconciliation must not trust a blank position feed.

Overnight (2026-07-14 ~03:45 UTC, the gateway's nightly restart window)
IB reported positions=[] for an account that demonstrably still held PENG:
cash was unchanged and both bracket exit legs were still working. Running
manage-positions in that state used to delete the position's metadata —
stops, time-box start, rationale — and journal it as closed.

A real close can never look like that: a bracket fill cancels the other
leg, so "position gone but exit orders live" means the snapshot is broken.
"""

import json

import pytest

from autoswing.commands.trading import _manage_positions
from autoswing.journal import Journal
from autoswing.manage import PositionMeta, load_meta, save_meta

STRAT = {"max_hold_days": 15, "exit_before_earnings_days": 2}

PENG_ORDERS = [
    {"order_id": 15, "symbol": "PENG", "action": "SELL", "type": "LMT",
     "quantity": 96.0, "limit_price": 86.6, "stop_price": 0.0,
     "status": "PreSubmitted"},
    {"order_id": 16, "symbol": "PENG", "action": "SELL", "type": "STP",
     "quantity": 96.0, "limit_price": 0.0, "stop_price": 71.0,
     "status": "PreSubmitted"},
]


class StubConfig:
    strategy = STRAT


class StubBroker:
    def __init__(self, journal, positions, open_orders):
        self.journal = journal
        self.config = StubConfig()
        self._snapshot = {"positions": positions, "open_orders": open_orders}
        self.closed = []

    def get_positions(self):
        return self._snapshot

    def close_position(self, symbol):
        self.closed.append(symbol)
        return {"closed": symbol}


@pytest.fixture(autouse=True)
def _no_exdiv_network(monkeypatch):
    # next_ex_dividend_date hits yfinance; tests stay hermetic.
    import autoswing.data.earnings as earnings
    monkeypatch.setattr(earnings, "next_ex_dividend_date", lambda sym: "none")


@pytest.fixture(autouse=True)
def _in_session(monkeypatch):
    # Since 2026-12-22 `--enforce` holds an exit back while the market is
    # closed, so without a pinned clock these tests would depend on when the
    # suite runs. Worse, the "never enforces" tests would pass out of hours
    # for the wrong reason. Pin a plain Wednesday at 15:30 ET, the preclose
    # window. Out-of-session behaviour lives in test_exit_session_guard.py.
    from datetime import datetime

    import autoswing.commands.trading as trading
    from autoswing.calendar import ET
    monkeypatch.setattr(trading, "_exit_clock",
                        lambda: datetime(2026, 7, 15, 15, 30, tzinfo=ET))


@pytest.fixture
def meta_path(tmp_path):
    path = tmp_path / "positions.json"
    save_meta(path, {
        "PENG": PositionMeta(
            symbol="PENG", placed_date="2026-07-10", entry_limit=76.2,
            stop_loss=71.0, take_profit=86.6, rationale="test",
        )
    })
    return path


@pytest.fixture
def journal(tmp_path):
    return Journal(tmp_path / "journal")


def _events(journal):
    files = list(journal.dir.glob("*.jsonl"))
    lines = [l for f in files for l in f.read_text().splitlines()]
    return [json.loads(l)["event"] for l in lines]


class TestBlankSnapshotGuard:
    def test_blackout_keeps_meta(self, journal, meta_path):
        broker = StubBroker(journal, positions=[], open_orders=PENG_ORDERS)
        result = _manage_positions(broker, enforce=False, meta_path=meta_path)

        kept = load_meta(meta_path)
        assert "PENG" in kept
        assert kept["PENG"].stop_loss == 71.0
        assert "manage.position_closed" not in _events(journal)
        assert "manage.snapshot_suspect" in _events(journal)
        assert result["positions"][0]["action"] == "hold"

    def test_blackout_never_enforces_close(self, journal, meta_path):
        broker = StubBroker(journal, positions=[], open_orders=PENG_ORDERS)
        _manage_positions(broker, enforce=True, meta_path=meta_path)
        assert broker.closed == []
        assert "PENG" in load_meta(meta_path)

    def test_real_close_still_reconciled(self, journal, meta_path):
        # Position gone AND no working orders: a genuine close (bracket
        # fill cancels the sibling leg) — metadata must still be dropped.
        broker = StubBroker(journal, positions=[], open_orders=[])
        _manage_positions(broker, enforce=False, meta_path=meta_path)
        assert load_meta(meta_path) == {}
        assert "manage.position_closed" in _events(journal)

    def test_pending_entry_labeled_not_suspect(self, journal, meta_path):
        # DELL 2026-09-03..09-09: a resting bracket (working BUY entry +
        # exit legs, no fill) is not a broken snapshot — it must render as
        # a pending entry, keep its metadata, and never be enforced.
        orders = [
            {"order_id": 14, "symbol": "PENG", "action": "BUY", "type": "LMT",
             "quantity": 96.0, "limit_price": 76.2, "stop_price": 0.0,
             "status": "PreSubmitted"},
        ] + PENG_ORDERS
        broker = StubBroker(journal, positions=[], open_orders=orders)
        result = _manage_positions(broker, enforce=False, meta_path=meta_path)

        assert "manage.pending_entry" in _events(journal)
        assert "manage.snapshot_suspect" not in _events(journal)
        assert "manage.position_closed" not in _events(journal)
        assert "PENG" in load_meta(meta_path)
        (entry,) = result["positions"]
        assert entry["action"] == "hold"
        assert "pending entry" in entry["detail"]

    def test_pending_entry_never_enforced(self, journal, meta_path):
        orders = [
            {"order_id": 14, "symbol": "PENG", "action": "BUY", "type": "LMT",
             "quantity": 96.0, "limit_price": 76.2, "stop_price": 0.0,
             "status": "PreSubmitted"},
        ] + PENG_ORDERS
        broker = StubBroker(journal, positions=[], open_orders=orders)
        _manage_positions(broker, enforce=True, meta_path=meta_path)
        assert broker.closed == []
        assert "PENG" in load_meta(meta_path)

    def test_unexpected_short_flagged_not_held(self, journal, meta_path):
        # 2026-07-14: the blanked book's orphaned stop (order 16) sold 96
        # PENG into a flat account, leaving a naked short. The old code
        # matched it to the stale long metadata and reported
        # "hold, day 2 of 15" — on an unprotected short.
        broker = StubBroker(
            journal,
            positions=[{"symbol": "PENG", "quantity": -96.0, "avg_cost": 70.90}],
            open_orders=[],
        )
        result = _manage_positions(broker, enforce=False, meta_path=meta_path)

        (entry,) = result["positions"]
        assert entry["action"] == "unexpected_short"
        assert "manage.position_mismatch" in _events(journal)
        # Metadata is evidence for the human reconciliation — keep it.
        assert "PENG" in load_meta(meta_path)

    def test_unexpected_short_never_auto_traded(self, journal, meta_path):
        broker = StubBroker(
            journal,
            positions=[{"symbol": "PENG", "quantity": -96.0, "avg_cost": 70.90}],
            open_orders=[],
        )
        _manage_positions(broker, enforce=True, meta_path=meta_path)
        assert broker.closed == []

    def test_untracked_short_not_adopted(self, journal, tmp_path):
        empty_meta = tmp_path / "positions.json"
        broker = StubBroker(
            journal,
            positions=[{"symbol": "PENG", "quantity": -96.0, "avg_cost": 70.90}],
            open_orders=[],
        )
        result = _manage_positions(broker, enforce=False, meta_path=empty_meta)

        assert result["adopted_untracked"] == []
        assert load_meta(empty_meta) == {}
        assert "manage.position_mismatch" in _events(journal)
        assert result["positions"][0]["action"] == "unexpected_short"

    def test_enforce_multiple_exits_no_iteration_crash(
        self, journal, tmp_path, monkeypatch
    ):
        # 2026-07-21: `del meta[sym]` inside `for sym, m in meta.items()`
        # raised "dictionary changed size during iteration". A single exit
        # slipped through (crash after the delete); a multi-exit day would
        # abort after the first close, leaving later positions un-enforced
        # or their brackets canceled with no replacement (orphan-stop risk).
        import autoswing.data.earnings as earnings
        monkeypatch.setattr(earnings, "next_earnings_date", lambda sym: "unknown")
        path = tmp_path / "positions.json"
        save_meta(path, {
            "AAA": PositionMeta("AAA", "2026-07-10", 10.0, 9.0, 12.0, "t"),
            "BBB": PositionMeta("BBB", "2026-07-10", 20.0, 18.0, 24.0, "t"),
        })
        broker = StubBroker(
            journal,
            positions=[
                {"symbol": "AAA", "quantity": 10.0, "avg_cost": 10.0},
                {"symbol": "BBB", "quantity": 5.0, "avg_cost": 20.0},
            ],
            open_orders=[],
        )
        result = _manage_positions(broker, enforce=True, meta_path=path)
        assert sorted(broker.closed) == ["AAA", "BBB"]
        assert load_meta(path) == {}
        assert all(e["enforced"] for e in result["positions"])

    def test_held_position_unaffected(self, journal, meta_path, monkeypatch):
        import autoswing.data.earnings as earnings
        monkeypatch.setattr(earnings, "next_earnings_date",
                            lambda sym: "2026-10-13")
        broker = StubBroker(
            journal,
            positions=[{"symbol": "PENG", "quantity": 96.0, "avg_cost": 76.21}],
            open_orders=PENG_ORDERS,
        )
        result = _manage_positions(broker, enforce=False, meta_path=meta_path)
        assert "PENG" in load_meta(meta_path)
        assert "manage.snapshot_suspect" not in _events(journal)
        assert result["positions"][0]["symbol"] == "PENG"


class TestPerPositionMarks:
    """2026-09-02 preclose: the brain could only judge drift book-level
    because no report carried per-position marks. manage-positions now
    passes them through from the broker snapshot when available."""

    def test_marks_reported_when_snapshot_carries_them(
        self, journal, meta_path, monkeypatch
    ):
        import autoswing.data.earnings as earnings
        monkeypatch.setattr(earnings, "next_earnings_date",
                            lambda sym: "2026-10-13")
        broker = StubBroker(
            journal,
            positions=[{"symbol": "PENG", "quantity": 96.0, "avg_cost": 76.21,
                        "market_price": 80.02, "unrealized_pnl": 365.76}],
            open_orders=PENG_ORDERS,
        )
        result = _manage_positions(broker, enforce=False, meta_path=meta_path)
        entry = result["positions"][0]
        assert entry["mark"] == 80.02
        assert entry["unrealized_pnl"] == 365.76
        assert entry["unrealized_pct"] == round(
            100.0 * (80.02 - 76.21) / 76.21, 2)

    def test_marks_none_when_feed_lacks_them(
        self, journal, meta_path, monkeypatch
    ):
        # A stale portfolio feed must degrade to None marks, never break
        # management or masquerade as a zero-P&L position.
        import autoswing.data.earnings as earnings
        monkeypatch.setattr(earnings, "next_earnings_date",
                            lambda sym: "2026-10-13")
        broker = StubBroker(
            journal,
            positions=[{"symbol": "PENG", "quantity": 96.0, "avg_cost": 76.21}],
            open_orders=PENG_ORDERS,
        )
        result = _manage_positions(broker, enforce=False, meta_path=meta_path)
        entry = result["positions"][0]
        assert entry["mark"] is None
        assert entry["unrealized_pnl"] is None
        assert entry["unrealized_pct"] is None


class TestBracketLegHealth:
    """2026-09-11: HPE's take-profit limit (57.80) sat PreSubmitted and
    unfilled all session with the stock above 60 — the leg was stuck at the
    broker, the sibling stop presumably dead too, and every review row
    still rendered a healthy 'hold'. A mark beyond a live exit level while
    the position remains open is impossible for a working bracket; it must
    flag loudly (and never trade — order surgery is the owner's call)."""

    def _broker(self, journal, mark):
        return StubBroker(
            journal,
            positions=[{"symbol": "PENG", "quantity": 96.0, "avg_cost": 76.21,
                        "market_price": mark, "unrealized_pnl": 0.0}],
            open_orders=PENG_ORDERS,
        )

    @pytest.fixture(autouse=True)
    def _earnings(self, monkeypatch):
        import autoswing.data.earnings as earnings
        monkeypatch.setattr(earnings, "next_earnings_date",
                            lambda sym: "2026-10-13")

    @pytest.fixture
    def meta_path(self, tmp_path):
        # Fresh position (inside the time-box) so the review action is a
        # plain hold and the alert is isolated from timebox/earnings exits.
        from datetime import date
        path = tmp_path / "positions.json"
        save_meta(path, {
            "PENG": PositionMeta(
                symbol="PENG", placed_date=date.today().isoformat(),
                entry_limit=76.2, stop_loss=71.0, take_profit=86.6,
                rationale="test",
            )
        })
        return path

    def test_mark_beyond_take_profit_flags(self, journal, meta_path):
        # take_profit 86.6, mark 90 — a marketable sell limit that did not
        # fill; the exit path is broken.
        result = _manage_positions(
            self._broker(journal, 90.0), enforce=False, meta_path=meta_path)
        entry = result["positions"][0]
        assert entry["bracket_alert"] is not None
        assert "take-profit" in entry["bracket_alert"]
        assert entry["action"] == "hold"  # flag, never act
        assert "manage.bracket_alert" in _events(journal)

    def test_mark_below_stop_flags(self, journal, meta_path):
        # stop 71.0, mark 68 — the stop never fired; unprotected position.
        result = _manage_positions(
            self._broker(journal, 68.0), enforce=False, meta_path=meta_path)
        entry = result["positions"][0]
        assert entry["bracket_alert"] is not None
        assert "stop" in entry["bracket_alert"]
        assert "manage.bracket_alert" in _events(journal)

    def test_closed_session_alert_says_cannot_execute(
        self, journal, meta_path, monkeypatch
    ):
        # PENG 2026-10-14: an after-hours break below the stop fired the
        # alert all night as "stop likely dead" when a stop cannot execute
        # outside regular hours at all. Closed-session alerts must still
        # fire (an in-session cross discovered after close IS the HPE
        # failure) but say the leg cannot execute right now.
        import autoswing.calendar as cal
        monkeypatch.setattr(
            cal, "is_market_open",
            lambda now: (False, "after close (session ended 16:00 ET)"))
        result = _manage_positions(
            self._broker(journal, 68.0), enforce=False, meta_path=meta_path)
        alert = result["positions"][0]["bracket_alert"]
        assert alert is not None  # never suppressed, only qualified
        assert "cannot execute" in alert
        assert "manage.bracket_alert" in _events(journal)

    def test_open_session_alert_unqualified(
        self, journal, meta_path, monkeypatch
    ):
        import autoswing.calendar as cal
        monkeypatch.setattr(
            cal, "is_market_open",
            lambda now: (True, "regular session (closes 16:00 ET)"))
        result = _manage_positions(
            self._broker(journal, 68.0), enforce=False, meta_path=meta_path)
        alert = result["positions"][0]["bracket_alert"]
        assert alert is not None
        assert "cannot execute" not in alert

    def test_calendar_failure_still_alerts(
        self, journal, meta_path, monkeypatch
    ):
        # Past calendar coverage is_market_open raises; the session note is
        # cosmetic and must never take the safety alert down with it.
        import autoswing.calendar as cal

        def boom(now):
            raise cal.CalendarExpired("coverage exceeded")
        monkeypatch.setattr(cal, "is_market_open", boom)
        result = _manage_positions(
            self._broker(journal, 68.0), enforce=False, meta_path=meta_path)
        assert result["positions"][0]["bracket_alert"] is not None
        assert "manage.bracket_alert" in _events(journal)

    def test_mark_inside_bracket_no_alert(self, journal, meta_path):
        result = _manage_positions(
            self._broker(journal, 80.0), enforce=False, meta_path=meta_path)
        assert result["positions"][0]["bracket_alert"] is None
        assert "manage.bracket_alert" not in _events(journal)

    def test_exact_touch_within_margin_no_alert(self, journal, meta_path):
        # Trading exactly at the limit does not guarantee a fill (queue
        # priority); an exact touch must not flap the alert.
        result = _manage_positions(
            self._broker(journal, 86.6), enforce=False, meta_path=meta_path)
        assert result["positions"][0]["bracket_alert"] is None

    def test_missing_mark_no_alert(self, journal, meta_path):
        broker = StubBroker(
            journal,
            positions=[{"symbol": "PENG", "quantity": 96.0, "avg_cost": 76.21}],
            open_orders=PENG_ORDERS,
        )
        result = _manage_positions(broker, enforce=False, meta_path=meta_path)
        assert result["positions"][0]["bracket_alert"] is None

    def test_adopted_zero_levels_no_alert(self, journal, tmp_path):
        # Adopted positions carry stop/target 0.0 — "no level" must never
        # read as "level breached".
        empty_meta = tmp_path / "positions.json"
        broker = StubBroker(
            journal,
            positions=[{"symbol": "PENG", "quantity": 96.0, "avg_cost": 76.21,
                        "market_price": 80.0, "unrealized_pnl": 0.0}],
            open_orders=[],
        )
        result = _manage_positions(broker, enforce=False, meta_path=empty_meta)
        assert result["positions"][0]["bracket_alert"] is None
        assert "manage.bracket_alert" not in _events(journal)


class TestExDividendSurfacing:
    """2026-09-08: HTHT's $0.87/ADS ex-div gap at the open mechanically
    traded through its unadjusted $44.40 stop. The stop itself is placed by
    the brain, so the fix here is visibility: every managed position's
    review row must carry the next declared ex-dividend date."""

    def test_exdiv_date_reported_per_position(
        self, journal, meta_path, monkeypatch
    ):
        import autoswing.data.earnings as earnings
        monkeypatch.setattr(earnings, "next_earnings_date",
                            lambda sym: "2026-10-13")
        monkeypatch.setattr(earnings, "next_ex_dividend_date",
                            lambda sym: "2026-09-10")
        broker = StubBroker(
            journal,
            positions=[{"symbol": "PENG", "quantity": 96.0, "avg_cost": 76.21}],
            open_orders=PENG_ORDERS,
        )
        result = _manage_positions(broker, enforce=False, meta_path=meta_path)
        assert result["positions"][0]["next_ex_dividend"] == "2026-09-10"

    def test_lookup_failure_reads_unknown_not_none(
        self, journal, meta_path, monkeypatch
    ):
        # 'unknown' (lookup failed) and 'none' (nothing declared) must stay
        # distinguishable — conflating them is the renders-as-benign family.
        import autoswing.data.earnings as earnings
        monkeypatch.setattr(earnings, "next_earnings_date",
                            lambda sym: "2026-10-13")
        monkeypatch.setattr(earnings, "next_ex_dividend_date",
                            lambda sym: "unknown")
        broker = StubBroker(
            journal,
            positions=[{"symbol": "PENG", "quantity": 96.0, "avg_cost": 76.21}],
            open_orders=PENG_ORDERS,
        )
        result = _manage_positions(broker, enforce=False, meta_path=meta_path)
        assert result["positions"][0]["next_ex_dividend"] == "unknown"
