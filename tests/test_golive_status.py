"""Pin the scaling-gate read to its registered terms (backlog row 16).

Owner-approved 2026-12-01 and closed to revision: the exclusion list, the
ratio semantics (components always printed, no ranking on a non-positive
return), the episode listing, and the absence of any overall go/no-go are
all part of the registration, so each is pinned here.
"""

from datetime import date

from autoswing.golive import (
    EXCLUDED_ROWS, KILL_LIMIT_PCT, REQUIRED_CLOSED_TRADES, REQUIRED_MONTHS,
    WRITTEN_TERMS, golive_status,
)


def _marks(rows):
    """rows = [(date, virtual_equity, benchmark_close), ...]"""
    return {d: {"date": d, "virtual_equity": v, "benchmark_close": b}
            for d, v, b in rows}


BASE = [
    ("2026-07-09", 50000.0, 690.0),
    ("2026-07-10", 49900.0, 693.0),
    ("2026-07-14", 42318.0, 691.0),   # the registered phantom-hole row
    ("2026-07-17", 48200.0, 683.0),
    ("2026-08-03", 50500.0, 700.0),
    ("2026-09-01", 49000.0, 660.0),
    ("2026-12-01", 51000.0, 697.0),
]


def test_excluded_row_left_out_of_both_series_and_named():
    result = golive_status(57, _marks(BASE), date(2026, 12, 1))
    bar = result["success_bar"]
    # named with its reason
    assert bar["excluded_rows"] == [
        {"date": "2026-07-14", "reason": EXCLUDED_ROWS["2026-07-14"]}]
    assert "spurious" in EXCLUDED_ROWS["2026-07-14"]
    # measured bot series never sees the crater; raw does
    assert bar["bot"]["raw"]["max_drawdown_pct"] == round(
        (50000.0 - 42318.0) / 50000.0 * 100, 2)
    assert bar["bot"]["measured"]["max_drawdown_pct"] < 10.0
    # the exclusion applies to BOTH series: benchmark measured skips 07-14
    assert bar["benchmark"]["measured"]["total_return_pct"] == round(
        (697.0 / 690.0 - 1) * 100, 2)
    # raw printed beside measured, components always present
    for side in ("bot", "benchmark"):
        for view in ("measured", "raw"):
            block = bar[side][view]
            assert set(block) == {"total_return_pct", "max_drawdown_pct",
                                  "return_per_unit_drawdown"}


def test_exclusion_only_listed_when_the_row_exists():
    rows = [r for r in BASE if r[0] != "2026-07-14"]
    result = golive_status(57, _marks(rows), date(2026, 12, 1))
    assert result["success_bar"]["excluded_rows"] == []


def test_ratios_rank_when_both_returns_positive():
    result = golive_status(57, _marks(BASE), date(2026, 12, 1))
    bar = result["success_bar"]
    assert bar["ratios_rank"] is True
    assert "ranking_note" not in bar
    bot = bar["bot"]["measured"]
    bench = bar["benchmark"]["measured"]
    expected = ("bot" if bot["return_per_unit_drawdown"]
                > bench["return_per_unit_drawdown"] else "benchmark")
    assert bar["higher_ratio"] == expected


def test_ratios_do_not_rank_on_a_non_positive_return():
    rows = [(d, v, b) for d, v, b in BASE]
    rows[-1] = ("2026-12-01", 51000.0, 650.0)   # benchmark ends negative
    result = golive_status(57, _marks(rows), date(2026, 12, 1))
    bar = result["success_bar"]
    assert bar["ratios_rank"] is False
    assert "do not rank" in bar["ranking_note"]
    # components still printed either way
    assert bar["benchmark"]["measured"]["total_return_pct"] < 0
    assert bar["benchmark"]["measured"]["max_drawdown_pct"] > 0


def test_episodes_deepest_first_with_peak_trough_recovery():
    rows = [
        ("2026-07-09", 100.0, 100.0),
        ("2026-07-10", 90.0, 100.0),    # episode 1 trough: -10%
        ("2026-07-13", 101.0, 100.0),   # recovers
        ("2026-07-16", 95.0, 100.0),    # episode 2: -5.94%, never recovers
        ("2026-07-17", 96.0, 100.0),
    ]
    result = golive_status(57, _marks(rows), date(2026, 12, 1))
    episodes = result["bad_stretch"]["episodes"]
    assert [e["depth_pct"] for e in episodes] == sorted(
        (e["depth_pct"] for e in episodes), reverse=True)
    assert episodes[0] == {"peak_date": "2026-07-09",
                           "trough_date": "2026-07-10",
                           "depth_pct": 10.0, "recovered": "2026-07-13"}
    assert episodes[1] == {"peak_date": "2026-07-13",
                           "trough_date": "2026-07-16",
                           "depth_pct": 5.94, "recovered": "not recovered"}
    assert result["bad_stretch"]["kill_limit_pct"] == KILL_LIMIT_PCT == 15.0


def test_months_count_calendar_months_from_the_first_mark():
    result = golive_status(57, _marks(BASE), date(2026, 12, 1))
    months = result["months"]
    assert months["first_benchmark_mark"] == "2026-07-09"
    assert months["elapsed"] == 4           # 12-01 is before the 9th
    assert months["six_month_mark"] == "2027-01-09"
    at_mark = golive_status(57, _marks(BASE), date(2027, 1, 9))["months"]
    assert at_mark["elapsed"] == 6 == REQUIRED_MONTHS


def test_closed_trades_are_passed_through_with_their_source():
    result = golive_status(57, _marks(BASE), date(2026, 12, 1))
    trades = result["closed_trades"]
    assert trades["n"] == 57
    assert trades["required"] == REQUIRED_CLOSED_TRADES == 100
    assert "extract_closed_trades" in trades["source"]
    assert "simulated" in trades["note"]


def test_no_overall_verdict_and_the_written_terms_are_quoted():
    result = golive_status(57, _marks(BASE), date(2026, 12, 1))
    assert result["written_terms"] == WRITTEN_TERMS
    # no go/no-go of any kind is computed
    assert "verdict" not in result
    assert "go" not in {k.lower() for k in result}
    assert "owner's decision alone" in result["out_of_scope"]
    assert "no number" in result["kill_criteria_note"]
    assert "price-only" in result["success_bar"]["dividend_disclosure"]
