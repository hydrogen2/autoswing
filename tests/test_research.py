"""Research instrument tests: counterfactual exit engine and skip scoring."""

import json
from datetime import date

import pandas as pd

from autoswing.research import (
    LiveTrade,
    compare_exit_rules,
    extract_live_trades,
    score_skips,
    simulate_exit,
    validate_skip,
)


def make_df(rows, start="2026-08-10"):
    idx = pd.bdate_range(start, periods=len(rows))
    return pd.DataFrame(
        [{"Open": o, "High": h, "Low": l, "Close": c, "Volume": 1_000_000}
         for o, h, l, c in rows], index=idx,
    )


def trade(**kw):
    base = dict(symbol="T", entry_date="2026-08-10", entry=100.0,
                stop=95.0, target=110.0, quantity=48)
    base.update(kw)
    return LiveTrade(**base)


BASELINE = {"name": "b", "target_r": 2.0, "timebox_days": 15}
TRAIL = {"name": "t", "target_r": None, "timebox_days": 15, "trail_r": 1.0}


class TestSimulateExit:
    def test_target_hit_baseline(self):
        # risk = 5, 2R target = 110
        df = make_df([(100, 104, 98, 103), (103, 111, 102, 109)])
        r = simulate_exit(trade(), df, BASELINE)
        assert r["reason"] == "target" and r["exit_price"] == 110.0
        assert r["r_multiple"] == 2.0

    def test_stop_first_on_ambiguous_bar(self):
        # Day 2 touches both levels: intraday order is unknowable, so the
        # stop is assumed first. (Not the entry day -- see the tests below.)
        df = make_df([(100, 103, 99, 102), (102, 112, 94, 105)])
        r = simulate_exit(trade(), df, BASELINE)
        assert r["reason"] == "stop"

    def test_entry_day_intraday_touch_is_not_a_stop(self):
        """ASO 09-09 / FPS 09-15: the day's low predated the mid-session
        entry, the close held, and the real trades went on to hit target.
        Replaying them as -1R entry-day stops was a false loss."""
        df = make_df([(100, 104, 94, 103), (103, 111, 102, 109)])
        r = simulate_exit(trade(), df, BASELINE)
        assert r["reason"] == "target" and r["r_multiple"] == 2.0

    def test_entry_day_close_through_the_stop_does_fill(self):
        df = make_df([(100, 101, 93, 94)])
        r = simulate_exit(trade(), df, BASELINE)
        assert r["reason"] == "stop" and r["exit_date"] == "2026-08-10"

    def test_entry_day_close_through_the_target_does_fill(self):
        df = make_df([(100, 112, 99, 111)])
        r = simulate_exit(trade(), df, BASELINE)
        assert r["reason"] == "target"

    def test_entry_at_open_uses_the_whole_first_bar(self):
        """A replayed entry AT the open really does see the full bar."""
        df = make_df([(100, 104, 94, 103), (103, 111, 102, 109)])
        r = simulate_exit(trade(), df, BASELINE, entry_at_open=True)
        assert r["reason"] == "stop" and r["exit_date"] == "2026-08-10"

    def test_trailing_stop_locks_in_gains(self):
        # Run to 108 (trail: 108-5=103), then dip to 102 -> stopped at 103.
        df = make_df([(100, 105, 99, 104), (104, 109, 103, 108),
                      (108, 108.5, 101, 102)])
        r = simulate_exit(trade(), df, TRAIL)
        assert r["reason"] == "stop"
        assert r["exit_price"] == 103.0
        assert r["pnl"] > 0  # trailing converted a would-be giveback into profit

    def test_trailing_never_loosens(self):
        # Falling market: trail stays at original stop.
        df = make_df([(100, 101, 96, 97), (97, 98, 94, 95)])
        r = simulate_exit(trade(), df, TRAIL)
        assert r["exit_price"] == 95.0

    def test_still_open_marks_at_last_close(self):
        df = make_df([(100, 104, 98, 103)])
        r = simulate_exit(trade(), df, BASELINE, today=date(2026, 8, 10))
        assert r["reason"] == "still_open"
        assert r["pnl"] == round((103 - 100) * 48, 2)

    def test_timebox_variant_exits_earlier(self):
        rows = [(100, 104, 98, 101)] * 20
        df = make_df(rows)
        r10 = simulate_exit(trade(), df, {"name": "x", "target_r": 2.0,
                                          "timebox_days": 10})
        r15 = simulate_exit(trade(), df, BASELINE)
        assert r10["reason"] == r15["reason"] == "timebox"
        assert r10["exit_date"] < r15["exit_date"]


def _gate_approval(symbol, ts, quantity=140):
    return {
        "ts": ts, "event": "gate.decision", "dry_run": False,
        "proposal": {"symbol": symbol, "action": "BUY", "quantity": quantity,
                     "entry_limit": 34.9, "stop_loss": 32.3,
                     "take_profit": 40.3, "rationale": "PEAD: thesis"},
        "decision": {"approved": True},
    }


class TestExtractLiveTrades:
    def write_journal(self, tmp_path, events):
        p = tmp_path / "2026-08-06.jsonl"
        p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
        return tmp_path

    def test_fill_evidence_gates_inclusion(self, tmp_path):
        # Regression (VOYG 2026-08-06): approved + placed, entry limit left
        # 9% behind, cancelled unfilled — yet replayed as a +2R win. An
        # approval without fill evidence must not enter the counterfactual.
        events = [
            _gate_approval("VOYG", "2026-08-06T14:10:18+00:00"),
            {"ts": "2026-08-06T14:10:20+00:00",
             "event": "broker.place_bracket_order",
             "result": {"symbol": "VOYG", "orders": [
                 {"order_id": 95, "role": "entry", "status": "Submitted"}]}},
            _gate_approval("VCTR", "2026-08-06T14:11:00+00:00", quantity=44),
            {"ts": "2026-08-06T15:46:43+00:00", "event": "broker.recent_fills",
             "result": [{"symbol": "VCTR", "side": "BOT", "shares": 44.0,
                         "price": 109.75, "time": "2026-08-06 14:11:19+00:00",
                         "order_id": 102}]},
        ]
        trades = extract_live_trades(self.write_journal(tmp_path, events))
        assert [t.symbol for t in trades] == ["VCTR"]

    def test_entry_leg_already_filled_in_place_event_counts(self, tmp_path):
        # WDFC 2026-07-10 filled instantly: the fill shows only as the entry
        # leg's status in broker.place_bracket_order, never in recent_fills.
        events = [
            _gate_approval("WDFC", "2026-08-06T14:04:35+00:00", quantity=25),
            {"ts": "2026-08-06T14:04:37+00:00",
             "event": "broker.place_bracket_order",
             "result": {"symbol": "WDFC", "orders": [
                 {"order_id": 21, "role": "entry", "status": "Filled"}]}},
        ]
        trades = extract_live_trades(self.write_journal(tmp_path, events))
        assert [t.symbol for t in trades] == ["WDFC"]

    def test_next_day_fill_does_not_validate_prior_attempt(self, tmp_path):
        # Same-day matching: a re-entry that fills tomorrow must not launder
        # today's unfilled attempt into the trade list.
        events = [
            _gate_approval("VOYG", "2026-08-06T14:10:18+00:00"),
            {"ts": "2026-08-07T15:46:43+00:00", "event": "broker.recent_fills",
             "result": [{"symbol": "VOYG", "side": "BOT", "shares": 140.0,
                         "price": 36.0, "time": "2026-08-07 14:11:19+00:00",
                         "order_id": 120}]},
        ]
        assert extract_live_trades(self.write_journal(tmp_path, events)) == []


class TestCompareRules:
    def test_all_rules_reported(self):
        df = make_df([(100, 104, 98, 103), (103, 111, 102, 109)])
        out = compare_exit_rules([trade()], {"T": df}, today=date(2026, 8, 11))
        # Track the rule table rather than a magic number, so adding a
        # variant does not look like a regression.
        from autoswing.research import EXIT_RULES
        assert len(out) == len(EXIT_RULES)
        for stats in out.values():
            assert stats["trades"] == 1


class TestSkips:
    def test_validate(self):
        assert validate_skip({"symbol": "X", "category": "sold_off",
                              "reason": "market rejected it"}) == []
        assert validate_skip({"symbol": "X", "category": "vibes",
                              "reason": "r"}) != []

    def test_scoring_and_categories(self):
        rows = [(100, 102, 99, 100)] + [(100, 106, 99, 105)] * 15
        df = make_df(rows)
        skips = [{"symbol": "T", "date": df.index[0].date().isoformat(),
                  "category": "sold_off", "reason": "x"}]
        out = score_skips(skips, {"T": df}, today=date(2026, 9, 15))
        assert out["by_category"]["sold_off"]["n"] == 1
        assert out["scored"][0]["fwd_5d_pct"] == 5.0

    def test_too_recent_stays_pending(self):
        df = make_df([(100, 102, 99, 100)] * 3)
        skips = [{"symbol": "T", "date": df.index[0].date().isoformat(),
                  "category": "capacity", "reason": "x"}]
        out = score_skips(skips, {"T": df}, today=df.index[2].date())
        assert out["pending"] == 1 and out["scored"] == []


class TestStopGeometryReplay:
    """The counterfactual must never let a guessed stop reach the verdict —
    this category is DEFINED by the stop distance, so an inferred one is the
    one number we cannot fake."""

    def frame(self, closes, lows=None, highs=None, start="2026-08-03"):
        import pandas as pd
        n = len(closes)
        return pd.DataFrame({
            "Open": closes, "Close": closes,
            "High": highs or [c * 1.01 for c in closes],
            "Low": lows or [c * 0.99 for c in closes],
            "Volume": [1_000_000] * n,
        }, index=pd.bdate_range(start, periods=n))

    def test_logged_geometry_is_used_verbatim(self):
        from autoswing.research import replay_skip
        df = self.frame([100.0, 100.0, 100.0, 88.0])   # last bar low 87.12
        skip = {"symbol": "X", "date": df.index[2].date().isoformat(),
                "category": "stop_geometry", "entry": 100.0, "stop": 90.0}
        r = replay_skip(skip, df, 15, df.index[-1].date())
        assert r["basis"] == "logged"
        assert r["entry"] == 100.0 and r["stop"] == 90.0
        assert r["stop_distance_pct"] == 10.0

    def test_reconstruction_uses_the_reaction_day_low(self):
        # biggest move is the middle bar; its low must become the stop, not
        # the narrow-range bar next to it
        from autoswing.research import replay_skip
        df = self.frame([100.0, 112.0, 112.5],
                        lows=[99.0, 104.0, 111.8], highs=[101.0, 113.0, 113.0])
        skip = {"symbol": "X", "date": df.index[2].date().isoformat(),
                "category": "stop_geometry"}
        r = replay_skip(skip, df, 15, df.index[-1].date())
        assert r["stop"] == 104.0          # reaction-day low, not 111.8
        assert r["basis"] == "reconstructed"

    def test_implausibly_tight_reconstruction_is_marked_unreliable(self):
        from autoswing.research import replay_skip
        df = self.frame([100.0, 100.2, 100.1],
                        lows=[99.9, 100.0, 100.0], highs=[100.3, 100.4, 100.2])
        skip = {"symbol": "X", "date": df.index[2].date().isoformat(),
                "category": "stop_geometry"}
        assert replay_skip(skip, df, 15, df.index[-1].date())["basis"] == \
            "unreliable_reconstruction"

    def test_verdict_counts_logged_only_and_gates_on_n(self):
        from autoswing.research import replay_stop_geometry_skips
        df = self.frame([100.0, 100.0, 100.0, 88.0])   # last bar low 87.12
        d = df.index[2].date().isoformat()
        skips = [
            {"symbol": "L", "date": d, "category": "stop_geometry",
             "entry": 100.0, "stop": 90.0},
            {"symbol": "R", "date": d, "category": "stop_geometry"},
            {"symbol": "OTHER", "date": d, "category": "liquidity",
             "entry": 100.0, "stop": 90.0},
        ]
        hist = {"L": df, "R": df, "OTHER": df}
        out = replay_stop_geometry_skips(skips, hist, 15, df.index[-1].date())
        assert out["n_replayed"] == 2                    # liquidity excluded
        assert out["verdict"]["n"] == 1                  # logged only
        assert out["verdict"]["verdict_ready"] is False  # n=1 < 20
        assert out["verdict"]["basis"] == "logged geometry only"
        assert "caveat" in out["indicative_reconstructed"]

    def test_second_period_counts_once_per_name(self):
        # Owner ruling 2026-12-09: rows logged after 2026-12-04 count once
        # per name (the FIRST row logged for that symbol), ready at 20
        # closed names; per-row figures are the companion, never the verdict.
        from autoswing.research import replay_stop_geometry_skips
        df = self.frame([100.0, 100.0, 100.0, 88.0], start="2026-12-07")
        d1 = df.index[0].date().isoformat()
        d2 = df.index[1].date().isoformat()
        skips = [
            {"symbol": "N", "date": d1, "category": "stop_geometry",
             "entry": 100.0, "stop": 90.0},
            {"symbol": "N", "date": d2, "category": "stop_geometry",
             "entry": 101.0, "stop": 90.0},   # later row of the same name
            {"symbol": "M", "date": d2, "category": "stop_geometry",
             "entry": 100.0, "stop": 90.0},
        ]
        out = replay_stop_geometry_skips(
            skips, {"N": df, "M": df}, 15, df.index[-1].date())
        sp = out["second_period"]
        assert sp["verdict"]["n"] == 2                 # N once + M once
        assert sp["verdict"]["unit"] == "names"
        assert sp["verdict"]["verdict_ready"] is False
        assert sp["verdict"]["min_names_for_verdict"] == 20
        assert sp["per_row_companion"]["n"] == 3       # every closed row
        assert out["verdict"]["n"] == 0                # first period untouched

    def test_landing_gap_rows_count_in_neither_period(self):
        # The four rows logged on or before 2026-12-04 but still open at the
        # 12-04 landing read are in NEITHER period: listed, never averaged —
        # even after they close.
        from autoswing.research import replay_stop_geometry_skips
        df = self.frame([100.0, 100.0, 100.0, 88.0], start="2026-12-02")
        skips = [{"symbol": "CHA", "date": "2026-12-02",
                  "category": "stop_geometry", "entry": 100.0, "stop": 90.0}]
        out = replay_stop_geometry_skips(
            skips, {"CHA": df}, 15, df.index[-1].date())
        assert out["verdict"]["n"] == 0
        assert out["second_period"]["verdict"]["n"] == 0
        rows = out["neither_period"]["rows"]
        assert [r["symbol"] for r in rows] == ["CHA"]
        assert rows[0]["status"] == "closed"           # closed, still excluded

    def test_first_period_discloses_once_per_name_beside_the_verdict(self):
        from autoswing.research import replay_stop_geometry_skips
        df = self.frame([100.0, 100.0, 100.0, 88.0])   # 2026-08 dates: period 1
        d1 = df.index[0].date().isoformat()
        d2 = df.index[1].date().isoformat()
        skips = [
            {"symbol": "A", "date": d1, "category": "stop_geometry",
             "entry": 100.0, "stop": 90.0},
            {"symbol": "A", "date": d2, "category": "stop_geometry",
             "entry": 100.0, "stop": 90.0},
        ]
        out = replay_stop_geometry_skips(skips, {"A": df}, 15,
                                         df.index[-1].date())
        assert out["verdict"]["n"] == 2                # registered: per row
        assert out["verdict"]["once_per_name"]["n"] == 1   # disclosure only

    def test_first_period_verdict_carries_the_landed_frozen_figures(self):
        # Owner ruling 2026-12-09: the first period is FROZEN as it landed at
        # the 12-04 read (n=25, +0.282R, +7.05R, 72%; once-per-name 19,
        # +0.264R, +5.02R). The recomputation drifts with price-cache
        # revisions, so the output must carry the landed figures verbatim,
        # independent of what the replay computes from the input rows.
        from autoswing.research import replay_stop_geometry_skips
        df = self.frame([100.0, 100.0, 100.0, 88.0])   # 2026-08 dates: period 1
        skips = [{"symbol": "A", "date": df.index[1].date().isoformat(),
                  "category": "stop_geometry", "entry": 100.0, "stop": 90.0}]
        out = replay_stop_geometry_skips(skips, {"A": df}, 15,
                                         df.index[-1].date())
        frozen = out["verdict"]["frozen_as_landed"]
        assert frozen["n"] == 25
        assert frozen["avg_r"] == 0.282
        assert frozen["total_r"] == 7.05
        assert frozen["win_rate"] == 0.72
        assert frozen["once_per_name"] == {
            "n": 19, "avg_r": 0.264, "total_r": 5.02, "win_rate": 0.684}
        assert frozen["landed"] == "2026-12-04"
        assert "QUOTE THIS" in frozen["note"]
        # the recomputed figures stay beside it, untouched by the constants
        assert out["verdict"]["n"] == 1

    def test_skip_validation_requires_entry_and_stop_together(self):
        from autoswing.research import validate_skip
        base = {"symbol": "X", "category": "stop_geometry", "reason": "wide stop"}
        assert validate_skip(base) == []
        assert validate_skip({**base, "entry": 100.0})
        assert validate_skip({**base, "stop": 90.0})
        assert validate_skip({**base, "entry": 100.0, "stop": 90.0}) == []
        assert validate_skip({**base, "entry": 90.0, "stop": 100.0})


class TestFillQuality:
    """The fill-quality baseline: fills vs the prices the gate approved."""

    def write_journal(self, tmp_path, events):
        p = tmp_path / "2026-08-27.jsonl"
        p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
        return tmp_path

    def fills(self, ts, rows):
        return {"ts": ts, "event": "broker.recent_fills", "result": rows}

    def test_entry_exit_classification_and_dedupe(self, tmp_path):
        from autoswing.research import fill_quality
        events = [
            _gate_approval("SMTC", "2026-08-27T14:10:00+00:00"),
            # entry filled 10 bps under the 34.90 limit (price improvement);
            # the hourly healthcheck repeats the same fill list — identity
            # (symbol, side, order_id, time) must count it once
            self.fills("2026-08-27T14:45:00+00:00",
                       [{"symbol": "SMTC", "side": "BOT", "shares": 140.0,
                         "price": 34.8651, "time": "2026-08-27 14:11:00+00:00",
                         "order_id": 226}]),
            self.fills("2026-08-27T15:45:00+00:00",
                       [{"symbol": "SMTC", "side": "BOT", "shares": 140.0,
                         "price": 34.8651, "time": "2026-08-27 14:11:00+00:00",
                         "order_id": 226},
                        # stop leg fills 32.20 vs the 32.30 stop: slipped
                        # through by ~31 bps, a cost, so improvement < 0
                        {"symbol": "SMTC", "side": "SLD", "shares": 140.0,
                         "price": 32.20, "time": "2026-08-27 15:41:00+00:00",
                         "order_id": 227}]),
        ]
        out = fill_quality(self.write_journal(tmp_path, events))
        assert out["entries"]["n"] == 1
        assert out["entries"]["mean_bps_weighted"] == 10.0
        assert out["stops"]["n"] == 1
        assert out["stops"]["mean_bps_weighted"] == -31.0
        assert out["targets"]["n"] == 0
        assert out["market_exits"]["n"] == 0

    def test_market_exit_gets_no_invented_slippage(self, tmp_path):
        # A time-box enforce close is a market order: it lands between the
        # bracket legs and there is no promised price to measure against.
        from autoswing.research import fill_quality
        events = [
            _gate_approval("TILE", "2026-08-27T14:10:00+00:00"),
            self.fills("2026-08-27T19:45:00+00:00",
                       [{"symbol": "TILE", "side": "SLD", "shares": 126.0,
                         "price": 37.76, "time": "2026-08-27 19:30:00+00:00",
                         "order_id": 248}]),
        ]
        out = fill_quality(self.write_journal(tmp_path, events))
        assert out["market_exits"]["n"] == 1
        assert "improvement_bps" not in out["market_exits"]["fills"][0]

    def test_healthcheck_probes_and_unmatched_fills_stay_out(self, tmp_path):
        from autoswing.research import fill_quality
        probe = _gate_approval("XOM", "2026-08-27T14:45:00+00:00")
        probe["proposal"]["rationale"] = "healthcheck"
        events = [
            probe,
            # an adopted position's fill has no matching approval
            self.fills("2026-08-27T14:50:00+00:00",
                       [{"symbol": "ZZZ", "side": "BOT", "shares": 10.0,
                         "price": 50.0, "time": "2026-08-27 14:49:00+00:00",
                         "order_id": 300}]),
        ]
        out = fill_quality(self.write_journal(tmp_path, events))
        assert out["entries"]["n"] == 0
        assert out["unmatched"] == 1

    def test_target_fill_measures_vs_target(self, tmp_path):
        from autoswing.research import fill_quality
        events = [
            _gate_approval("EL", "2026-08-27T14:10:00+00:00"),
            self.fills("2026-08-27T19:45:00+00:00",
                       [{"symbol": "EL", "side": "SLD", "shares": 140.0,
                         "price": 40.3, "time": "2026-08-27 19:30:00+00:00",
                         "order_id": 260}]),
        ]
        out = fill_quality(self.write_journal(tmp_path, events))
        assert out["targets"]["n"] == 1
        assert out["targets"]["mean_bps_weighted"] == 0.0
        assert out["targets"]["at_reference"] == 1


class TestEntryFillFloor:
    """Registered row-18 worst-case floor: P&L if every entry had filled
    exactly at its limit. Terms closed to revision (owner 2026-12-22)."""

    FILLS = [
        # filled 0.50 under a 50.00 limit on 100 shares: $50 of improvement
        {"symbol": "A", "day": "2026-12-01", "shares": 100.0,
         "price": 49.50, "entry_limit": 50.0},
        # filled exactly at the limit
        {"symbol": "B", "day": "2026-12-10", "shares": 10.0,
         "price": 20.0, "entry_limit": 20.0},
    ]
    MARKS = {
        "2026-11-28": {"virtual_equity": 50000.0},
        "2026-12-01": {"virtual_equity": 50100.0},
        "2026-12-15": {"virtual_equity": 50400.0},
    }

    def test_registered_terms(self):
        from autoswing.research import (
            ENTRY_FILL_FLOOR_REQUIRED_N, entry_fill_floor,
        )
        assert ENTRY_FILL_FLOOR_REQUIRED_N == 100
        out = entry_fill_floor([], 0, {}, [])
        assert out["required_closed_trades"] == 100
        assert "WORST-CASE FLOOR" in out["label"]

    def test_running_figure_uses_all_fills_and_latest_mark(self):
        from autoswing.research import entry_fill_floor
        out = entry_fill_floor(self.FILLS, 1, self.MARKS,
                               ["2026-12-02"], required_n=100)
        assert out["amount_usd"] == 50.0
        # bps companion is against the LIMIT notional (5000 + 200)
        assert out["amount_bps_of_entry_notional"] == round(
            1e4 * 50.0 / 5200.0, 1)
        assert out["entries_matched"] == 2
        assert out["entries_at_limit"] == 1
        assert out["entries_unmatched"] == 1
        assert out["raw_pnl_usd"] == 400.0      # latest mark - first mark
        assert out["floor_usd"] == 350.0        # raw minus AMOUNT
        assert out["status"].startswith("running at 1/100")

    def test_landed_read_pins_the_session_and_its_mark(self):
        from autoswing.research import entry_fill_floor
        # the 2nd close lands 2026-12-05: the B fill (12-10) is after the
        # landing session and must stay out, and the mark is the latest on
        # or before the session, never a later one
        out = entry_fill_floor(self.FILLS, 0, self.MARKS,
                               ["2026-12-05", "2026-12-03", "2026-12-20"],
                               required_n=2)
        assert out["status"].startswith("landed 2026-12-05")
        assert out["entries_matched"] == 1
        assert out["amount_usd"] == 50.0
        assert out["mark_date"] == "2026-12-01"
        assert out["raw_pnl_usd"] == 100.0
        assert out["floor_usd"] == 50.0

    def test_no_marks_reports_the_gap_instead_of_inventing_pnl(self):
        from autoswing.research import entry_fill_floor
        out = entry_fill_floor(self.FILLS, 0, {}, [])
        assert out["amount_usd"] == 50.0
        assert out["raw_pnl_usd"] is None
        assert out["floor_usd"] is None
        assert "no benchmark marks" in out["status"]


class TestDriftExhaustionExit:
    """Conditional exit (green-lit 2026-09-15): if a trade has not reached
    +0.5R by day 8, close it rather than waiting out the 15-day box."""

    RULE = {"name": "exhaust", "target_r": 2.0, "timebox_days": 15,
            "exhaust_day": 8, "exhaust_min_r": 0.5}

    def flat_trade(self, n=12, price=100.5):
        # entry 100, stop 95 (risk 5) -> +0.5R is 102.50. A drift to 100.5
        # is +0.1R: exhausted.
        from autoswing.research import LiveTrade
        return LiveTrade(symbol="T", entry_date="2026-08-03", entry=100.0,
                         stop=95.0, target=110.0, quantity=100), n, price

    def frame(self, n, price, start="2026-08-03"):
        import pandas as pd
        return pd.DataFrame(
            [{"Open": price, "High": price + 0.4, "Low": price - 0.4,
              "Close": price, "Volume": 1_000_000}] * n,
            index=pd.bdate_range(start, periods=n))

    def test_a_trade_going_nowhere_is_exited_at_day_8(self):
        from autoswing.research import simulate_exit
        t, n, px = self.flat_trade()
        r = simulate_exit(t, self.frame(n, px), self.RULE, today=date(2026, 8, 31))
        assert r["reason"] == "exhausted"

    def test_a_trade_above_the_threshold_is_left_alone(self):
        # +1R at day 8 clears +0.5R, so the rule must not touch it.
        from autoswing.research import simulate_exit
        t, n, _ = self.flat_trade()
        r = simulate_exit(t, self.frame(n, 105.0), self.RULE,
                          today=date(2026, 8, 31))
        assert r["reason"] != "exhausted"

    def test_it_never_pre_empts_a_stop_or_target(self):
        # Stop and target are checked first: a bar that resolves the trade
        # must not be re-attributed to exhaustion.
        import pandas as pd
        from autoswing.research import simulate_exit
        t, _, _ = self.flat_trade()
        bars = [{"Open": 100, "High": 100.6, "Low": 100.0, "Close": 100.5,
                 "Volume": 1}] * 9
        bars.append({"Open": 100, "High": 100, "Low": 90, "Close": 91,
                     "Volume": 1})            # deep stop breach on day 10
        df = pd.DataFrame(bars, index=pd.bdate_range("2026-08-03", periods=10))
        r = simulate_exit(t, df, self.RULE, today=date(2026, 8, 31))
        # Exhaustion fires on day 8, BEFORE the day-10 stop — that is correct
        # and is the point of the rule; it must be labelled honestly.
        assert r["reason"] == "exhausted"
        assert r["exit_date"] < "2026-08-14"

    def test_baseline_rule_is_unaffected_by_the_new_field(self):
        from autoswing.research import simulate_exit
        t, n, px = self.flat_trade()
        base = {"name": "b", "target_r": 2.0, "timebox_days": 15}
        r = simulate_exit(t, self.frame(n, px), base, today=date(2026, 8, 31))
        assert r["reason"] == "still_open"

    def test_criteria_are_pre_registered_in_the_rule_table(self):
        # The guard against fishing: the bar for a live change is written
        # down before any result exists.
        import inspect

        import autoswing.research as R
        src = inspect.getsource(R)
        assert "PRE-REGISTERED SUCCESS CRITERIA" in src
        assert "single best trade" in src


class TestToneLedger:
    """Earnings-tone fields (green-lit 2026-09-24). The measurement is the
    reading made BEFORE the outcome — the validation exists to stop the
    sample being quietly biased."""

    def rec(self, **kw):
        base = {"symbol": "FPS", "guidance_direction": "raised",
                "one_time_items": "clean", "backlog_rewrite": "yes",
                "outcome": "entered", "evidence": "backlog +35% y/y"}
        base.update(kw)
        return base

    def test_clean_record(self):
        from autoswing.research import validate_tone
        assert validate_tone(self.rec()) == []

    def test_every_field_is_required(self):
        from autoswing.research import validate_tone
        for field in ("guidance_direction", "one_time_items", "backlog_rewrite"):
            r = self.rec()
            del r[field]
            assert validate_tone(r), f"{field} was allowed to be missing"

    def test_omitted_is_not_treated_as_unclear(self):
        # Defaulting a missing field to "unclear" would bias the sample
        # toward whatever the brain found easy to read.
        from autoswing.research import validate_tone
        r = self.rec()
        del r["one_time_items"]
        assert "one_time_items" in " ".join(validate_tone(r))

    def test_outcome_must_be_stated(self):
        from autoswing.research import validate_tone
        r = self.rec()
        del r["outcome"]
        errs = " ".join(validate_tone(r))
        assert "entered" in errs and "skipped" in errs

    def test_evidence_required(self):
        from autoswing.research import validate_tone
        assert validate_tone(self.rec(evidence="  "))

    def test_unclear_is_a_legitimate_value(self):
        from autoswing.research import validate_tone
        assert validate_tone(self.rec(guidance_direction="unclear",
                                      one_time_items="unclear",
                                      backlog_rewrite="unclear")) == []


class TestToneScoring:
    def frame(self, closes, start="2026-08-03"):
        return pd.DataFrame(
            [{"Open": c, "High": c, "Low": c, "Close": c, "Volume": 1}
             for c in closes], index=pd.bdate_range(start, periods=len(closes)))

    def row(self, symbol, guidance, outcome="entered", d="2026-08-03"):
        return {"symbol": symbol, "date": d, "outcome": outcome,
                "guidance_direction": guidance, "one_time_items": "clean",
                "backlog_rewrite": "no", "evidence": "e"}

    def test_groups_drift_by_field_value(self):
        from autoswing.research import score_tone
        hist = {"A": self.frame([100.0] + [110.0] * 15),
                "B": self.frame([100.0] + [90.0] * 15)}
        out = score_tone([self.row("A", "raised"), self.row("B", "cut")],
                         hist, today=date(2026, 9, 24))
        g = out["by_field"]["guidance_direction"]
        assert g["raised"]["mean_fwd_15d_pct"] == 10.0
        assert g["cut"]["mean_fwd_15d_pct"] == -10.0

    def test_skipped_candidates_are_scored_too(self):
        # Entries only would measure our taste, not the fields.
        from autoswing.research import score_tone
        hist = {"A": self.frame([100.0] + [110.0] * 15)}
        out = score_tone([self.row("A", "raised", outcome="skipped")],
                         hist, today=date(2026, 9, 24))
        assert out["scored"] == 1

    def test_too_recent_stays_pending(self):
        from autoswing.research import score_tone
        hist = {"A": self.frame([100.0] * 4)}
        out = score_tone([self.row("A", "raised")], hist,
                         today=date(2026, 8, 6))
        assert out["scored"] == 0 and out["pending"] == 1

    def test_verdict_is_gated_on_the_preregistered_n(self):
        from autoswing.research import TONE_MIN_N_FOR_VERDICT, score_tone
        hist = {"A": self.frame([100.0] + [110.0] * 15)}
        out = score_tone([self.row("A", "raised")], hist,
                         today=date(2026, 9, 24))
        assert out["verdict_ready"] is False
        assert out["min_n_for_verdict"] == TONE_MIN_N_FOR_VERDICT == 100

    def test_caveats_travel_with_the_result(self):
        from autoswing.research import score_tone
        out = score_tone([], {}, today=date(2026, 9, 24))
        assert any("no field may influence a live decision" in c
                   for c in out["caveats"])
