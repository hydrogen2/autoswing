"""Scaling-gate read: where the paper record stands against PLAN.md section 2.

Research backlog #16, manager's Friday proposal of 2026-11-27, owner-approved
2026-12-01 and REGISTERED at 57 of 100 closed trades, before the 6-month mark
(2027-01-09), so the yardstick is fixed before the sample lands. Read-only:
no orders, nothing automatic. It prints the written terms and adds no
threshold of its own; no overall go or no-go is computed — adding capital is
the owner's decision alone.

The four registered pieces (docs/research-backlog.md row 16, closed to
revision; a change is a dated owner ruling recorded there):

1. CLOSED TRADES out of 100 — realized closes of live-book positions as
   lessons.extract_closed_trades counts them. The exit replay's "closed"
   figure is a simulated count and is not this number; shadow books, the
   wheel book and the hedged line never count.
2. MONTHS out of 6 — calendar months since the first benchmark mark.
3. SUCCESS BAR — return per unit of max drawdown, bot and VOO side by side,
   both from the same rows of state/benchmark.jsonl (one row per date, last
   wins). The 2026-07-14 row is left out of BOTH series (account-reset
   phantom hole, ruled spurious 07-15); the output names every excluded row
   with its reason and prints the raw figures with it included beside the
   measured ones. No other row is excluded without a dated owner ruling.
   When either total return is zero or negative the ratios do not rank (a
   loss over a deeper drawdown looks better) — the components are what to
   read. "Clearly beating" in the kill criteria has no number in PLAN.md
   and gets none here.
4. BAD STRETCH — drawdown episodes on the same bot series, deepest first,
   against the 15% kill-switch limit. Which episode, if any, counts as
   "survived at least one bad stretch within limits", and whether the
   moment is "a hot streak", stay the owner's judgment.

Disclosed, not corrected: benchmark_close is price-only, so VOO's dividends
(about 0.3% a quarter) are not in its return.
"""

from __future__ import annotations

from datetime import date

# Registered terms, quoted from PLAN.md section 2. Changing any of these is
# a revision of the registration and needs the owner's word, not a code change.
REQUIRED_CLOSED_TRADES = 100
REQUIRED_MONTHS = 6
KILL_LIMIT_PCT = 15.0
WRITTEN_TERMS = {
    "scaling_gate": (
        "Add capital only after >=100 closed trades AND >=6 months AND "
        "survived at least one bad stretch within limits. Never on a hot "
        "streak."
    ),
    "success_bar": (
        "Beat the benchmark risk-adjusted (return per unit of drawdown) "
        "over the paper period"
    ),
    "kill_criteria": (
        "After 6-12 months of paper, if not clearly beating the index "
        "risk-adjusted: fix the edge or shut down. Pre-committed, no "
        "falling in love."
    ),
}

# Rows left out of the measured return/drawdown series, each with the dated
# ruling behind it. No other row is excluded without a dated owner ruling
# recorded here and in docs/research-backlog.md row 16.
EXCLUDED_ROWS = {
    "2026-07-14": (
        "account-reset phantom hole "
        "(docs/incidents/2026-07-14-reset-orphan-short.md): that day's "
        "kill-switch trip was ruled spurious and the high-water mark "
        "restored on 07-15; left out of BOTH series (owner ruling "
        "2026-12-01, registration b141b42)"
    ),
}


def _series(marks: dict[str, dict], field: str,
            exclude: bool) -> list[tuple[str, float]]:
    """Sorted (date, value) rows carrying the field; optionally drops the
    registered exclusions. One row per date is the caller's contract
    (load_benchmark_marks keeps the last row per date)."""
    out = []
    for day in sorted(marks):
        if exclude and day in EXCLUDED_ROWS:
            continue
        value = marks[day].get(field)
        if value is not None:
            out.append((day, float(value)))
    return out


def _total_return_pct(series: list[tuple[str, float]]) -> float | None:
    if len(series) < 2 or series[0][1] == 0:
        return None
    return round((series[-1][1] / series[0][1] - 1.0) * 100, 2)


def _episodes(series: list[tuple[str, float]]) -> list[dict]:
    """Peak-to-trough drawdown episodes, deepest first. An episode runs from
    a running peak through its trough until the value regains the peak
    (recovery date) or the series ends ("not recovered")."""
    episodes: list[dict] = []
    current: dict | None = None
    peak_day, peak = None, None
    for day, value in series:
        if peak is None or value >= peak:
            if current is not None:
                current["recovered"] = day
                episodes.append(current)
                current = None
            peak_day, peak = day, value
            continue
        depth_pct = round((peak - value) / peak * 100, 2)
        if current is None:
            current = {"peak_date": peak_day, "trough_date": day,
                       "depth_pct": depth_pct, "recovered": "not recovered"}
        elif depth_pct > current["depth_pct"]:
            current["trough_date"] = day
            current["depth_pct"] = depth_pct
    if current is not None:
        episodes.append(current)
    return sorted(episodes, key=lambda e: -e["depth_pct"])


def _max_drawdown_pct(series: list[tuple[str, float]]) -> float:
    episodes = _episodes(series)
    return episodes[0]["depth_pct"] if episodes else 0.0


def _side(series: list[tuple[str, float]]) -> dict:
    total = _total_return_pct(series)
    max_dd = _max_drawdown_pct(series)
    ratio = (round(total / max_dd, 3)
             if total is not None and max_dd > 0 else None)
    return {"total_return_pct": total, "max_drawdown_pct": max_dd,
            "return_per_unit_drawdown": ratio}


def _months_elapsed(first: str, today: date) -> int:
    f = date.fromisoformat(first)
    months = (today.year - f.year) * 12 + (today.month - f.month)
    if today.day < f.day:
        months -= 1
    return max(months, 0)


def _six_month_mark(first: str) -> str:
    f = date.fromisoformat(first)
    month = f.month + REQUIRED_MONTHS
    year, month = f.year + (month - 1) // 12, (month - 1) % 12 + 1
    return date(year, month, f.day).isoformat()


def golive_status(n_closed: int, marks: dict[str, dict],
                  today: date | None = None) -> dict:
    """The read. marks = regime.load_benchmark_marks() rows; n_closed =
    len(lessons.extract_closed_trades())."""
    today = today or date.today()
    bot_measured = _series(marks, "virtual_equity", exclude=True)
    bot_raw = _series(marks, "virtual_equity", exclude=False)
    bench_measured = _series(marks, "benchmark_close", exclude=True)
    bench_raw = _series(marks, "benchmark_close", exclude=False)

    bot = {"measured": _side(bot_measured), "raw": _side(bot_raw)}
    benchmark = {"measured": _side(bench_measured), "raw": _side(bench_raw)}

    bot_ratio = bot["measured"]["return_per_unit_drawdown"]
    bench_ratio = benchmark["measured"]["return_per_unit_drawdown"]
    returns = (bot["measured"]["total_return_pct"],
               benchmark["measured"]["total_return_pct"])
    ratios_rank = all(r is not None and r > 0 for r in returns)
    if bot_ratio is None or bench_ratio is None:
        higher = None
    elif bot_ratio == bench_ratio:
        higher = "equal"
    else:
        higher = "bot" if bot_ratio > bench_ratio else "benchmark"

    success_bar = {
        "term": WRITTEN_TERMS["success_bar"],
        "from": bot_measured[0][0] if bot_measured else None,
        "through": bot_measured[-1][0] if bot_measured else None,
        "n_marks_measured": len(bot_measured),
        "excluded_rows": [{"date": d, "reason": r}
                          for d, r in sorted(EXCLUDED_ROWS.items())
                          if d in marks],
        "exclusion_note": ("excluded rows are left out of BOTH series; raw "
                           "figures with them included are printed beside "
                           "the measured ones; no other row is excluded "
                           "without a dated owner ruling"),
        "bot": bot,
        "benchmark": benchmark,
        "higher_ratio": higher,
        "ratios_rank": ratios_rank,
        "dividend_disclosure": ("benchmark_close is price-only: VOO's "
                                "dividends (about 0.3% a quarter) are not "
                                "in its return"),
    }
    if not ratios_rank:
        success_bar["ranking_note"] = (
            "a total return at or below zero means the ratios do not rank "
            "(a loss over a deeper drawdown looks better) — read the "
            "components, not the ratio")

    first_mark = bot_raw[0][0] if bot_raw else None
    months = {
        "elapsed": _months_elapsed(first_mark, today) if first_mark else None,
        "required": REQUIRED_MONTHS,
        "first_benchmark_mark": first_mark,
        "six_month_mark": _six_month_mark(first_mark) if first_mark else None,
        "as_of": today.isoformat(),
    }

    return {
        "rule": ("scaling-gate read against the terms already written in "
                 "PLAN.md section 2; prints the written terms and adds no "
                 "threshold of its own; no overall go or no-go is computed"),
        "registered": "2026-12-01",
        "proposed": "2026-11-27",
        "written_terms": WRITTEN_TERMS,
        "closed_trades": {
            "n": n_closed,
            "required": REQUIRED_CLOSED_TRADES,
            "source": ("realized closes of live-book positions as "
                       "lessons.extract_closed_trades counts them"),
            "note": ("the exit replay's 'closed' figure is a simulated "
                     "count and is not this number; shadow books, the "
                     "wheel book and the hedged line never count"),
        },
        "months": months,
        "success_bar": success_bar,
        "bad_stretch": {
            "kill_limit_pct": KILL_LIMIT_PCT,
            "episodes": _episodes(bot_measured),
            "note": ("which episode, if any, counts as 'survived at least "
                     "one bad stretch within limits', and whether the "
                     "moment is 'a hot streak', stay the owner's judgment; "
                     "this command answers neither"),
        },
        "kill_criteria_note": ("'clearly beating' in the kill criteria has "
                               "no number in PLAN.md and gets none here"),
        "out_of_scope": ("the Phase 5 hard blockers (their own checklist in "
                         "PLAN.md) and how much capital is added or in what "
                         "steps (not yet written); adding capital is the "
                         "owner's decision alone"),
    }
