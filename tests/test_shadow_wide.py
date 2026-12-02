"""Wide-PEAD shadow ledger: capacity rules must inform, not block; the
measurement series must be standardized and fully separate from the v2 book."""

import json
from argparse import Namespace
from types import SimpleNamespace

import pandas as pd
import pytest

from autoswing.commands.shadow import _alpha, _shadow_mark, _shadow_paths, _shadow_propose
from autoswing.journal import Journal
from autoswing.risk_gate import AccountState, OpenOrderInfo, PositionInfo
from autoswing.shadow import CAPACITY_RULES, WIDE_NOTIONAL, load_book

RISK_CFG = {
    "equity_baseline": 50000,
    "risk_per_trade_pct": 1.0,
    "max_position_pct": 10.0,
    "max_open_positions": 10,
    "max_gross_exposure_pct": 100.0,
    "daily_loss_halt_pct": 3.0,
    "max_drawdown_kill_pct": 15.0,
    "max_core_overlap_positions": 1,
    "min_avg_dollar_volume": 5_000_000,
    "min_price": 5.0,
    "earnings_blackout_days": 5,
    "allow_short": False,
    "allow_outside_rth": True,  # tests run at arbitrary wall-clock times
    "pdt_min_equity": 25000,
    "core_holdings": ["NVDA", "MSFT"],
}


class FakeBroker:
    """Just enough broker for _shadow_propose: config, journal, account
    snapshot, and a static quote."""

    def __init__(self, tmp_path, account_state):
        self.config = SimpleNamespace(risk=dict(RISK_CFG))
        self.journal = Journal(tmp_path / "journal")
        self._account_state = account_state

    def account_state(self):
        return self._account_state

    def get_quote(self, symbol):
        return {"last": 100.0, "close": 99.5}


def full_account():
    """An account with zero spare capacity: 10 positions, ~98% gross
    exposure, XOM already held. Every capacity rule that can fail, fails."""
    positions = [
        PositionInfo(symbol=s, quantity=10, notional=4900.0)
        for s in ["XOM", "ABT", "TRV", "MMM", "MEDP", "AGYS",
                  "EME", "TILE", "VCTR", "NVDA"]
    ]
    return AccountState(
        net_liquidation=1_000_000.0,
        positions=positions,
        open_orders=[OpenOrderInfo(symbol="CAT", is_entry=True, notional=4900.0)],
    )


def empty_account():
    return AccountState(net_liquidation=1_000_000.0, positions=[], open_orders=[])


def submit(tmp_path, monkeypatch, account, wide, **overrides):
    monkeypatch.setattr("autoswing.config.PROJECT_ROOT", tmp_path)
    payload = dict(
        symbol="XOM", action="BUY", quantity=40,
        entry_limit=100.0, stop_loss=97.0, take_profit=112.0,
        rationale="test", next_earnings_date="none",
        avg_dollar_volume=50_000_000.0,
    )
    payload.update(overrides)
    p = tmp_path / "proposal.json"
    p.write_text(json.dumps(payload))
    broker = FakeBroker(tmp_path, account)
    return _shadow_propose(broker, Namespace(proposal=str(p), wide=wide))


def shadow_proposals(tmp_path):
    rows = []
    for f in sorted((tmp_path / "journal").glob("*.jsonl")):
        rows += [json.loads(line) for line in f.read_text().splitlines()]
    return [r for r in rows if r["event"] == "shadow.proposal"]


def yahoo(price=101.3, status="fresh", age=25, market_open=True, reason=None):
    return lambda symbol: {
        "source": "yahoo", "basis": "last_trade", "price": price,
        "as_of": "2026-11-12T15:04:35+00:00", "age_seconds": age,
        "status": status, "market_open": market_open,
        "session": "regular session (closes 16:00 ET)", "reason": reason}


BOTH_BOOKS = pytest.mark.parametrize("wide", [True, False], ids=["wide", "v2"])


class TestVirtualEntryPrice:
    """From 2026-11-12 both shadow books fill at the fresh price, because the
    broker quote (FakeBroker: last 100.0) is ~15 minutes old and a virtual
    fill there can be one no real order could have had. Wide from the first
    row of its extras sample; v2 by the owner's ruling the same day."""

    @BOTH_BOOKS
    def test_fills_at_the_fresh_price(self, tmp_path, monkeypatch, wide):
        monkeypatch.setattr("autoswing.data.fresh.fresh_price", yahoo(101.3))
        r = submit(tmp_path, monkeypatch, empty_account(), wide=wide)
        assert r["entry_price"] == 101.3 and r["entry_price_source"] == "fresh"
        book = load_book(_shadow_paths(wide=wide)[0])
        assert book["XOM"].entry_price == 101.3
        assert load_book(_shadow_paths(wide=not wide)[0]) == {}

    @BOTH_BOOKS
    def test_both_prices_and_ages_are_journaled(self, tmp_path, monkeypatch, wide):
        monkeypatch.setattr("autoswing.data.fresh.fresh_price", yahoo(101.3))
        submit(tmp_path, monkeypatch, empty_account(), wide=wide)
        (ev,) = shadow_proposals(tmp_path)
        res = ev["result"]
        assert res["wide"] is wide
        assert res["entry_price"] == 101.3 and res["entry_price_source"] == "fresh"
        assert res["entry_pricing"]["ib_last"] == 100.0
        assert res["entry_pricing"]["fresh"]["age_seconds"] == 25
        assert res["entry_pricing"]["fresh_vs_ib_last_pct"] == 1.3

    @BOTH_BOOKS
    def test_full_gate_decision_is_journaled(self, tmp_path, monkeypatch, wide):
        # 2026-12-02: the gate's per-rule verdict existed only on stdout, so
        # a correct "7 open" printed seconds after a target fill was flagged
        # as a counter bug and could only be cleared from fill timestamps.
        # The journaled shadow.proposal must carry the same decision.
        submit(tmp_path, monkeypatch, empty_account(), wide=wide)
        (ev,) = shadow_proposals(tmp_path)
        decision = ev["result"]["decision"]
        rules = {r["rule"]: r for r in decision["rules"]}
        assert "max_open_positions" in rules
        assert "detail" in rules["max_open_positions"]
        assert "max_gross_exposure" in rules

    @BOTH_BOOKS
    def test_no_fresh_price_falls_back_and_says_so(self, tmp_path, monkeypatch, wide):
        # conftest keeps Yahoo offline: the old chain applies, labelled.
        r = submit(tmp_path, monkeypatch, empty_account(), wide=wide)
        assert r["entry_price"] == 100.0 and r["entry_price_source"] == "ib_last"
        assert r["entry_pricing"]["fresh"]["status"] == "unavailable"
        (ev,) = shadow_proposals(tmp_path)
        assert ev["result"]["entry_price_source"] == "ib_last"
        assert ev["result"]["entry_pricing"]["fresh"]["status"] == "unavailable"

    @BOTH_BOOKS
    def test_stale_print_is_not_a_fill_price(self, tmp_path, monkeypatch, wide):
        monkeypatch.setattr("autoswing.data.fresh.fresh_price",
                            yahoo(101.3, status="stale", age=900, reason="old"))
        r = submit(tmp_path, monkeypatch, empty_account(), wide=wide)
        assert r["entry_price"] == 100.0 and r["entry_price_source"] == "ib_last"
        assert r["entry_pricing"]["fresh"]["status"] == "stale"

    @BOTH_BOOKS
    def test_implausible_fresh_price_is_not_a_fill_price(self, tmp_path, monkeypatch, wide):
        monkeypatch.setattr("autoswing.data.fresh.fresh_price", yahoo(130.0))
        r = submit(tmp_path, monkeypatch, empty_account(), wide=wide)
        assert r["entry_price"] == 100.0 and r["entry_price_source"] == "ib_last"
        assert r["entry_pricing"]["reference_basis"] == "conflict"

    @BOTH_BOOKS
    def test_market_closed_keeps_the_broker_quote(self, tmp_path, monkeypatch, wide):
        # Off-hours the last Yahoo print is old by construction: calm label,
        # same fill as before the change.
        monkeypatch.setattr("autoswing.data.fresh.fresh_price", yahoo(
            101.3, status="stale", age=50000, market_open=False,
            reason="market closed"))
        r = submit(tmp_path, monkeypatch, empty_account(), wide=wide)
        assert r["entry_price"] == 100.0 and r["entry_price_source"] == "ib_last"
        assert r["entry_pricing"]["reference_basis"] == "market_closed"

    @BOTH_BOOKS
    def test_empty_broker_quote_and_no_fresh_price_uses_the_limit(self, tmp_path, monkeypatch, wide):
        monkeypatch.setattr(FakeBroker, "get_quote",
                            lambda self, symbol: {"last": None, "close": None})
        r = submit(tmp_path, monkeypatch, empty_account(), wide=wide)
        assert r["entry_price"] == 100.0 and r["entry_price_source"] == "entry_limit"

    @BOTH_BOOKS
    def test_ib_no_data_sentinel_is_never_a_fill_price(self, tmp_path, monkeypatch, wide):
        # Outside the session IB answers last=-1.0, which is truthy.
        monkeypatch.setattr(FakeBroker, "get_quote",
                            lambda self, symbol: {"last": -1.0, "close": 99.5})
        r = submit(tmp_path, monkeypatch, empty_account(), wide=wide)
        assert r["entry_price"] == 99.5 and r["entry_price_source"] == "ib_close"

    @BOTH_BOOKS
    def test_seat_blackout_still_fills_at_the_fresh_price(self, tmp_path, monkeypatch, wide):
        monkeypatch.setattr(FakeBroker, "get_quote",
                            lambda self, symbol: {"last": None, "close": None})
        monkeypatch.setattr("autoswing.data.fresh.fresh_price", yahoo(101.3))
        r = submit(tmp_path, monkeypatch, empty_account(), wide=wide)
        assert r["entry_price"] == 101.3 and r["entry_price_source"] == "fresh"

    @BOTH_BOOKS
    def test_rejected_proposal_prices_nothing(self, tmp_path, monkeypatch, wide):
        def forbidden(symbol):
            raise AssertionError("no quote for a rejected proposal")
        monkeypatch.setattr("autoswing.data.fresh.fresh_price", forbidden)
        r = submit(tmp_path, monkeypatch, empty_account(), wide=wide,
                   next_earnings_date="unknown")
        assert not r["approved"] and r["entry_price"] is None
        assert r["entry_price_source"] is None and "entry_pricing" not in r


class TestWideCapacityBypass:
    def test_capacity_exhaustion_does_not_block_wide(self, tmp_path, monkeypatch):
        r = submit(tmp_path, monkeypatch, full_account(), wide=True)
        assert r["approved"] and r["opened_virtual"]
        # every capacity failure is preserved as data
        assert set(r["capacity_failures_informational"]) >= {
            "max_open_positions", "max_gross_exposure", "duplicate_position",
        }

    def test_v2_also_bypasses_portfolio_caps(self, tmp_path, monkeypatch):
        # Changed 2026-08-31: a virtual book must not record entries only on
        # days the LIVE book had room (v2 rejected TENB/NEO on 08-28 purely
        # because live was 10/10). Portfolio rules are now informational for
        # v2 as well as wide.
        r = submit(tmp_path, monkeypatch, full_account(), wide=False)
        assert r["approved"] and r["opened_virtual"]
        assert set(r["capacity_failures_informational"]) >= {
            "max_open_positions", "max_gross_exposure", "duplicate_position"}

    def test_v2_still_blocks_on_per_position_sizing(self, tmp_path, monkeypatch):
        # Per-position rules do NOT depend on the live book, so they carry no
        # bias and stay in force for v2 — a promoted strategy would still
        # have to size within them. 999 sh @ $100 = $99.9k vs a $5k cap.
        r = submit(tmp_path, monkeypatch, empty_account(), wide=False,
                   quantity=999)
        assert not r["approved"] and not r["opened_virtual"]

    def test_wide_waives_per_position_sizing_too(self, tmp_path, monkeypatch):
        # wide overwrites quantity with a standardized notional, which makes
        # per-position checks meaningless there.
        r = submit(tmp_path, monkeypatch, empty_account(), wide=True,
                   quantity=999)
        assert r["approved"] and r["opened_virtual"]

    def test_rule_split_is_exactly_as_intended(self):
        from autoswing.shadow import (
            CAPACITY_RULES, PORTFOLIO_RULES, POSITION_RULES, waived_rules,
        )
        assert PORTFOLIO_RULES == {
            "daily_loss_halt", "max_open_positions", "max_gross_exposure",
            "duplicate_position", "core_overlap", "pdt_guard"}
        assert POSITION_RULES == {"risk_per_trade", "max_position_size"}
        assert CAPACITY_RULES == PORTFOLIO_RULES | POSITION_RULES
        assert waived_rules(wide=False) == PORTFOLIO_RULES
        assert waived_rules(wide=True) == CAPACITY_RULES

    def test_strategy_rules_still_block_wide(self, tmp_path, monkeypatch):
        # earnings_blackout "unknown" is a strategy-definition rejection
        r = submit(tmp_path, monkeypatch, full_account(), wide=True,
                   next_earnings_date="unknown")
        assert not r["approved"] and not r["opened_virtual"]

    def test_liquidity_still_blocks_wide(self, tmp_path, monkeypatch):
        r = submit(tmp_path, monkeypatch, full_account(), wide=True,
                   avg_dollar_volume=100_000.0)
        assert not r["approved"]

    def test_capacity_rules_set_is_exactly_the_account_rules(self):
        # market_hours / earnings_blackout / liquidity / bracket_structure /
        # min_price / short_selling / kill_switch must never be waivable.
        assert CAPACITY_RULES == {
            "daily_loss_halt", "risk_per_trade", "max_position_size",
            "max_open_positions", "max_gross_exposure", "duplicate_position",
            "core_overlap", "pdt_guard",
        }


class TestWideStandardization:
    def test_quantity_standardized_to_wide_notional(self, tmp_path, monkeypatch):
        r = submit(tmp_path, monkeypatch, full_account(), wide=True,
                   quantity=999)  # brain-provided size must be ignored
        book = load_book(tmp_path / "state" / "shadow" / "wide_positions.json")
        assert book["XOM"].quantity == int(WIDE_NOTIONAL // 100.0)
        assert r["approved"]

    def test_expensive_stock_gets_at_least_one_share(self, tmp_path, monkeypatch):
        submit(tmp_path, monkeypatch, empty_account(), wide=True,
               entry_limit=6000.0, stop_loss=5820.0, take_profit=6400.0)
        book = load_book(tmp_path / "state" / "shadow" / "wide_positions.json")
        assert book["XOM"].quantity == 1

    def test_default_strategy_tag(self, tmp_path, monkeypatch):
        submit(tmp_path, monkeypatch, empty_account(), wide=True)
        book = load_book(tmp_path / "state" / "shadow" / "wide_positions.json")
        assert book["XOM"].strategy == "pead-wide"


class TestBookSeparation:
    def test_paths_are_distinct(self):
        assert _shadow_paths(wide=True) != _shadow_paths(wide=False)

    def test_wide_never_touches_v2_book(self, tmp_path, monkeypatch):
        submit(tmp_path, monkeypatch, empty_account(), wide=True)
        assert not (tmp_path / "state" / "shadow" / "positions.json").exists()
        assert (tmp_path / "state" / "shadow" / "wide_positions.json").exists()

    def test_v2_never_touches_wide_book(self, tmp_path, monkeypatch):
        r = submit(tmp_path, monkeypatch, empty_account(), wide=False)
        assert r["approved"], r["decision"]
        assert (tmp_path / "state" / "shadow" / "positions.json").exists()
        assert not (tmp_path / "state" / "shadow" / "wide_positions.json").exists()


class TestMarkBothBooks:
    def test_mark_closes_positions_in_both_books(self, tmp_path, monkeypatch):
        monkeypatch.setattr("autoswing.config.PROJECT_ROOT", tmp_path)
        # one open position in each book, both destined for a stop
        submit(tmp_path, monkeypatch, empty_account(), wide=False)
        submit(tmp_path, monkeypatch, empty_account(), wide=True,
               symbol="CVX")

        idx = pd.DatetimeIndex([pd.Timestamp.today().normalize()])
        crash = pd.DataFrame(
            [{"Open": 100, "High": 101, "Low": 90, "Close": 91,
              "Volume": 1_000_000}], index=idx)
        monkeypatch.setattr("autoswing.data.prices.fetch_history",
                            lambda syms, period: {s: crash for s in syms})

        config = SimpleNamespace(strategy={"max_hold_days": 15})
        journal = Journal(tmp_path / "journal")
        out = _shadow_mark(config, journal)
        assert [e["symbol"] for e in out["v2"]["closed_today"]] == ["XOM"]
        assert [e["symbol"] for e in out["wide"]["closed_today"]] == ["CVX"]
        assert (tmp_path / "state" / "shadow" / "wide_ledger.jsonl").exists()
        assert (tmp_path / "state" / "shadow" / "ledger.jsonl").exists()

    def test_mark_with_both_books_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr("autoswing.config.PROJECT_ROOT", tmp_path)
        out = _shadow_mark(SimpleNamespace(strategy={}), Journal(tmp_path / "j"))
        assert out == {"v2": {"open": 0, "closed_today": []},
                       "wide": {"open": 0, "closed_today": []}}


class TestAlpha:
    def bench(self):
        idx = pd.DatetimeIndex(["2026-08-03", "2026-08-04", "2026-08-05", "2026-08-06"])
        return pd.DataFrame({"Close": [500.0, 505.0, 510.0, 520.0]}, index=idx)

    def test_alpha_is_trade_minus_benchmark_over_hold(self):
        # trade +10% from 08-03 to 08-05; VOO +2% over the same span
        ev = {"opened": "2026-08-03", "closed": "2026-08-05",
              "entry_price": 100.0, "exit_price": 110.0}
        assert _alpha(ev, self.bench()) == pytest.approx(8.0)

    def test_missing_benchmark_is_none_not_zero(self):
        ev = {"opened": "2026-08-03", "closed": "2026-08-05",
              "entry_price": 100.0, "exit_price": 110.0}
        assert _alpha(ev, None) is None

    def test_mark_stamps_alpha_on_close(self, tmp_path, monkeypatch):
        monkeypatch.setattr("autoswing.config.PROJECT_ROOT", tmp_path)
        submit(tmp_path, monkeypatch, empty_account(), wide=True)
        today = pd.Timestamp.today().normalize()
        crash = pd.DataFrame([{"Open": 100, "High": 101, "Low": 90, "Close": 91,
                               "Volume": 1_000_000}], index=pd.DatetimeIndex([today]))
        bench = pd.DataFrame({"Close": [500.0]}, index=pd.DatetimeIndex([today]))
        monkeypatch.setattr("autoswing.data.prices.fetch_history",
                            lambda syms, period: {**{s: crash for s in syms if s != "VOO"},
                                                  "VOO": bench})
        out = _shadow_mark(SimpleNamespace(strategy={"max_hold_days": 15}),
                           Journal(tmp_path / "journal"))
        [ev] = out["wide"]["closed_today"]
        # stopped at 97 from entry 100 = -3%; VOO flat same day -> alpha -3
        assert ev["alpha_pct"] == pytest.approx(-3.0)
