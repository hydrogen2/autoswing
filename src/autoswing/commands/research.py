"""Research/data CLI commands: scans, forecast experiment, skip ledger,
backtest. No broker connection — these run on public data and local state."""

import json
import sys

from ..journal import Journal


FORECAST_GRACE_DAYS = 10  # calendar days a forecast waits for actuals before burning as unknown


def _dispatch_data(config, journal: Journal, args):
    if args.command == "scan-candidates":
        from ..data.candidates import scan

        result = scan(config.risk, days_back=args.days_back, min_move_pct=args.min_move)
        journal.record(
            "data.scan_candidates",
            scanned=result["scanned"], passing=result["passing"],
            price_data_missing=result["price_data_missing"],
            price_data_missing_symbols=result["price_data_missing_symbols"],
            calendar_source=result.get("calendar_source"),
            calendar_days=result.get("calendar_days"),
            calendar_fallback_reason=result.get("calendar_fallback_reason"),
            symbols=[c["symbol"] for c in result["candidates"]],
            # Instrument #8 needs a durable dated record to regress against
            # drift at ~100 candidates; stdout is not a ledger.
            insider_buying={c["symbol"]: c.get("insider_buying")
                            for c in result["candidates"]},
        )
        return result
    if args.command == "next-earnings":
        from ..data.earnings import next_earnings_date

        return {"symbol": args.symbol.upper(),
                "next_earnings_date": next_earnings_date(args.symbol)}
    if args.command == "scan-movers":
        from ..config import PROJECT_ROOT
        from ..data.movers import scan_movers

        result = scan_movers(config.risk, min_move_pct=args.min_move,
                             state_dir=PROJECT_ROOT / "state" / "shadow")
        journal.record("shadow.scan_movers", scanned=result["scanned"],
                       passing=result["passing"],
                       earnings_calendar_source=result.get(
                           "earnings_calendar_source"),
                       symbols=[c["symbol"] for c in result["candidates"]],
                       prior_session_recheck=[
                           {k: r.get(k) for k in ("symbol", "session",
                                                  "volume_verdict", "status")}
                           for r in result.get("prior_session_recheck", [])],
                       pending_recheck=result.get("pending_recheck", []))
        return result
    if args.command == "shadow-mark":
        from .shadow import _shadow_mark

        return _shadow_mark(config, journal)
    if args.command == "shadow-status":
        from .shadow import _shadow_status

        return _shadow_status()
    if args.command == "scan-upcoming":
        return _scan_upcoming(args.days, journal)
    if args.command == "forecast-log":
        return _forecast_log(args, journal)
    if args.command == "forecast-score":
        return _forecast_score(journal)
    if args.command == "forecast-stats":
        from ..config import PROJECT_ROOT
        from ..forecast import compute_stats, load_jsonl

        d = PROJECT_ROOT / "state" / "forecast"
        return compute_stats(load_jsonl(d / "forecasts.jsonl"),
                             load_jsonl(d / "scores.jsonl"))
    if args.command == "exit-counterfactuals":
        from ..config import PROJECT_ROOT
        from ..data.prices import fetch_history
        from ..research import compare_exit_rules, extract_live_trades

        trades = extract_live_trades(PROJECT_ROOT / "journal")
        history = fetch_history(sorted({t.symbol for t in trades}), period="6mo")
        comparison = compare_exit_rules(trades, history)
        journal.record("research.exit_counterfactuals", summary={
            name: {k: v for k, v in stats.items() if k != "results"}
            for name, stats in comparison.items()
        })
        return comparison
    if args.command == "backtest-confirm":
        return _backtest_confirm(config, journal, args)
    if args.command == "backtest-short":
        return _backtest_short(config, journal, args)
    if args.command == "entry-counterfactual":
        return _entry_counterfactual(journal)
    if args.command == "fill-quality":
        from ..config import PROJECT_ROOT
        from ..lessons import extract_closed_trades
        from ..regime import load_benchmark_marks
        from ..research import entry_fill_floor, fill_quality

        result = fill_quality(PROJECT_ROOT / "journal")
        result["worst_case_floor"] = entry_fill_floor(
            result["entries"]["fills"], result["unmatched"],
            load_benchmark_marks(PROJECT_ROOT / "state" / "benchmark.jsonl"),
            [t.closed_date
             for t in extract_closed_trades(PROJECT_ROOT / "journal")],
        )
        journal.record("research.fill_quality", summary={
            k: {m: v for m, v in result[k].items() if m != "fills"}
            for k in ("entries", "stops", "targets", "market_exits")
        } | {"unmatched": result["unmatched"],
             "worst_case_floor": result["worst_case_floor"]})
        return result
    if args.command == "regime-outcomes":
        from ..config import PROJECT_ROOT
        from ..lessons import extract_closed_trades
        from ..regime import (
            extract_quantities, load_benchmark_marks, regime_outcomes,
        )

        trades = extract_closed_trades(PROJECT_ROOT / "journal")
        result = regime_outcomes(
            trades,
            load_benchmark_marks(PROJECT_ROOT / "state" / "benchmark.jsonl"),
            extract_quantities(PROJECT_ROOT / "journal"),
        )
        journal.record("research.regime_outcomes", summary={
            b: {k: v for k, v in stats.items()
                if k not in ("rows", "unscored")}
            for b, stats in result["buckets"].items()
        } | {"n_closed": result["n_closed"]})
        return result
    if args.command == "golive-status":
        from datetime import date

        from ..config import PROJECT_ROOT
        from ..golive import golive_status
        from ..lessons import extract_closed_trades
        from ..regime import load_benchmark_marks

        n_closed = len(extract_closed_trades(PROJECT_ROOT / "journal"))
        result = golive_status(
            n_closed,
            load_benchmark_marks(PROJECT_ROOT / "state" / "benchmark.jsonl"),
            date.today(),
        )
        journal.record("research.golive_status", summary={
            "closed_trades": result["closed_trades"]["n"],
            "months_elapsed": result["months"]["elapsed"],
            "bot_measured": result["success_bar"]["bot"]["measured"],
            "benchmark_measured":
                result["success_bar"]["benchmark"]["measured"],
            "higher_ratio": result["success_bar"]["higher_ratio"],
            "ratios_rank": result["success_bar"]["ratios_rank"],
            "deepest_episode_pct":
                (result["bad_stretch"]["episodes"][0]["depth_pct"]
                 if result["bad_stretch"]["episodes"] else None),
        })
        return result
    if args.command == "tone-log":
        return _tone_log(args, journal)
    if args.command == "tone-outcomes":
        from ..config import PROJECT_ROOT
        from ..data.prices import fetch_history
        from ..forecast import load_jsonl
        from ..research import score_tone

        rows = load_jsonl(PROJECT_ROOT / "state" / "research" / "tone.jsonl")
        if not rows:
            return {"scored": 0, "pending": 0, "by_field": {},
                    "note": "no tone rows logged yet"}
        hist = fetch_history(sorted({r["symbol"] for r in rows}), period="6mo")
        result = score_tone(rows, hist)
        journal.record("research.tone_outcomes", scored=result["scored"],
                       pending=result["pending"],
                       verdict_ready=result["verdict_ready"])
        return result
    if args.command == "log-skip":
        return _log_skip(args, journal)
    if args.command == "backtest":
        return _backtest(config, journal, args)
    if args.command == "trim-compare":
        return _trim_compare(journal, args)
    if args.command == "wheel-screen":
        return _wheel_screen(args, journal)
    if args.command == "wheel-log":
        return _wheel_log(args, journal)
    if args.command == "wheel-advance":
        return _wheel_advance(args, journal)
    if args.command == "wheel-expire":
        return _wheel_expire(journal)
    if args.command == "wheel-cover":
        return _wheel_cover(journal)
    if args.command == "wheel-score":
        return _wheel_score(journal)
    if args.command == "signal-ingest":
        return _signal_ingest(journal, args)
    if args.command == "signal-log":
        return _signal_log(args, journal)
    if args.command == "signal-score":
        return _signal_score(journal)
    if args.command == "signal-stats":
        from ..signals import aggregate, load_jsonl

        scores = load_jsonl(_signal_paths()[1])
        if args.source:
            scores = [s for s in scores if s["source"] == args.source]
        return {"scored": len(scores), "by_source": aggregate(scores),
                "caveats": [
                    "alpha is measured from the NEXT session's close after "
                    "disclosure, never the price at the moment of the post",
                    "entries only — disclosure is asymmetric, so this asks "
                    "'did the entry predict drift', not 'does copying pay'",
                    "picking whose signals to follow is itself a selection "
                    "on a noisy track record",
                ]}
    if args.command == "lesson-pending":
        return _lesson_pending(config, journal)
    if args.command == "lesson-log":
        return _lesson_log(config, args, journal)
    if args.command == "lessons":
        from ..lessons import lessons_context, load_lessons

        lessons = load_lessons(_lessons_path())
        return {"count": len(lessons),
                "context": lessons_context(lessons, args.symbol),
                "lessons": lessons[-20:]}
    if args.command == "insider-outcomes":
        from ..config import PROJECT_ROOT
        from ..data.prices import fetch_history
        from ..research import extract_insider_rows, score_insider_outcomes

        ext = extract_insider_rows(PROJECT_ROOT / "journal")
        rows = ext["rows"]
        if not rows:
            return {"measured": 0, "pending": 0,
                    "unavailable": ext["unavailable"],
                    "note": "no enriched symbol-days in the journal yet"}
        history = fetch_history(sorted({r["symbol"] for r in rows}),
                                period="1y")
        result = score_insider_outcomes(rows, history)
        result["unavailable"] = ext["unavailable"]
        result["unavailable_symbol_days"] = ext["unavailable_symbol_days"]
        v = result["preregistered_verdict"]
        journal.record("research.insider_outcomes",
                       measured=result["measured"], pending=result["pending"],
                       unavailable=ext["unavailable"],
                       by_cluster=result["by_cluster"],
                       verdict=v["verdict"],
                       separation_pp=v["separation_pp"],
                       separation_after_best_drop_pp=v[
                           "separation_after_best_drop_pp"])
        return result
    if args.command == "skip-outcomes":
        from ..config import PROJECT_ROOT
        from ..data.prices import fetch_history
        from ..forecast import load_jsonl
        from ..research import score_skips

        skips = load_jsonl(PROJECT_ROOT / "state" / "research" / "skips.jsonl")
        if not skips:
            return {"scored": [], "pending": 0, "by_category": {}}
        history = fetch_history(sorted({s["symbol"] for s in skips}), period="3mo")
        result = score_skips(skips, history)
        # Stop-geometry counterfactual: raw forward return is the wrong unit
        # for a category defined by a wide stop (wide stop = fewer shares =
        # smaller R for the same % move). Replays those declines in R.
        from ..research import replay_stop_geometry_skips

        replay = replay_stop_geometry_skips(
            skips, history,
            int(config.strategy.get("max_hold_days", 15)))
        result["stop_geometry_replay"] = replay
        journal.record("research.skip_outcomes",
                       by_category=result["by_category"],
                       pending=result["pending"],
                       stop_geometry_replay={
                           k: v for k, v in replay.items() if k != "results"})
        return result
    raise ValueError(f"unknown data command {args.command!r}")


def _backtest(config, journal: Journal, args):
    from datetime import date

    from ..backtest import run_backtest
    from ..config import PROJECT_ROOT

    overrides = {}
    if args.min_move is not None:
        overrides["min_move_pct"] = args.min_move
    if args.min_volume_ratio is not None:
        overrides["min_volume_ratio"] = args.min_volume_ratio
    if args.min_surprise is not None:
        overrides["min_surprise_pct"] = args.min_surprise

    result = run_backtest(
        date.fromisoformat(args.start), date.fromisoformat(args.end),
        config.risk, PROJECT_ROOT / "state" / "backtest", overrides,
    )
    out = PROJECT_ROOT / "state" / "backtest" / (
        f"results-{args.start}-{args.end}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2))
    journal.record("research.backtest", range=result["range"],
                   params=result["params"], funnel=result["funnel"],
                   overall=result["overall"], by_year=result["by_year"])
    # full per-trade detail lives in the results file, not stdout
    return {k: v for k, v in result.items() if k != "trades"} | {
        "results_file": str(out)}


def _trim_compare(journal: Journal, args):
    """Every trim rule vs buy-and-hold, per symbol and averaged.

    Reports drawdown alongside return because they are the two halves of the
    real question: trimming a winner almost always COSTS return, so it is
    only justified if it buys enough risk reduction to be worth the price."""
    import statistics as stx

    from ..data.prices import fetch_history
    from ..trim import RULES, simulate

    syms = ([s.strip().upper() for s in args.symbols.split(",") if s.strip()]
            if args.symbols else _wheel_universe())
    period = "5y" if args.days > 730 else "2y"
    hist = fetch_history(syms, period=period)
    cutoff_days = args.days

    out, missing = {}, [s for s in syms if s not in hist]
    series = {}
    for s in syms:
        if s not in hist:
            continue
        c = hist[s]["Close"]
        c = c[c.index >= c.index[-1] - __import__("pandas").Timedelta(days=cutoff_days)]
        series[s] = [float(x) for x in c]

    for rule in RULES:
        per = {}
        for s, closes in series.items():
            if len(closes) < 30:
                continue
            r = simulate(s, closes, rule, start_shares=args.shares)
            per[s] = {"vs_hold_pct": r.vs_hold_pct, "max_dd_pct": r.max_drawdown_pct,
                      "hold_max_dd_pct": r.hold_max_drawdown_pct,
                      "trades": r.trades, "ending_shares": r.ending_shares,
                      "avg_cost_basis": r.avg_cost_basis,
                      "net_cost_basis": r.net_cost_basis}
        if not per:
            continue
        rets = [v["vs_hold_pct"] for v in per.values()]
        dds = [v["max_dd_pct"] for v in per.values()]
        holds = [v["hold_max_dd_pct"] for v in per.values()]
        out[rule] = {
            "mean_vs_hold_pct": round(stx.mean(rets), 2),
            "median_vs_hold_pct": round(stx.median(rets), 2),
            "beat_hold_count": sum(1 for x in rets if x > 0),
            "n_symbols": len(rets),
            "mean_max_dd_pct": round(stx.mean(dds), 2),
            "mean_hold_max_dd_pct": round(stx.mean(holds), 2),
            "mean_dd_saved_pts": round(stx.mean(holds) - stx.mean(dds), 2),
            "per_symbol": per,
        }
    result = {
        "symbols": list(series), "missing": missing, "window_days": cutoff_days,
        "benchmark": "buy-and-hold the same symbol (NOT VOO)",
        "rules": out,
        "caveats": [
            "basket chosen today = survivorship bias; buy-and-hold is flattered",
            "high-vol growth names are highly correlated — effective sample "
            "size is far below the symbol count",
            "results flip sign across windows; treat regime dependence as the "
            "finding, not as an edge",
            "lowering cost basis and maximising return are different "
            "objectives and conflict on a rising stock",
        ],
    }
    journal.record("research.trim_compare", symbols=list(series),
                   window_days=cutoff_days,
                   summary={k: {m: v[m] for m in
                                ("mean_vs_hold_pct", "beat_hold_count",
                                 "mean_dd_saved_pts")}
                            for k, v in out.items()})
    return result


def _signal_paths():
    from ..config import PROJECT_ROOT
    d = PROJECT_ROOT / "state" / "signals"
    return d / "signals.jsonl", d / "scores.jsonl"


def _signal_ingest(journal: Journal, args):
    """Pull disclosed stakes/holdings from EDGAR into the signal ledger.

    Everything is dated at the FILING date — the first moment the position
    was public. Anything earlier would credit us with knowledge no follower
    had, which is exactly how copy-trade backtests invent returns."""
    from datetime import date, datetime, timedelta, timezone

    from ..config import PROJECT_ROOT
    from ..edgar import (
        HOLDINGS_FORMS, STAKE_FORMS, WATCHLIST, holdings_13f, new_or_increased,
        recent_filings, subject_company, ticker_map,
    )
    from ..signals import (
        append_jsonl, load_jsonl, next_tradeable_session, signal_id,
    )

    since = date.today() - timedelta(days=args.days)
    spath, _ = _signal_paths()
    existing = {s["id"] for s in load_jsonl(spath)}
    tmap = ticker_map(PROJECT_ROOT / "state" / "signals" / "ticker_map.json")

    logged, skipped, unmapped, forms_seen = [], 0, [], set()

    if args.kind in ("stakes", "both"):
        for cik, label in WATCHLIST.items():
            for f in recent_filings(cik, STAKE_FORMS, since, forms_seen):
                subj = subject_company(f)
                if not subj:
                    unmapped.append({"filer": label, "form": f.form,
                                     "date": f.filing_date,
                                     "why": "subject company not parsed"})
                    continue
                name, subj_cik = subj
                # A filer disclosing about ITSELF (buybacks, subsidiary
                # structure) is not a signal about anyone's stock picking.
                if subj_cik == cik:
                    unmapped.append({"filer": label, "subject": name,
                                     "date": f.filing_date,
                                     "why": "self-filing, not a pick"})
                    continue
                # An AMENDMENT (/A) can report an increased, reduced, or
                # exited stake — the form alone does not say which. Calling
                # them all "buy" would have made two-thirds of the first
                # ingest directionally unknown. Only INITIAL 13D/13G filings
                # are unambiguous ("crossed 5%", i.e. accumulated). Parsing
                # amendment percentages is future work, not a guess.
                if f.form.strip().endswith("/A"):
                    unmapped.append({"filer": label, "subject": name,
                                     "date": f.filing_date,
                                     "why": "amendment — direction unknown "
                                            "without parsing the percentage"})
                    continue
                ticker = tmap.get(subj_cik)
                if not ticker:
                    # Not an exchange-listed operating company we can price.
                    unmapped.append({"filer": label, "subject": name,
                                     "date": f.filing_date,
                                     "why": "no ticker for CIK"})
                    continue
                source = f"stake_{label}"
                sid = signal_id(source, ticker, f.filing_date)
                if sid in existing:
                    skipped += 1
                    continue
                entry = {
                    "id": sid, "source": source, "symbol": ticker,
                    "direction": "buy", "signal_date": f.filing_date,
                    "actionable_date": next_tradeable_session(
                        date.fromisoformat(f.filing_date)).isoformat(),
                    "benchmark": "SPY",
                    "note": f"{f.form} on {name} by {f.filer} — INITIAL "
                            f">5% stake crossing, ~10d disclosure deadline",
                    "logged_at": datetime.now(timezone.utc).isoformat(
                        timespec="seconds"),
                }
                append_jsonl(spath, entry)
                existing.add(sid)
                logged.append({"source": source, "symbol": ticker,
                               "signal_date": f.filing_date, "subject": name})

    if args.kind in ("holdings", "both"):
        # 13F is the CONTROL arm: 45-day lag by construction. Expect ~zero
        # alpha; a large positive reading should discredit the instrument
        # before it flatters the strategy.
        for cik, label in WATCHLIST.items():
            fs = sorted(recent_filings(cik, HOLDINGS_FORMS, since),
                        key=lambda f: f.filing_date)
            for prev_f, curr_f in zip(fs, fs[1:]):
                prev, curr = holdings_13f(prev_f), holdings_13f(curr_f)
                if not curr:
                    unmapped.append({"filer": label, "date": curr_f.filing_date,
                                     "why": "13F table not parsed"})
                    continue
                for chg in new_or_increased(prev, curr):
                    unmapped.append({"filer": label, "issuer": chg["issuer"],
                                     "date": curr_f.filing_date,
                                     "why": "13F reports CUSIP; no free "
                                            "CUSIP->ticker map"})

    result = {
        "logged": len(logged), "already_present": skipped,
        "unmapped": len(unmapped),
        "signals": logged[:40],
        "unmapped_detail": unmapped[:20],
        "forms_seen": sorted(forms_seen)[:12],
        "note": "13D/G subject companies map exactly via CIK. 13F holdings "
                "report CUSIPs with no free ticker map, so they are counted "
                "as unmapped rather than guessed — an unmatched filing must "
                "never read as 'they bought nothing'.",
    }
    if not args.dry_run:
        journal.record("signals.ingested", logged=len(logged),
                       unmapped=len(unmapped), kind=args.kind)
    return result


def _signal_log(args, journal: Journal):
    """Record an external signal. The actionable date is DERIVED from the
    trading calendar, never taken from the payload — that number is the whole
    experiment's integrity and must not be suppliable by whoever logs it."""
    from datetime import date, datetime, timezone

    from ..signals import (
        append_jsonl, load_jsonl, next_tradeable_session, signal_id,
        validate_signal,
    )

    raw = sys.stdin.read() if args.signal == "-" else open(args.signal).read()
    payload = json.loads(raw)
    errs = validate_signal(payload)
    if errs:
        raise ValueError("invalid signal: " + "; ".join(errs))

    source = payload["source"].strip().lower()
    symbol = payload["symbol"].strip().upper()
    sid = signal_id(source, symbol, payload["signal_date"])
    spath, _ = _signal_paths()
    if any(s["id"] == sid for s in load_jsonl(spath)):
        raise ValueError(f"signal {sid} already logged — signals are "
                         "immutable, the first record stands")

    entry = {
        "id": sid, "source": source, "symbol": symbol,
        "direction": payload["direction"],
        "signal_date": payload["signal_date"],
        "actionable_date": next_tradeable_session(
            date.fromisoformat(payload["signal_date"])).isoformat(),
        "benchmark": (payload.get("benchmark") or "SPY").strip().upper(),
        "note": payload["note"].strip(),
        "logged_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    append_jsonl(spath, entry)
    journal.record("signals.logged", **entry)
    return {"logged": sid, "actionable_date": entry["actionable_date"],
            "benchmark": entry["benchmark"]}


def _signal_score(journal: Journal):
    from ..data.prices import fetch_history
    from ..signals import append_jsonl, load_jsonl, score_signal

    spath, scpath = _signal_paths()
    signals = load_jsonl(spath)
    done = {s["signal_id"] for s in load_jsonl(scpath)}
    pending = [s for s in signals if s["id"] not in done]
    if not pending:
        return {"scored": 0, "pending": 0, "total": len(signals)}

    syms = sorted({s["symbol"] for s in pending}
                  | {s.get("benchmark", "SPY") for s in pending})
    hist = fetch_history(syms, period="1y")

    scored, still = [], 0
    for sig in pending:
        df = hist.get(sig["symbol"])
        if df is None:
            still += 1
            continue
        row = score_signal(sig, df, hist.get(sig.get("benchmark", "SPY")))
        if row is None:
            still += 1          # no horizon elapsed yet; try again later
            continue
        append_jsonl(scpath, row)
        scored.append(row)
    journal.record("signals.scored", scored=len(scored), still_pending=still)
    return {"scored": len(scored), "pending": still, "results": scored}


def _lessons_path():
    from ..config import PROJECT_ROOT
    return PROJECT_ROOT / "state" / "research" / "lessons.jsonl"


def _benchmark_closer(config):
    """Returns close(date_str) -> benchmark close on/before that date, or
    None when the series is unavailable. One fetch, reused per call."""
    from datetime import date

    from ..data.prices import fetch_history

    bench = config.strategy.get("benchmark_symbol", "VOO")
    hist = fetch_history([bench], period="6mo").get(bench)

    def bench_close(d: str):
        if hist is None:
            return None
        day = date.fromisoformat(d)
        rows = hist[[ts.date() <= day for ts in hist.index]]
        return float(rows["Close"].iloc[-1]) if len(rows) else None

    return bench_close


def _lesson_pending(config, journal: Journal):
    """Closed trades awaiting a reflection, with realized outcome numbers.
    Deterministic; the brain writes the lesson text via lesson-log."""
    from ..config import PROJECT_ROOT
    from ..lessons import extract_closed_trades, load_lessons, outcome

    done = {l["id"] for l in load_lessons(_lessons_path())}
    closed = [t for t in extract_closed_trades(PROJECT_ROOT / "journal")
              if t.id not in done]
    if not closed:
        return {"pending": []}

    bench_close = _benchmark_closer(config)
    pending = []
    for t in closed:
        pending.append({
            "id": t.id, "symbol": t.symbol, "strategy": t.strategy,
            "placed_date": t.placed_date, "closed_date": t.closed_date,
            "entry_limit": t.entry_limit, "stop_loss": t.stop_loss,
            "take_profit": t.take_profit, "thesis": t.rationale,
            **outcome(t, bench_close(t.placed_date), bench_close(t.closed_date)),
        })
    journal.record("lessons.pending", count=len(pending),
                   ids=[p["id"] for p in pending])
    return {"pending": pending}


def _lesson_log(config, args, journal: Journal):
    from datetime import datetime, timezone

    from ..config import PROJECT_ROOT
    from ..forecast import append_jsonl
    from ..lessons import (
        extract_closed_trades, load_lessons, outcome, validate_lesson,
    )

    raw = sys.stdin.read() if args.lesson == "-" else open(args.lesson).read()
    payload = json.loads(raw)
    errs = validate_lesson(payload)
    if errs:
        raise ValueError("invalid lesson: " + "; ".join(errs))

    sym = payload["symbol"].upper()
    closed = {t.id: t for t in extract_closed_trades(PROJECT_ROOT / "journal")}
    matches = [t for t in closed.values()
               if t.symbol == sym and t.closed_date == payload["closed_date"]]
    if not matches:
        raise ValueError(
            f"no closed {sym} trade on {payload['closed_date']} in the journal "
            "— lessons must anchor to a real close (see lesson-pending)")
    t = matches[0]
    if any(l["id"] == t.id for l in load_lessons(_lessons_path())):
        raise ValueError(f"lesson for {t.id} already exists — lessons are "
                         "immutable, the first call stands")

    # Outcome numbers are computed here, never copied from the brain's
    # payload — the ledger must be trustworthy independent of the prose.
    bench_close = _benchmark_closer(config)
    o = outcome(t, bench_close(t.placed_date), bench_close(t.closed_date))
    entry = {
        "id": t.id, "symbol": sym, "strategy": t.strategy,
        "placed_date": t.placed_date, "closed_date": t.closed_date,
        "exit_kind": t.exit_kind, "r_multiple": o["r_multiple"],
        "return_pct": o["return_pct"],
        "alpha_pct": o["alpha_pct"],
        "thesis_held": payload["thesis_held"],
        "lesson": payload["lesson"].strip(),
        "logged_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    append_jsonl(_lessons_path(), entry)
    journal.record("lessons.logged", **entry)
    return {"logged": t.id, "thesis_held": entry["thesis_held"]}


def _tone_log(args, journal: Journal):
    """Structured earnings-tone fields for one candidate, entered or skipped.

    Immutable per symbol+date: the whole point is the reading made BEFORE the
    outcome was known, so a revision after the fact would poison the sample."""
    from datetime import date

    from ..config import PROJECT_ROOT
    from ..forecast import append_jsonl, load_jsonl
    from ..research import validate_tone

    raw = sys.stdin.read() if args.tone == "-" else open(args.tone).read()
    payload = json.loads(raw)
    errs = validate_tone(payload)
    if errs:
        raise ValueError("invalid tone record: " + "; ".join(errs))

    path = PROJECT_ROOT / "state" / "research" / "tone.jsonl"
    entry = {
        "symbol": payload["symbol"].upper(),
        "date": payload.get("date", date.today().isoformat()),
        "outcome": payload["outcome"],
        "guidance_direction": payload["guidance_direction"],
        "one_time_items": payload["one_time_items"],
        "backlog_rewrite": payload["backlog_rewrite"],
        "evidence": payload["evidence"].strip(),
    }
    key = (entry["symbol"], entry["date"])
    if any((r["symbol"], r["date"]) == key for r in load_jsonl(path)):
        raise ValueError(
            f"tone already logged for {entry['symbol']} on {entry['date']} — "
            "records are immutable; the reading made before the outcome was "
            "known is the measurement")
    append_jsonl(path, entry)
    journal.record("research.tone_logged", **entry)
    return {"logged": f"{entry['symbol']}-{entry['date']}",
            "outcome": entry["outcome"]}


def _log_skip(args, journal: Journal):
    from datetime import date

    from ..config import PROJECT_ROOT
    from ..forecast import append_jsonl
    from ..research import validate_skip

    raw = sys.stdin.read() if args.skip == "-" else open(args.skip).read()
    payload = json.loads(raw)
    errs = validate_skip(payload)
    if errs:
        raise ValueError("invalid skip: " + "; ".join(errs))
    entry = {
        "symbol": payload["symbol"].upper(),
        "date": payload.get("date", date.today().isoformat()),
        "category": payload["category"],
        "reason": payload["reason"],
    }
    if payload.get("entry") is not None:
        # Validated geometry: persist it, or the stop_geometry replay can
        # never accrue a "logged"-basis row (it fell back to reconstruction
        # for every skip before 2026-09-18 because these were dropped here).
        entry["entry"] = float(payload["entry"])
        entry["stop"] = float(payload["stop"])
    append_jsonl(PROJECT_ROOT / "state" / "research" / "skips.jsonl", entry)
    journal.record("research.skip_logged", **entry)
    return {"logged": f"{entry['symbol']}-{entry['date']}",
            "category": entry["category"]}


def _forecast_paths():
    from ..config import PROJECT_ROOT
    d = PROJECT_ROOT / "state" / "forecast"
    return d / "forecasts.jsonl", d / "scores.jsonl"


def _scan_upcoming(days: int, journal: Journal):
    from datetime import date, timedelta

    from ..data.earnings import (
        calendar_provenance, calendar_span, fetch_calendar_day,
    )
    from ..data.prices import fetch_history

    today = date.today()
    rows = []
    # One declared span, so the Yahoo source answers the whole look-ahead
    # from a single query when Nasdaq is not answering.
    with calendar_span(today, today + timedelta(days=days)):
        for offset in range(days + 1):
            d = today + timedelta(days=offset)
            if d.weekday() >= 5:
                continue
            for r in fetch_calendar_day(d):
                rows.append({
                    "symbol": r.symbol, "company": r.company,
                    "report_date": r.report_date, "timing": r.timing,
                    "eps_forecast": r.eps_forecast,
                    "num_estimates": r.num_estimates,
                    "market_cap": r.market_cap,
                    # The consensus a forecast is logged against comes
                    # from this row: say whose consensus it is.
                    "calendar_source": r.source,
                })
    provenance = calendar_provenance()
    # Enrich the biggest 30 by market cap with liquidity data.
    rows.sort(key=lambda r: r["market_cap"] or 0, reverse=True)
    top = [r["symbol"] for r in rows[:30]]
    history = fetch_history(top, period="1mo")
    for r in rows[:30]:
        df = history.get(r["symbol"])
        if df is not None and len(df) >= 5:
            r["last_close"] = round(float(df["Close"].iloc[-1]), 2)
            r["adv_dollar_20d"] = round(float((df["Close"] * df["Volume"]).mean()), 0)
            if r["market_cap"] and r["adv_dollar_20d"] > r["market_cap"]:
                # Same implausibility bound as scan-candidates: dollar ADV
                # above the whole market cap marks a distorted series
                # (IPST/SNYR 2026-09-17), not a liquid name.
                r["quality_flags"] = ["adv_exceeds_market_cap"]
    journal.record("forecast.scan_upcoming", count=len(rows),
                   calendar_source=provenance["source"],
                   calendar_fallback_reason=provenance["nasdaq_error"],
                   enriched=[r["symbol"] for r in rows[:30]])
    return {"count": len(rows),
            "calendar_source": provenance["source"],
            "calendar_fallback_reason": provenance["nasdaq_error"],
            "reporters": rows[:60]}


def _forecast_log(args, journal: Journal):
    from datetime import datetime, timezone

    from ..forecast import (
        Forecast, append_jsonl, forecast_id, load_jsonl, post_hoc_reason,
        validate_forecast,
    )
    from ..risk_gate import ET

    raw = sys.stdin.read() if args.forecast == "-" else open(args.forecast).read()
    payload = json.loads(raw)
    errs = validate_forecast(payload)
    if errs:
        raise ValueError("invalid forecast: " + "; ".join(errs))

    stale = post_hoc_reason(payload["report_date"], payload["timing"],
                            datetime.now(ET))
    if stale:
        raise ValueError(f"refusing to log a post-hoc forecast: {stale}")

    fpath, _ = _forecast_paths()
    fid = forecast_id(payload["symbol"], payload["report_date"])
    if any(f["id"] == fid for f in load_jsonl(fpath)):
        raise ValueError(
            f"forecast {fid} already exists — predictions are immutable, "
            "the first call stands"
        )
    consensus = payload.get("eps_consensus")
    if consensus is None:
        # Best-effort capture of the consensus basis while the calendar
        # row still exists; a lookup failure must never block the log.
        try:
            from datetime import date as _date

            from ..data.earnings import fetch_calendar_day
            sym = payload["symbol"].upper()
            for r in fetch_calendar_day(_date.fromisoformat(payload["report_date"])):
                if r.symbol == sym:
                    consensus = r.eps_forecast
                    break
        except Exception:
            consensus = None
    fc = Forecast(
        id=fid, symbol=payload["symbol"].upper(),
        made_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        report_date=payload["report_date"], timing=payload["timing"],
        tier=payload["tier"], eps_call=payload["eps_call"],
        reaction_call=payload.get("reaction_call"),
        confidence=float(payload["confidence"]),
        reasoning=payload["reasoning"],
        eps_consensus=None if consensus is None else float(consensus),
    )
    from dataclasses import asdict
    append_jsonl(fpath, asdict(fc))
    journal.record("forecast.logged", **asdict(fc))
    return {"logged": fid, "tier": fc.tier}


def _forecast_score(journal: Journal):
    from datetime import date, datetime, timezone

    from ..data.earnings import (
        calendar_provenance, fetch_calendar_day, reported_surprise,
    )
    from ..data.prices import fetch_history, reaction_metrics
    from ..forecast import (
        append_jsonl, awaiting_actuals, load_jsonl, score_forecast,
    )

    fpath, spath = _forecast_paths()
    forecasts = load_jsonl(fpath)
    scored_ids = {s["forecast_id"] for s in load_jsonl(spath)}
    today = date.today()
    due = [f for f in forecasts
           if f["id"] not in scored_ids
           and date.fromisoformat(f["report_date"]) <= today]
    if not due:
        return {"scored": 0, "pending_future": len(forecasts) - len(scored_ids)}

    calendar_cache: dict[str, dict] = {}
    history = fetch_history(sorted({f["symbol"] for f in due}), period="1mo")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    results, still_pending = [], 0
    for f in due:
        rdate = date.fromisoformat(f["report_date"])
        key = f["report_date"]
        if key not in calendar_cache:
            calendar_cache[key] = {
                r.symbol: r for r in fetch_calendar_day(rdate)
            }
        report = calendar_cache[key].get(f["symbol"])
        surprise = report.surprise_pct if report else None
        if surprise is None and report and report.eps_actual is not None \
                and report.eps_forecast:
            surprise = (100.0 * (report.eps_actual - report.eps_forecast)
                        / abs(report.eps_forecast))
        if surprise is None:
            # The day-rows are a pre-print source; actuals may never be
            # backfilled (DSGX/LPTH 2026-09-10 burned as "unknown" on real
            # prints). Ask the per-symbol history before the grace window
            # can burn the leg. The consensus captured at log time (or the
            # still-live calendar row) covers Yahoo's missing estimates on
            # single-analyst names (NB 2026-09-11).
            basis = f.get("eps_consensus")
            if basis is None and report is not None:
                basis = report.eps_forecast
            surprise = reported_surprise(f["symbol"], rdate,
                                         fallback_estimate=basis)

        df = history.get(f["symbol"])
        reaction = (reaction_metrics(f["symbol"], df, rdate, f["timing"])
                    if df is not None else None)
        move = reaction.move_pct if reaction else None

        # Owner ruling 2026-10-27 (manager ask 10-22): 5 -> 10 days. The
        # actuals feed lags on foreign ADRs / thin-coverage names (IBN,
        # HUBG, NB, ANAB, RCBC); ~10% of rows burned as "unknown" inside
        # 5 days. Changes which rows become measurable, never how any
        # verdict reads them (verdicts count known-actual rows only).
        grace_expired = (today - rdate).days > FORECAST_GRACE_DAYS
        if awaiting_actuals(surprise, move, grace_expired):
            still_pending += 1  # a leg is still unpublished; retry next run
            continue
        entry = score_forecast(f, surprise, move, now)
        append_jsonl(spath, entry)
        results.append({k: entry[k] for k in
                        ("forecast_id", "eps_correct", "reaction_correct",
                         "eps_actual", "reaction_actual", "scorable")})
    # A row's surprise is graded against ITS source's consensus. While
    # Yahoo stands in for Nasdaq the two can sit a cent apart, enough to
    # flip a marginal call, so the record says which calendar graded.
    calendar_source = calendar_provenance()["source"]
    journal.record("forecast.scored", scored=len(results),
                   awaiting_actuals=still_pending,
                   calendar_source=calendar_source, results=results)
    return {"scored": len(results), "awaiting_actuals": still_pending,
            "calendar_source": calendar_source, "results": results}


# -- wheel book ----------------------------------------------------------------

def _wheel_wednesday_guard(command: str, now_et=None):
    """The wheel book is a WEEKLY Wednesday task; the cadence and the
    two-cycles-per-week cap both assume exactly one run per week. On
    2026-09-24 (a Thursday) the brain misread the weekday and ran the full
    book a day late, doubling that week's openings. The prompt alone cannot
    hold the line when the brain's own weekday arithmetic is the thing that
    failed, so mutating wheel commands self-enforce here (same pattern as
    benchmark-mark's preclose-only refusal). Unset AUTOSWING_WINDOW
    (manual/owner invocation) is allowed on any day."""
    import datetime as dt
    import os
    from zoneinfo import ZoneInfo

    window = os.environ.get("AUTOSWING_WINDOW", "")
    if not window:
        return
    if now_et is None:
        now_et = dt.datetime.now(ZoneInfo("America/New_York"))
    if now_et.weekday() != 2:  # Monday=0 .. Wednesday=2
        raise ValueError(
            f"{command} runs Wednesdays only (weekly wheel book); today is "
            f"{now_et.strftime('%A')} ET — skip the wheel book entirely today"
        )


def _wheel_paths():
    from ..config import PROJECT_ROOT

    d = PROJECT_ROOT / "state" / "wheel"
    return d / "cycles.jsonl", d / "screens.jsonl"


def _wheel_universe():
    """The standing candidate list. Kept in config/ and owner-editable so the
    universe is STABLE: re-picking names every week would let the screen drift
    toward whatever happens to look good that week, which is selection bias
    wearing a screen's clothes."""
    from ..config import PROJECT_ROOT

    path = PROJECT_ROOT / "config" / "wheel-universe.txt"
    if not path.exists():
        raise ValueError(f"no universe file at {path}; pass symbols explicitly")
    syms = []
    for line in path.read_text().splitlines():
        line = line.split("#")[0].strip().upper()
        if line:
            syms.append(line)
    if not syms:
        raise ValueError(f"{path} lists no symbols")
    return syms


def _wheel_expire(journal: Journal):
    """Resolve expired contracts from the settled close of the expiry day."""
    _wheel_wednesday_guard("wheel-expire")
    import datetime as dt

    from ..data.prices import fetch_history
    from ..wheel import advance, due_for_expiry, load_jsonl, resolve_expiry, write_jsonl

    cpath, _ = _wheel_paths()
    cycles = load_jsonl(cpath)
    today = dt.date.today()
    due = due_for_expiry(cycles, today)
    if not due:
        return {"resolved": 0, "cycles": len(cycles)}

    hist = fetch_history(sorted({c["symbol"] for c in due}), period="3mo")
    resolved, unresolved = [], []
    for c in due:
        exp = c["expiry"] if c["status"] == "csp_open" else c["call_expiry"]
        df = hist.get(c["symbol"])
        close = None
        if df is not None and len(df):
            rows = [(ts.date(), float(v)) for ts, v in zip(df.index, df["Close"])
                    if ts.date() <= dt.date.fromisoformat(exp)]
            if rows and rows[-1][0] == dt.date.fromisoformat(exp):
                close = round(rows[-1][1], 4)
        if close is None:
            # No settled close is "we do not know yet", never "it lapsed".
            unresolved.append({"id": c["id"], "expiry": exp,
                               "why": "no settled close for expiry date"})
            continue
        event, leg = resolve_expiry(c, close)
        idx = next(i for i, x in enumerate(cycles) if x["id"] == c["id"])
        cycles[idx] = advance(cycles[idx], event, exp, price=close)
        resolved.append({"id": c["id"], "leg": leg, "event": event,
                         "close": close, "status": cycles[idx]["status"]})

    if resolved:
        write_jsonl(cpath, cycles)
    journal.record("wheel.expired", resolved=len(resolved),
                   unresolved=len(unresolved), detail=resolved,
                   unresolved_detail=unresolved)
    return {"resolved": len(resolved), "detail": resolved,
            "unresolved": unresolved, "cycles": len(cycles)}


def _wheel_cover(journal: Journal):
    """Write a call against each assigned cycle. Deterministic: an assigned
    cycle left uncovered stalls the book exactly as an unresolved expiry
    does, and neither should depend on anyone remembering."""
    _wheel_wednesday_guard("wheel-cover")
    import datetime as dt

    from ..data.options import call_rows
    from ..wheel import (
        advance, load_jsonl, net_basis, select_call_strike, write_jsonl,
    )

    cpath, _ = _wheel_paths()
    cycles = load_jsonl(cpath)
    today = dt.date.today()
    covered, skipped = [], []

    for i, c in enumerate(cycles):
        if c["status"] != "assigned":
            continue
        floor = net_basis(c)
        expiry, rows = call_rows(c["symbol"], today)
        if not rows:
            skipped.append({"id": c["id"], "why": "no call chain in window"})
            continue
        pick = select_call_strike(rows, floor)
        if pick is None:
            # Holding uncovered is the correct outcome, not a failure: the
            # stock is far enough below basis that every liquid call would
            # lock in the loss.
            skipped.append({"id": c["id"], "why": "no liquid strike at or "
                            f"above net basis {floor}", "net_basis": floor})
            continue
        cycles[i] = advance(c, "sell_call", today.isoformat(),
                            premium=pick["bid"], strike=pick["strike"],
                            expiry=expiry)
        covered.append({"id": c["id"], "call_strike": pick["strike"],
                        "expiry": expiry, "premium": pick["bid"],
                        "net_basis": floor})

    if covered:
        write_jsonl(cpath, cycles)
    journal.record("wheel.covered", covered=len(covered),
                   skipped=len(skipped), detail=covered,
                   skipped_detail=skipped)
    return {"covered": len(covered), "detail": covered, "uncovered": skipped}


def _wheel_screen(args, journal: Journal):
    """Screen cash-secured puts and persist the snapshot.

    The snapshot is the point: yfinance has no option history, so a quote not
    written down today is gone tomorrow. Persisting every screen builds the
    IV-vs-subsequent-realized record that no free backtest can supply.
    """
    import datetime as dt

    from ..data.options import fetch_put_quotes
    from ..wheel import append_jsonl, screen

    syms = ([s.strip().upper() for s in args.symbols.split(",") if s.strip()]
            if args.symbols else _wheel_universe())
    quotes, skipped = fetch_put_quotes(
        syms, args.collateral_cap, dte_min=args.dte_min, dte_max=args.dte_max)
    result = screen(quotes, args.collateral_cap)
    result["skipped"] = skipped
    result["collateral_cap"] = args.collateral_cap

    _, spath = _wheel_paths()
    stamp = dt.date.today().isoformat()
    for row in result["all"]:
        append_jsonl(spath, {"screened_on": stamp, **row})

    journal.record("wheel.screened", evaluated=result["evaluated"],
                   passing=result["passing"], skipped=len(skipped),
                   rejection_tally=result["rejection_tally"],
                   candidates=[c["symbol"] for c in result["candidates"]])
    if not args.all:
        result.pop("all", None)
    return result


def _wheel_log(args, journal: Journal):
    _wheel_wednesday_guard("wheel-log")
    from datetime import datetime, timezone

    from ..wheel import (
        append_jsonl, cycle_id, load_jsonl, validate_cycle,
    )

    raw = sys.stdin.read() if args.cycle == "-" else open(args.cycle).read()
    payload = json.loads(raw)
    errs = validate_cycle(payload)
    if errs:
        raise ValueError("invalid cycle: " + "; ".join(errs))

    symbol = payload["symbol"].strip().upper()
    cid = cycle_id(symbol, payload["opened"], float(payload["strike"]))
    cpath, _ = _wheel_paths()
    existing = load_jsonl(cpath)
    if any(c["id"] == cid for c in existing):
        raise ValueError(f"cycle {cid} already open")
    # One live cycle per symbol. A weekly screen will keep surfacing the same
    # name while its vol stays rich, and stacking cycles in one symbol would
    # inflate the sample without adding information -- forty cycles that are
    # really four names is not n=40, and the verdict threshold assumes it is.
    from ..wheel import TERMINAL

    live = next((c for c in existing
                 if c["symbol"] == symbol and c["status"] not in TERMINAL), None)
    if live:
        raise ValueError(
            f"{symbol} already has a live cycle ({live['id']}, {live['status']}); "
            "one live cycle per symbol keeps the sample independent")

    contracts = int(payload.get("contracts", 1))
    entry = {
        "id": cid, "symbol": symbol, "status": "csp_open",
        "opened": payload["opened"], "strike": float(payload["strike"]),
        "expiry": payload["expiry"],
        "premium_received": float(payload["premium_received"]),
        "spot_at_open": float(payload["spot_at_open"]),
        "collateral": float(payload["strike"]) * 100 * contracts,
        "contracts": contracts, "shares": 0,
        "call_strike": None, "call_expiry": None,
        "closed": None, "exit_price": None, "legs": [],
        "note": payload["note"].strip(),
        "logged_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    append_jsonl(cpath, entry)
    journal.record("wheel.cycle_opened", **{k: entry[k] for k in
                   ("id", "symbol", "strike", "expiry", "premium_received",
                    "spot_at_open", "collateral")})
    return {"opened": cid, "collateral": entry["collateral"],
            "net_cost_basis_if_assigned": round(
                entry["strike"] - entry["premium_received"], 4)}


def _wheel_advance(args, journal: Journal):
    _wheel_wednesday_guard("wheel-advance")
    from ..wheel import advance, load_jsonl, write_jsonl

    cpath, _ = _wheel_paths()
    cycles = load_jsonl(cpath)
    idx = next((i for i, c in enumerate(cycles) if c["id"] == args.cycle_id), None)
    if idx is None:
        raise ValueError(f"no cycle {args.cycle_id}")

    cycles[idx] = advance(cycles[idx], args.event, args.on, price=args.price,
                          premium=args.premium, strike=args.strike,
                          expiry=args.expiry)
    write_jsonl(cpath, cycles)
    journal.record("wheel.advanced", cycle_id=args.cycle_id, event=args.event,
                   on=args.on, status=cycles[idx]["status"])
    return {"id": args.cycle_id, "status": cycles[idx]["status"],
            "event": args.event}


def _wheel_score(journal: Journal):
    from ..data.options import option_mark
    from ..data.prices import fetch_history
    from ..wheel import TERMINAL, load_jsonl, score_book

    cpath, _ = _wheel_paths()
    cycles = load_jsonl(cpath)
    live = [c for c in cycles if c["status"] not in TERMINAL]
    open_syms = sorted({c["symbol"] for c in live})
    marks = {}
    if open_syms:
        hist = fetch_history(open_syms, period="1mo")
        for s in open_syms:
            df = hist.get(s)
            if df is not None and len(df):
                marks[s] = round(float(df["Close"].iloc[-1]), 4)
    # An open short option is a liability; mark it at the ask or report the
    # cycle as pending rather than booking the premium as if already earned.
    omarks = {}
    for c in live:
        if c["status"] == "csp_open":
            m = option_mark(c["symbol"], c["expiry"], c["strike"], "put")
        elif c["status"] == "cc_open":
            m = option_mark(c["symbol"], c["call_expiry"], c["call_strike"], "call")
        else:
            m = None
        if m is not None:
            omarks[c["id"]] = m
    result = score_book(cycles, marks, omarks)
    journal.record("wheel.scored", n_cycles=result["n_cycles"],
                   n_closed=result["n_closed"],
                   vs_hold_usd=result.get("vs_hold_usd"),
                   verdict=result.get("verdict"))
    return result


# -- completed-session entry counterfactual ------------------------------------

def _entry_counterfactual(journal: Journal):
    """Replay live trades under the mechanical completed-session rule.

    Each trade's reaction day is reconstructed the way the scanner found it:
    the Nasdaq calendar row on or before the entry, then reaction_metrics.
    A calendar FETCH FAILURE is kept distinct from "no report in the
    calendar" -- the first is our problem, the second is a fact about the
    trade, and only one of them should ever read as a quiet result."""
    from datetime import date, timedelta

    from ..backtest import cached_calendar_day
    from ..calendar import is_trading_day
    from ..config import PROJECT_ROOT
    from ..data.prices import fetch_history, reaction_metrics
    from ..research import compare_entry_rule, extract_live_trades, find_report

    trades = extract_live_trades(PROJECT_ROOT / "journal")
    history = fetch_history(sorted({t.symbol for t in trades}), period="6mo")
    cache = PROJECT_ROOT / "state" / "backtest" / "calendar"
    memo: dict = {}
    failed: set = set()

    def reports_for_day(day):
        if day not in memo:
            if not is_trading_day(day):
                memo[day] = []
            else:
                try:
                    memo[day] = cached_calendar_day(day, cache)
                except Exception:
                    failed.add(day)
                    memo[day] = []
        return memo[day]

    from ..data.earnings import earnings_stamps
    from ..research import resolve_reaction_day

    stamp_memo: dict = {}
    stamp_failed: set = set()

    def stamps_for(symbol):
        if symbol not in stamp_memo:
            try:
                stamp_memo[symbol] = earnings_stamps(symbol)
            except Exception:
                stamp_failed.add(symbol)
                stamp_memo[symbol] = []
        return stamp_memo[symbol]

    reactions = {}
    for t in trades:
        key = f"{t.symbol}-{t.entry_date}"
        df = history.get(t.symbol)
        if df is None:
            continue
        entry_d = date.fromisoformat(t.entry_date)
        # Calendar heuristic is computed as the fallback, and only trusted
        # where the timestamped route has nothing to say.
        heuristic = None
        rep = find_report(t.symbol, entry_d, reports_for_day)
        if rep is not None:
            rx = reaction_metrics(t.symbol, df,
                                  date.fromisoformat(rep.report_date), rep.timing)
            if rx is not None:
                heuristic = {"reaction_date": rx.reaction_date,
                             "alt_day_date": rx.alt_day_date}
        resolved = resolve_reaction_day(entry_d, stamps_for(t.symbol),
                                        heuristic, is_trading_day)
        if "unresolved" in resolved:
            lookback = {entry_d - timedelta(days=i) for i in range(11)}
            if t.symbol in stamp_failed or lookback & failed:
                resolved = {"unresolved": "a timing source failed to fetch: "
                            + resolved["unresolved"]}
        reactions[key] = resolved

    result = compare_entry_rule(trades, history, reactions)
    result["calendar_days_failed"] = sorted(d.isoformat() for d in failed)
    result["stamp_fetch_failed"] = sorted(stamp_failed)
    sources: dict = {}
    for rx in reactions.values():
        k = rx.get("source", "unresolved")
        sources[k] = sources.get(k, 0) + 1
    result["reaction_sources"] = sources
    journal.record("research.entry_counterfactual",
                   verdict=result["verdict"], reasons=result.get("reasons"),
                   verdict_sample=result["verdict_sample"],
                   all_scorable=result["all_scorable"],
                   unscorable=len(result["unscorable"]))
    return result


def _t_stat(rs: list[float]):
    if len(rs) < 2:
        return None
    m = sum(rs) / len(rs)
    var = sum((r - m) ** 2 for r in rs) / (len(rs) - 1)
    return round(m / (var / len(rs)) ** 0.5, 2) if var else None


def _backtest_short(config, journal: Journal, args):
    """Short-side mirror of the skeleton and its pre-registered verdict.
    The long skeleton on the same range rides along for comparison only."""
    from datetime import date

    from ..backtest import (
        SHORT_BORROW_ANNUAL_PCT, aggregate, aggregate_by_year, net_of_borrow,
        run_backtest, short_verdict,
    )
    from ..config import PROJECT_ROOT

    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    root = PROJECT_ROOT / "state" / "backtest"
    seen: set[str] = set()

    def progress(day, n_trades):
        month = day.strftime("%Y-%m")
        if month not in seen:        # stderr: stdout stays one JSON document
            seen.add(month)
            print(f"[backtest-short] {month}: {n_trades} trades so far",
                  file=sys.stderr, flush=True)

    short = run_backtest(start, end, config.risk, root, {"side": "short"},
                         progress=progress)
    verdict = short_verdict(short)
    long_ = run_backtest(start, end, config.risk, root)

    keys = ("n", "hit_rate", "avg_r", "total_r", "avg_days_held")

    def at_fee(pct):
        net = net_of_borrow(short["trades"], pct)
        a = aggregate(net)
        return {**{k: a.get(k) for k in keys},
                "t_stat_avg_r": _t_stat([t["r_multiple"] for t in net]),
                "total_r_by_year": {y: v["total_r"] for y, v in
                                    aggregate_by_year(net).items()}}

    # Only the registered fee is judged; 0% and 25% bracket it for reading.
    sensitivity = {f"{pct:g}pct_per_year": at_fee(pct)
                   for pct in (0.0, SHORT_BORROW_ANNUAL_PCT, 25.0)}
    long_summary = {
        **{k: long_["overall"].get(k) for k in keys},
        "t_stat_avg_r": _t_stat([t["r_multiple"] for t in long_["trades"]]),
        "total_r_by_year": {y: v["total_r"]
                            for y, v in long_["by_year"].items()},
    }
    out = root / f"short-{args.start}-{args.end}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"verdict": verdict, "short": short,
                               "long_skeleton": long_}, indent=1))
    journal.record("research.backtest_short", range=[args.start, args.end],
                   verdict=verdict, short_overall=short["overall"],
                   short_funnel=short["funnel"],
                   long_overall=long_["overall"])
    return {
        "verdict": verdict,
        "short_exit_reasons": short["overall"].get("exit_reasons"),
        "short_by_borrow_fee": sensitivity,
        "long_skeleton_same_range": long_summary,
        "funnel": {"short": short["funnel"], "long": long_["funnel"]},
        "note": "only the short skeleton net of the registered fee is "
                "judged; the fee sensitivity and the long skeleton are "
                "descriptive. A pass is a case for the OWNER to consider a "
                "zero-capital short SHADOW book -- never a live short, "
                "never a gate change.",
        "results_file": str(out),
    }


def _backtest_confirm(config, journal: Journal, args):
    """Skeleton vs delay vs confirm on identical cached history."""
    from datetime import date

    from ..backtest import confirm_verdict, delay_verdict, run_backtest
    from ..config import PROJECT_ROOT

    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    root = PROJECT_ROOT / "state" / "backtest"
    runs = {mode: run_backtest(start, end, config.risk, root,
                               {"entry_mode": mode})
            for mode in ("skeleton", "delay", "confirm")}
    registered = getattr(args, "registered", "confirm")
    verdict = (delay_verdict(runs["skeleton"], runs["delay"])
               if registered == "delay"
               else confirm_verdict(runs["skeleton"], runs["confirm"]))
    verdict["registered_variant"] = registered

    def t_stat(trades):
        rs = [t["r_multiple"] for t in trades]
        if len(rs) < 2:
            return None
        m = sum(rs) / len(rs)
        var = sum((r - m) ** 2 for r in rs) / (len(rs) - 1)
        return round(m / (var / len(rs)) ** 0.5, 2) if var else None

    summary = {mode: {"overall": r["overall"], "by_year": r["by_year"],
                      "t_stat_avg_r": t_stat(r["trades"]),
                      "skips": r["funnel"]["skips"]}
               for mode, r in runs.items()}
    out = root / f"{registered}-{args.start}-{args.end}.json"
    out.write_text(json.dumps({"verdict": verdict, "runs": runs}, indent=1))
    journal.record("research.backtest_confirm", range=[args.start, args.end],
                   verdict=verdict,
                   overall={m: s["overall"] for m, s in summary.items()})
    return {"verdict": verdict, "summary": summary,
            "funnel": {m: {k: v for k, v in r["funnel"].items() if k != "skips"}
                       for m, r in runs.items()},
            "note": f"only the '{registered}' variant is judged; the other "
                    "variant is descriptive and cannot change the verdict",
            "results_file": str(out)}
