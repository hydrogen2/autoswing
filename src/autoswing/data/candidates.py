"""Candidate pipeline: recent reporters -> reaction metrics -> hard floors.

Produces the JSON the brain reasons over. Floors mirror the risk gate so
the brain rarely proposes something the gate would bounce; the gate still
re-checks everything (defense in depth).
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path

from .earnings import Report, calendar_provenance, recent_reporters
from .prices import Reaction, fetch_history, reaction_metrics

# A surprise this large, answered by a market move this far the OTHER way,
# means the surprise number and the market are grading different quarters:
# the feed's consensus basis (GAAP vs street-adjusted) or vintage is suspect,
# or the story isn't EPS at all. GTLB 2026-09-02 is the worked example: the
# feed graded a street-adjusted +33% beat as a -85.7% GAAP miss while the
# stock gapped +22% on 2x volume — only a manual news check caught it.
CONTRADICTION_SURPRISE_PCT = 25.0


def build_candidate(report: Report, reaction: Reaction | None, floors: dict,
                    has_prices: bool = True) -> dict:
    flags = list(report.quality_flags)
    if (
        report.surprise_pct is not None
        and reaction is not None
        and abs(report.surprise_pct) >= CONTRADICTION_SURPRISE_PCT
        and abs(reaction.move_pct) >= floors["min_reaction_move_pct"]
        and (report.surprise_pct > 0) != (reaction.move_pct > 0)
    ):
        flags.append("reaction_contradicts_surprise")
    if (
        reaction is not None
        and reaction.alt_day_move_pct is not None
        and abs(reaction.alt_day_move_pct) >= floors["min_reaction_move_pct"]
    ):
        # Timing unknown and the session we did NOT grade also moved a
        # qualifying amount: the reaction day is a guess between two real
        # moves. M 2026-09-10: -4.7% on the print, +7.7% bounce next day —
        # the bounce won the bigger-move pick and a sold-off beat rendered
        # as a +7.7% confirmed reaction. Verify report timing via news.
        flags.append("ambiguous_reaction_day")
    if (
        reaction is not None
        and report.market_cap
        and reaction.adv_dollar_20d > report.market_cap
    ):
        # A 20-day average dollar volume above the ENTIRE market cap is not
        # liquidity, it's a distorted series — a reverse split, ticker
        # change, or price collapse inside the averaging window. IPST
        # 2026-09-17: $28.5M "ADV" on a $1.9M microcap would sail past the
        # $5M liquidity floor that exists to guarantee an exit.
        flags.append("adv_exceeds_market_cap")
    c = {
        "symbol": report.symbol,
        "company": report.company,
        "report_date": report.report_date,
        "timing": report.timing,
        # Which calendar the row came from ("nasdaq" | "yahoo") and, on
        # Yahoo rows, the release time it states. The sources grade EPS on
        # different bases, so the row says which one is speaking.
        "calendar_source": report.source,
        "announced_at": report.announced_at,
        "eps_actual": report.eps_actual,
        "eps_forecast": report.eps_forecast,
        "surprise_pct": report.surprise_pct,
        "num_estimates": report.num_estimates,
        # Never a rejection — labels why the headline surprise may mislead
        # (thin coverage, tiny denominator, one-off items, a reaction that
        # contradicts the graded surprise). See earnings.quality_flags.
        "quality_flags": flags,
        "market_cap": report.market_cap,
        "reaction": asdict(reaction) if reaction else None,
        "rejects": [],
    }
    if reaction is None:
        # A failed price download and a report that hasn't traded yet both
        # yield reaction=None, but they mean opposite things: the first is our
        # bug to retry, the second is "re-check tomorrow". Labelling both
        # no_reaction_data_yet let good candidates vanish silently (08-05).
        c["rejects"].append(
            "no_reaction_data_yet" if has_prices else "price_data_unavailable"
        )
        return c
    if reaction.adv_dollar_20d < floors["min_avg_dollar_volume"]:
        c["rejects"].append(
            f"illiquid: ADV ${reaction.adv_dollar_20d:,.0f} < ${floors['min_avg_dollar_volume']:,.0f}"
        )
    if reaction.last_close < floors["min_price"]:
        c["rejects"].append(f"price ${reaction.last_close} < ${floors['min_price']}")
    if reaction.move_pct <= 0:
        c["rejects"].append(
            f"negative reaction {reaction.move_pct}% (long-only strategy)"
        )
    elif abs(reaction.move_pct) < floors["min_reaction_move_pct"]:
        c["rejects"].append(
            f"reaction {reaction.move_pct}% too small (<{floors['min_reaction_move_pct']}%)"
        )
    return c


# Insider window: wide enough to catch the post-print open-window buys AND
# accumulation in the weeks before the report; transaction dates ride along
# in the ledger so the regression can slice it finer.
FORM4_LOOKBACK_DAYS = 90


def insider_enrichment(symbol: str, today: date,
                       state_dir: Path | None = None) -> dict:
    """Form 4 cluster-buying summary for ONE passing candidate
    (research instrument #8; green-lit 2026-09-08, measurement-only).

    Never raises and never returns nothing: every failure comes back as
    {"unavailable": reason} so an EDGAR outage is distinguishable from
    "no insider bought". Results are cached per (symbol, day) in
    state/edgar/ because scan-candidates also runs in the hourly
    healthchecks — only the first scan of a day pays the fetch.
    """
    from .. import edgar

    if state_dir is None:
        from ..config import PROJECT_ROOT
        state_dir = PROJECT_ROOT / "state" / "edgar"
    cache_file = state_dir / "form4-cache.json"
    key = symbol.upper()
    cache: dict = {}
    try:
        if cache_file.exists():
            cache = json.loads(cache_file.read_text())
    except Exception:
        cache = {}
    hit = cache.get(key)
    if hit and hit.get("fetched") == today.isoformat():
        return hit["summary"]

    try:
        cik = edgar.cik_for_ticker(key, state_dir / "tickers.json")
        if cik is None:
            summary = {"unavailable": "no unambiguous CIK for ticker"}
        else:
            buys, meta = edgar.form4_purchases(
                cik, today - timedelta(days=FORM4_LOOKBACK_DAYS))
            summary = edgar.insider_summary(buys, meta)
            summary["lookback_days"] = FORM4_LOOKBACK_DAYS
    except Exception as e:
        # Not cached: a transient EDGAR failure should retry next run.
        return {"unavailable": f"{type(e).__name__}: {e}"}

    cache[key] = {"fetched": today.isoformat(), "summary": summary}
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        tmp = cache_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, indent=2))
        tmp.replace(cache_file)
    except Exception:
        pass  # a failed cache write costs a refetch, never the result
    return summary


# The CLI watchdog kills any command at 180s. Enrichment is measurement-only
# (floors and rejects never read it), so it must never be why the trading-
# critical candidate list dies — yet on 2026-10-29, a peak earnings morning,
# first-scan-of-the-day EDGAR fetches for ~50 fresh passing candidates blew
# the watchdog four times and took the whole scan down each time. Budget the
# loop instead: the per-(symbol, day) cache keeps whatever was fetched, so
# the backlog drains across successive scans while candidates still ship.
ENRICH_BUDGET_S = 60.0


def scan(risk_config: dict, days_back: int = 3, min_move_pct: float = 3.0,
         today: date | None = None, insider_enrich=None,
         enrich_budget_s: float = ENRICH_BUDGET_S) -> dict:
    floors = {
        "min_avg_dollar_volume": float(risk_config["min_avg_dollar_volume"]),
        "min_price": float(risk_config.get("min_price", 5.0)),
        "min_reaction_move_pct": min_move_pct,
    }
    reports = recent_reporters(days_back, today=today)
    # One row per symbol: keep the most recent report.
    by_symbol: dict[str, Report] = {}
    for r in sorted(reports, key=lambda r: r.report_date):
        by_symbol[r.symbol] = r

    history = fetch_history(sorted(by_symbol))
    candidates = []
    for sym, report in by_symbol.items():
        df = history.get(sym)
        reaction = (
            reaction_metrics(sym, df, date.fromisoformat(report.report_date), report.timing)
            if df is not None else None
        )
        candidates.append(build_candidate(report, reaction, floors, has_prices=df is not None))

    passing = [c for c in candidates if not c["rejects"]]
    passing.sort(key=lambda c: abs(c["reaction"]["move_pct"]), reverse=True)
    # Form 4 enrichment RETIRED from the live scan on 2026-11-04 (owner
    # ruling on the pre-registered instrument #8 read of 10-30: cluster
    # buying ran -17.9% fwd-15d vs +4.6% without, 'no_cluster_premium', so
    # the field comes out). The code path stays for the historical
    # `insider-outcomes` read and for tests, which pass insider_enrich
    # explicitly; the default scan makes no EDGAR calls and emits no field.
    enrich = insider_enrich
    enrich_started = time.monotonic()
    enrich_skipped = 0
    for c in passing if enrich else []:  # biggest movers first — they get the budget
        if time.monotonic() - enrich_started > enrich_budget_s:
            c["insider_buying"] = {
                "unavailable": "enrichment time budget exhausted — retry next scan"
            }
            enrich_skipped += 1
            continue
        c["insider_buying"] = enrich(c["symbol"], today or date.today())
    # Surfaced so a shrinking candidate list is attributable to a data outage
    # rather than read as "nothing qualified today".
    no_prices = sorted(s for s in by_symbol if s not in history)
    provenance = calendar_provenance()
    return {
        "scanned": len(candidates),
        "passing": len(passing),
        # Nasdaq when it answers, Yahoo when it does not (owner ruling
        # 2026-12-22). A Yahoo-fed scan is a real scan, but not the same
        # measurement: see data/earnings.py. calendar_fallback_reason is
        # Nasdaq's error when Yahoo stood in, else null.
        "calendar_source": provenance["source"],
        "calendar_days": provenance["by_day"],
        "calendar_fallback_reason": provenance["nasdaq_error"],
        "insider_enrichment_skipped": enrich_skipped,
        "price_data_missing": len(no_prices),
        "price_data_missing_symbols": no_prices,
        "candidates": passing,
        "rejected": [
            {"symbol": c["symbol"], "rejects": c["rejects"]}
            for c in candidates if c["rejects"]
        ],
    }
