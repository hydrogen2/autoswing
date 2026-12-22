"""Suite-wide guards."""

import pytest


@pytest.fixture(autouse=True)
def _no_live_fresh_price(monkeypatch):
    """No test reaches Yahoo for a fresh price by accident.

    get-quote and the wide shadow entry call data.fresh.fresh_price(); with
    the network fetch disabled it answers "unavailable" and callers take
    their labelled fallback, which is also the path most tests predate.
    Tests of the fresh path inject a fetcher or patch fresh_price itself.
    """
    def offline(symbol, timeout):
        raise RuntimeError("network disabled in tests")

    monkeypatch.setattr("autoswing.data.fresh._yahoo_fetch", offline)


@pytest.fixture(autouse=True)
def _offline_earnings_calendar(monkeypatch):
    """No test reaches Yahoo's earnings calendar by accident, and no test
    inherits another's calendar state.

    fetch_calendar_day falls back to Yahoo when Nasdaq fails, and keeps a
    per-process breaker, day cache and provenance (a CLI command is one
    process; a test session is not). Tests of the Yahoo path replace
    _yahoo_calendar_rows themselves.
    """
    from autoswing.data import earnings

    def offline(first, last):
        raise RuntimeError("network disabled in tests")

    earnings.reset_calendar_state()
    monkeypatch.setattr(earnings, "_yahoo_calendar_rows", offline)
    yield
    earnings.reset_calendar_state()
