"""Command-line tool surface. Every command prints a single JSON document.

This is what the scheduled agent calls; humans can run the same commands
to see exactly what the agent sees. Handlers live in commands/ (trading,
shadow, research); this module owns the argparse surface, routing, the
watchdog, and the JSON envelope.
"""

import argparse
import json
import sys

from .broker import Broker
from .config import load_config
from .journal import Journal

# Commands that never touch the broker connection.
DATA_COMMANDS = (
    "scan-candidates", "next-earnings", "scan-movers",
    "shadow-mark", "shadow-status", "scan-upcoming",
    "forecast-log", "forecast-score", "forecast-stats",
    "exit-counterfactuals", "log-skip", "skip-outcomes", "insider-outcomes",
    "regime-outcomes", "fill-quality", "golive-status",
    "backtest", "lesson-pending", "lesson-log", "lessons", "trim-compare",
    "signal-log", "signal-score", "signal-stats", "signal-ingest",
    "tone-log", "tone-outcomes",
    "wheel-screen", "wheel-log", "wheel-advance", "wheel-score",
    "wheel-expire", "wheel-cover",
    "entry-counterfactual", "backtest-confirm", "backtest-short",
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="autoswing")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("get-account", help="Account summary (net liq, cash, PnL)")
    sub.add_parser("get-positions", help="Open positions and working orders")

    q = sub.add_parser(
        "get-quote",
        help="IB quote (15-min delayed on paper) plus a fresh Yahoo "
             "price, each with its age, and a reference_price")
    q.add_argument("symbol")

    b = sub.add_parser(
        "place-bracket-order",
        help="Entry + stop-loss + take-profit as one atomic bracket",
    )
    b.add_argument("symbol")
    b.add_argument("action", choices=["BUY", "SELL"])
    b.add_argument("quantity", type=int)
    b.add_argument("--entry", type=float, required=True, help="entry limit price")
    b.add_argument("--stop", type=float, required=True, help="stop-loss price")
    b.add_argument("--target", type=float, required=True, help="take-profit price")

    c = sub.add_parser("cancel-order", help="Cancel a working order by id")
    c.add_argument("order_id", type=int)

    f = sub.add_parser(
        "flatten-all", help="EMERGENCY: cancel all orders, close all positions"
    )
    f.add_argument(
        "--i-am-sure", action="store_true",
        help="required acknowledgement that this closes everything",
    )

    sub.add_parser("smoke-test", help="Phase 0 exit test against the paper account")

    p = sub.add_parser(
        "propose-trade",
        help="Submit a trade proposal JSON through the risk gate; places the "
        "bracket only if every rule passes. This is the agent's ONLY entry path.",
    )
    p.add_argument(
        "proposal", help="path to proposal JSON file, or '-' to read stdin"
    )
    p.add_argument(
        "--dry-run", action="store_true",
        help="evaluate the gate but never place the order",
    )

    sub.add_parser("gate-status", help="Virtual equity, HWM, drawdown, kill switch")

    r = sub.add_parser(
        "gate-reset",
        help="HUMAN ONLY: clear a tripped kill switch and re-anchor equity",
    )
    r.add_argument("--i-am-sure", action="store_true")

    s = sub.add_parser(
        "scan-candidates",
        help="PEAD scan: recent reporters -> reaction metrics -> floors",
    )
    s.add_argument("--days-back", type=int, default=3)
    s.add_argument("--min-move", type=float, default=3.0,
                   help="min abs reaction move %% to qualify")

    n = sub.add_parser(
        "next-earnings", help="Next scheduled report date for a symbol (or 'unknown')"
    )
    n.add_argument("symbol")

    m = sub.add_parser(
        "manage-positions",
        help="Deterministic exits: time-box, pre-earnings, unverifiable earnings",
    )
    m.add_argument(
        "--enforce", action="store_true",
        help="actually close positions flagged for exit (default: report only)",
    )

    sub.add_parser(
        "benchmark-mark",
        help="Record today's virtual equity vs the benchmark (VOO) close",
    )

    sub.add_parser(
        "recent-fills", help="Today's executions (entries, stops, targets)"
    )

    jn = sub.add_parser(
        "journal-note", help="Append a free-form note (e.g. the brain's digest)"
    )
    jn.add_argument("note")

    sub.add_parser(
        "reconcile",
        help="Orphan-order guard: verify position/order consistency. Mode "
        "(shadow/enforce) comes from config and is human-only.",
    )

    mv = sub.add_parser(
        "scan-movers",
        help="v2 shadow: big movers NOT explained by recent earnings",
    )
    mv.add_argument("--min-move", type=float, default=5.0)

    sp = sub.add_parser(
        "shadow-propose",
        help="v2 shadow: run a proposal through the real gate, open a "
        "VIRTUAL position if approved. Never places orders.",
    )
    sp.add_argument("proposal", help="proposal JSON path, or '-' for stdin")
    sp.add_argument(
        "--wide", action="store_true",
        help="wide-PEAD measurement ledger: capacity gate rules become "
        "informational, quantity standardized to a fixed notional, "
        "separate book/ledger. Strategy-definition rules still block.",
    )

    sub.add_parser(
        "shadow-mark",
        help="shadow books: mark virtual positions vs real prices, close on "
        "stop/target/timebox (preclose task; covers v2 and wide-PEAD)",
    )

    sub.add_parser("shadow-status",
                   help="shadow books: open positions + ledger stats "
                   "(v2 and wide-PEAD)")

    su = sub.add_parser(
        "scan-upcoming",
        help="forecast exp: who reports in the next N days (consensus, timing)",
    )
    su.add_argument("--days", type=int, default=2)

    fl = sub.add_parser(
        "forecast-log",
        help="forecast exp: record an immutable pre-print prediction",
    )
    fl.add_argument("forecast", help="forecast JSON path, or '-' for stdin")

    sub.add_parser(
        "forecast-score",
        help="forecast exp: score pending predictions against actuals (preclose)",
    )

    sub.add_parser("forecast-stats", help="forecast exp: hit rates + calibration by tier")

    sub.add_parser(
        "exit-counterfactuals",
        help="research: replay all live entries under alternative exit rules",
    )

    sub.add_parser(
        "fill-quality",
        help="research: fill prices vs approved entry/stop/target prices "
        "across the journal — the paper-to-live slippage baseline",
    )

    ls = sub.add_parser(
        "log-skip",
        help="research: record a considered-but-skipped candidate (structured)",
    )
    ls.add_argument("skip", help="skip JSON path, or '-' for stdin")

    tl = sub.add_parser(
        "tone-log",
        help="research: record structured earnings-tone fields for a "
        "candidate (guidance_direction/one_time_items/backlog_rewrite). "
        "Measurement only — log entries AND skips.",
    )
    tl.add_argument("tone", help="tone JSON path, or '-' for stdin")

    sub.add_parser(
        "tone-outcomes",
        help="research: 15d forward drift grouped by each tone field value",
    )

    sub.add_parser(
        "skip-outcomes",
        help="research: what skipped candidates did next, by skip category",
    )

    sub.add_parser(
        "insider-outcomes",
        help="research: fwd-15d drift of enriched candidates by Form 4 "
        "cluster flag and notional bucket (instrument #8; pre-registered "
        "verdict at n>=100 unique symbol-days, closed to revision)",
    )

    sub.add_parser(
        "regime-outcomes",
        help="research: closed live trades bucketed by tape at entry "
        "(stressed = VIX >= 25 or SPY <= -4%% vs 20dma, calm, untagged; "
        "backlog #6, registered 2026-11-20, owner-approved 2026-11-24; "
        "descriptive only, no pass bar, buckets closed to revision)",
    )

    sub.add_parser(
        "golive-status",
        help="scaling-gate read vs the terms written in PLAN.md section 2 "
        "(closed trades /100, months /6, return-per-unit-drawdown vs VOO, "
        "drawdown episodes vs the 15%% kill limit; backlog #16, registered "
        "2026-12-01, closed to revision; read-only, no go/no-go computed)",
    )

    bt = sub.add_parser(
        "backtest",
        help="research: replay the mechanical PEAD skeleton over historical "
        "earnings (heavy on first run; caches to state/backtest). Results "
        "carry survivorship/timing/judgment caveats — never quote as "
        "expected live performance.",
    )
    bt.add_argument("--start", required=True, help="YYYY-MM-DD")
    bt.add_argument("--end", required=True, help="YYYY-MM-DD")
    bt.add_argument("--min-move", type=float, default=None,
                    help="reaction move floor, pct (default 5.0)")
    bt.add_argument("--min-volume-ratio", type=float, default=None,
                    help="reaction volume ratio floor (default 2.0)")
    bt.add_argument("--min-surprise", type=float, default=None,
                    help="EPS surprise floor, pct (default 5.0)")

    tc = sub.add_parser(
        "trim-compare",
        help="research: concentrated-position trim rules vs BUY-AND-HOLD of "
        "the same name (return AND drawdown). Measurement only — no orders.",
    )
    tc.add_argument("symbols", help="comma-separated, e.g. CRDO,RKLB,MU,VRT")
    tc.add_argument("--days", type=int, default=730)
    tc.add_argument("--shares", type=int, default=100)

    sl = sub.add_parser(
        "signal-log",
        help="external-signal ledger: record someone else's disclosed call "
        "(immutable). Actionable date is derived, never supplied.",
    )
    sl.add_argument("signal", help="signal JSON path, or '-' for stdin")

    si = sub.add_parser(
        "signal-ingest",
        help="external-signal ledger: pull famous filers' disclosed stakes "
        "from EDGAR (SC 13D/G, ~10d lag) and 13F changes (~45d lag, a "
        "control). Dated at the FILING date. Measurement only.",
    )
    si.add_argument("--days", type=int, default=120,
                    help="look back this many days for filings")
    si.add_argument("--kind", choices=["stakes", "holdings", "both"],
                    default="stakes")
    si.add_argument("--dry-run", action="store_true",
                    help="report what would be logged without writing")

    sub.add_parser(
        "signal-score",
        help="external-signal ledger: score signals whose horizons have "
        "elapsed, as alpha vs each signal's own benchmark",
    )

    ss = sub.add_parser(
        "signal-stats",
        help="external-signal ledger: per-source scoreboard (mean alpha and "
        "hit rate at 5/15/60 sessions)",
    )
    ss.add_argument("--source", default=None)

    ws = sub.add_parser(
        "wheel-screen",
        help="wheel book: screen sub-cap cash-secured puts. Ranks by DOLLAR "
        "edge net of half the spread, not by yield; rejects negative "
        "variance premium, earnings inside the contract, and unexplained "
        "front-month richness. Measurement only.",
    )
    ws.add_argument("symbols", nargs="?", default=None,
                    help="comma-separated tickers; default: config/wheel-universe.txt")
    ws.add_argument("--collateral-cap", type=float, default=4900.0,
                    help="max strike*100 per contract (default: 10%% position cap)")
    ws.add_argument("--dte-min", type=int, default=20)
    ws.add_argument("--dte-max", type=int, default=60)
    ws.add_argument("--all", action="store_true",
                    help="include rejected candidates with their reasons")

    wl = sub.add_parser(
        "wheel-log",
        help="wheel book: open a paper cycle by selling a cash-secured put. "
        "Requires spot_at_open (the buy-and-hold benchmark entry) and a note "
        "saying why the name is worth owning at the strike.",
    )
    wl.add_argument("cycle", help="cycle JSON path, or '-' for stdin")

    wa = sub.add_parser(
        "wheel-advance",
        help="wheel book: move a cycle through its state machine "
        "(expire_worthless / assign / sell_call / call_away). Every "
        "transition is explicit; assignment is never inferred from a bar.",
    )
    wa.add_argument("cycle_id")
    wa.add_argument("event", choices=["expire_worthless", "assign",
                                      "sell_call", "call_away"])
    wa.add_argument("--on", required=True, help="date YYYY-MM-DD")
    wa.add_argument("--price", type=float, default=None)
    wa.add_argument("--premium", type=float, default=None,
                    help="per-share premium (sell_call)")
    wa.add_argument("--strike", type=float, default=None)
    wa.add_argument("--expiry", default=None)

    sub.add_parser(
        "wheel-expire",
        help="wheel book: resolve every cycle whose contract has expired, "
        "from that day's settled close. Deterministic — no judgement, and "
        "no cycle can sit open because nobody remembered it.",
    )

    sub.add_parser(
        "wheel-cover",
        help="wheel book: sell a covered call against every assigned cycle, "
        "at the lowest liquid strike AT OR ABOVE net cost basis. Never "
        "below — that sells the bounce away for a small premium.",
    )

    sub.add_parser(
        "wheel-score",
        help="wheel book: scoreboard vs buy-and-hold of the same stock with "
        "the same money, and vs cash. Premium collected is reported last, "
        "on purpose.",
    )

    bc = sub.add_parser(
        "backtest-confirm",
        help="research: out-of-sample check of the completed-session entry "
        "filter. Runs the skeleton, a delay-only variant and the confirm "
        "variant over the same cached history and returns the PRE-REGISTERED "
        "verdict. Read-only apart from its own results file.",
    )
    bc.add_argument("--start", required=True, help="YYYY-MM-DD")
    bc.add_argument("--end", required=True, help="YYYY-MM-DD")
    bc.add_argument("--registered", choices=["confirm", "delay"],
                    default="confirm",
                    help="which variant's pre-registered verdict applies to "
                    "this range (confirm: 2023-25; delay: 2021-22)")

    bs = sub.add_parser(
        "backtest-short",
        help="research: the MIRROR of the skeleton on earnings misses "
        "(short the open after D+1, stop at the reaction-day high, 2R, "
        "15d), net of an assumed borrow fee, with its PRE-REGISTERED "
        "verdict (2021-01-01..2025-12-31 only). Measurement only: the "
        "gate forbids shorts and nothing here changes that. Read-only "
        "apart from its own results file and the price cache.",
    )
    bs.add_argument("--start", required=True, help="YYYY-MM-DD")
    bs.add_argument("--end", required=True, help="YYYY-MM-DD")

    sub.add_parser(
        "entry-counterfactual",
        help="replay the live PEAD trades under the mechanical completed-"
        "session entry rule (confirm on D+1 close, enter D+2 open) and "
        "return the PRE-REGISTERED verdict, with and without the trades "
        "that generated the idea. Read-only.",
    )

    sub.add_parser(
        "lesson-pending",
        help="reflection memory: closed trades with no lesson yet, with "
        "realized R / return / alpha vs benchmark (preclose task)",
    )
    ll = sub.add_parser(
        "lesson-log",
        help="reflection memory: record an immutable 2-4 sentence lesson "
        "for a closed trade (JSON: symbol, closed_date, thesis_held, lesson)",
    )
    ll.add_argument("lesson", help="lesson JSON path, or '-' for stdin")
    lz = sub.add_parser(
        "lessons",
        help="reflection memory: past lessons formatted for the entry window "
        "(same-symbol first when --symbol given)",
    )
    lz.add_argument("--symbol", default=None)

    return parser


def main() -> None:
    args = _build_parser().parse_args()
    config = load_config()
    journal = Journal(config.journal_dir)
    _arm_watchdog(journal, args.command)

    try:
        if args.command == "journal-note":
            result = journal.record("brain.note", note=_resolve_note(args.note))
        elif args.command in DATA_COMMANDS:
            from .commands.research import _dispatch_data

            result = _dispatch_data(config, journal, args)
        else:
            from .commands.trading import _dispatch

            with Broker(config, journal) as broker:
                result = _dispatch(broker, args)
    except Exception as e:
        msg = _error_text(e)
        journal.record("cli.error", command=args.command, error=msg,
                       error_type=type(e).__name__)
        print(json.dumps({"ok": False, "error": msg}))
        sys.exit(1)

    print(json.dumps({"ok": True, "result": result}, indent=2, default=str))


def _arm_watchdog(journal: Journal, command: str) -> None:
    """Hard wall-clock limit on every CLI invocation. ib_async waits on some
    broker responses without a timeout; a half-alive gateway once hung
    gate-status for 15h holding the run lock and blackout the whole day
    (2026-07-16). No command has a legitimate reason to exceed this."""
    import os
    import signal

    # backtest legitimately runs long on a cold cache (~1 calendar request
    # per trading day + price cohorts); wheel-screen makes ~5 network calls
    # per symbol across a ~35-name universe. Everything else keeps the tight
    # wall, and neither exception touches the broker.
    if command in ("backtest", "backtest-confirm", "backtest-short"):
        default = "3600"
    elif command in ("wheel-screen", "wheel-cover", "wheel-score",
                     "entry-counterfactual"):
        default = "900"
    else:
        default = "180"
    limit = int(os.environ.get("AUTOSWING_CMD_TIMEOUT", default))

    def _die(signum, frame):
        try:
            journal.record("cli.watchdog_timeout", command=command, limit_s=limit)
        finally:
            # os._exit skips stdio flushing; with stdout captured into a
            # pipe (fully buffered) the error JSON was silently discarded —
            # the 2026-11-04 17:48 healthcheck FAIL showed empty output.
            print(json.dumps({"ok": False,
                              "error": f"watchdog: {command} exceeded {limit}s"}),
                  flush=True)
            os._exit(2)

    signal.signal(signal.SIGALRM, _die)
    signal.alarm(limit)


def _resolve_note(note: str, stdin=None) -> str:
    # Honor the `-`=stdin convention that propose-trade already uses. The
    # brain pipes digests as `... | journal-note -`; recording the literal
    # "-" silently drops the digest. On 2026-07-28 three digests were lost
    # this way (recovered only because the brain noticed and re-posted).
    if note == "-":
        stream = sys.stdin if stdin is None else stdin
        note = stream.read().strip()
    # A brain slip on 2026-09-21 piped the JSON request body {"note": "..."}
    # instead of the bare text, so the journal stored the wrapper verbatim.
    # The wrapper carries no information a reader wants; unwrap the exact
    # single-key {"note": <str>} shape (repeatedly, in case of double-wrap)
    # and store anything else as-is.
    while True:
        try:
            parsed = json.loads(note)
        except ValueError:
            break
        if (isinstance(parsed, dict) and set(parsed) == {"note"}
                and isinstance(parsed["note"], str)):
            note = parsed["note"].strip()
        else:
            break
    return note


def _error_text(e: BaseException) -> str:
    # str() of e.g. TimeoutError() or ConnectionError() is "", which left
    # cli.error journal entries with no diagnostic at all; fall back to repr.
    return str(e) or repr(e)
