"""Deterministic historical acquisition checks; no external calls."""
from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.services.alpha_price_service import AlphaPriceService
from app.services.yahoo_egress import EgressLimitError
from app.models.quote import HistoricalPrice, HistoricalResponse


def event(id, symbol, action, timestamp):
    return {"id": id, "symbol": symbol, "action": action, "performed_at": timestamp}


def bars(symbol, dates):
    return HistoricalResponse(symbol=symbol, period="6mo", interval="1d",
        prices=[HistoricalPrice(date=date.fromisoformat(d), close=100) for d in dates])


def test_historical_requirements_include_removed_holdings_and_respect_session_close():
    sessions = ["2026-09-14", "2026-09-15", "2026-09-16", "2026-09-17"]
    events = [
        event(2, "NEW", "ADD", "2026-09-15T11:00:00+00:00"), # after IN close
        event(1, "OLD", "ADD", "2026-09-13T10:00:00+00:00"),
        event(3, "OLD", "REMOVE", "2026-09-15T11:00:00+00:00"),
    ]
    result = AlphaPriceService.required_history_sessions("IN", events, sessions)
    assert result["OLD"] == {"2026-09-14", "2026-09-15", "2026-09-16"}
    assert result["NEW"] == {"2026-09-16", "2026-09-17"}


def test_historical_window_is_bounded_and_long_enough():
    assert AlphaPriceService._history_period(date(2026, 9, 14), date(2026, 12, 23)) == "6mo"
    assert AlphaPriceService._history_period(date(2026, 12, 10), date(2026, 12, 23)) == "1mo"
    assert AlphaPriceService._history_period(date(2010, 1, 1), date(2026, 12, 23)) is None


def make_service():
    service = AlphaPriceService.__new__(AlphaPriceService)
    service.yahoo = MagicMock()
    service.price_service = MagicMock()
    service.price_service.store_prices.side_effect = lambda symbol, rows, source: len(rows)
    return service


def test_recovery_acquires_only_missing_dates_without_legacy_nav_writes():
    service = make_service()
    days = ["2026-09-14", "2026-09-15", "2026-12-23"]
    service.price_service.verified_close_dates.side_effect = [
        {"^NSEI": {"2026-12-23"}},
        {"OLD": {"2026-09-14"}, "NEW": set()},
    ]
    # The order of candidates rotates; return the requested symbol.
    service.yahoo.get_historical_prices.side_effect = lambda symbol, **kw: bars(symbol, days)
    with patch("app.services.alpha_price_service.AlphaHistoryRepository") as history, \
            patch("app.services.alpha_price_service.expected_sessions", return_value=sorted(days)):
        history.return_value.get_events_before.return_value = [
            event(1, "OLD", "ADD", "2026-09-13T00:00:00+00:00"),
            event(2, "OLD", "REMOVE", "2026-09-15T08:00:00+00:00"),
            event(3, "NEW", "ADD", "2026-09-15T08:00:00+00:00"),
        ]
        result = service.refresh_historical_market("IN", datetime(2026, 12, 23, 12, tzinfo=timezone.utc))
    assert result["benchmark_sessions"] == 3
    assert result["covered"] == ["NEW", "OLD"] and result["missing"] == {}
    written = {c.args[0]: [p["date"] for p in c.args[1]]
               for c in service.price_service.store_prices.call_args_list}
    # OLD stays in the original portfolio even after leaving the rebalanced basket.
    # Its existing baseline close is not rewritten; the later two closes are new.
    assert written == {"^NSEI": days[:2], "OLD": days[1:], "NEW": days[1:]}
    assert all(c.kwargs["source"] == "yahoo_alpha_daily" for c in service.price_service.store_prices.call_args_list)


def test_recovery_stops_at_budget_and_reports_every_pending_symbol():
    service = make_service()
    days = {"2026-09-14", "2026-09-15", "2026-12-23"}
    service.price_service.verified_close_dates.side_effect = [
        {"^IXIC": days}, {"A": set(), "B": set()},
    ]
    service.yahoo.get_historical_prices.side_effect = EgressLimitError("budget")
    with patch("app.services.alpha_price_service.AlphaHistoryRepository") as history, \
            patch("app.services.alpha_price_service.expected_sessions", return_value=sorted(days)):
        history.return_value.get_events_before.return_value = [
            event(1, "A", "ADD", "2026-09-13T10:00:00+00:00"),
            event(2, "B", "ADD", "2026-09-13T10:00:00+00:00"),
        ]
        result = service.refresh_historical_market("US", datetime(2026, 12, 24, 1, tzinfo=timezone.utc))
    assert result["budget_paused"] and result["missing"] == {"A": 3, "B": 3}
    service.yahoo.get_historical_prices.assert_called_once()
    service.price_service.store_prices.assert_not_called()


def test_missing_symbol_does_not_block_other_constituents():
    service = make_service()
    days = {"2026-09-14", "2026-09-15", "2026-12-23"}
    service.price_service.verified_close_dates.side_effect = [
        {"^IXIC": days}, {"A": set(), "B": set()},
    ]
    service.yahoo.get_historical_prices.side_effect = lambda symbol, **kw: bars(symbol, [] if symbol == "A" else sorted(days))
    with patch("app.services.alpha_price_service.AlphaHistoryRepository") as history, \
            patch("app.services.alpha_price_service.expected_sessions", return_value=sorted(days)):
        history.return_value.get_events_before.return_value = [
            event(1, "A", "ADD", "2026-09-13T10:00:00+00:00"),
            event(2, "B", "ADD", "2026-09-13T10:00:00+00:00"),
        ]
        result = service.refresh_historical_market("US", datetime(2026, 12, 24, 1, tzinfo=timezone.utc))
    assert result["covered"] == ["B"] and result["missing"] == {"A": 3}
    assert set(result["attempted"]) == {"A", "B"}


def test_alpha_price_pass_runs_historical_recovery_only_when_budget_allows():
    service = make_service()
    service.refresh_recent_market = MagicMock(return_value={"budget_paused": False})
    service.refresh_historical_market = MagicMock(return_value={"missing": {}})
    assert service.refresh_market_prices("IN") == ({"budget_paused": False}, {"missing": {}})
    service.refresh_historical_market.assert_called_once_with("IN")
    service.refresh_historical_market.reset_mock()
    service.refresh_recent_market.return_value = {"budget_paused": True}
    assert service.refresh_market_prices("US") == ({"budget_paused": True}, None)
    service.refresh_historical_market.assert_not_called()


def test_unverified_history_ingestion_cannot_overwrite_verified_alpha_close():
    from app.services.historical_price_service import HistoricalPriceService
    service = HistoricalPriceService()
    service.verified_close_dates = MagicMock(return_value={"ABC": {"2026-12-22"}})
    with patch("app.services.historical_price_service.supabase") as db:
        count = service.store_prices("ABC", [
            {"date": "2026-12-22", "close": 101},
            {"date": "2026-12-23", "close": 102},
        ], source="yahoo")
    assert count == 1
    rows = db.table.return_value.upsert.call_args.args[0]
    assert len(rows) == 1 and rows[0]["trade_date"] == "2026-12-23"


@pytest.mark.parametrize("market,benchmark", [("IN", "^NSEI"), ("US", "^IXIC")])
def test_middle_benchmark_gap_is_recovered_even_with_fresh_endpoints(market, benchmark):
    from app.services.alpha_verified_reconstruction import expected_sessions, SPECIAL
    now = datetime(2026, 12, 24, 2, tzinfo=timezone.utc)
    from app.services.alpha_close_dates import completed_date_cutoff
    days = set(expected_sessions(market, completed_date_cutoff(market, now))) - SPECIAL[market]
    gap = "2026-10-15"
    assert gap in days
    service = make_service()
    service.price_service.verified_close_dates.side_effect = [
        {benchmark: days - {gap}}, {"A": days},
    ]
    service.yahoo.get_historical_prices.return_value = bars(benchmark, [gap, "2026-12-25"])
    with patch("app.services.alpha_price_service.AlphaHistoryRepository") as history:
        history.return_value.get_events_before.return_value = [
            event(1, "A", "ADD", "2026-09-13T10:00:00+00:00"),
        ]
        result = service.refresh_historical_market(market, now)
    assert result["missing_benchmark"] == [] and result["covered"] == ["A"]
    service.yahoo.get_historical_prices.assert_called_once_with(benchmark, period="3mo", interval="1d")
    assert [p["date"] for p in service.price_service.store_prices.call_args.args[1]] == [gap]


@pytest.mark.parametrize("market,benchmark", [("IN", "^NSEI"), ("US", "^IXIC")])
def test_complete_regular_benchmark_does_not_refetch_for_holiday_or_special_session(market, benchmark):
    from app.services.alpha_verified_reconstruction import expected_sessions, SPECIAL
    from app.services.alpha_close_dates import completed_date_cutoff
    now = datetime(2026, 12, 27, 18, tzinfo=timezone.utc)
    days = set(expected_sessions(market, completed_date_cutoff(market, now))) - SPECIAL[market]
    service = make_service()
    service.price_service.verified_close_dates.side_effect = [
        {benchmark: days}, {"A": days},
    ]
    with patch("app.services.alpha_price_service.AlphaHistoryRepository") as history:
        history.return_value.get_events_before.return_value = [
            event(1, "A", "ADD", "2026-09-13T10:00:00+00:00"),
        ]
        result = service.refresh_historical_market(market, now)
    assert result["missing_benchmark"] == []
    assert result["covered"] == ["A"]
    service.yahoo.get_historical_prices.assert_not_called()
    service.price_service.store_prices.assert_not_called()


@pytest.mark.parametrize("market,benchmark", [("IN", "^NSEI"), ("US", "^IXIC")])
def test_missing_benchmark_remains_visible_and_does_not_starve_constituents(market, benchmark):
    from app.services.alpha_verified_reconstruction import expected_sessions, SPECIAL
    from app.services.alpha_close_dates import completed_date_cutoff
    now = datetime(2026, 12, 24, 2, tzinfo=timezone.utc)
    days = set(expected_sessions(market, completed_date_cutoff(market, now))) - SPECIAL[market]
    gap = "2026-10-15"
    latest = max(days)
    service = make_service()
    service.price_service.verified_close_dates.side_effect = [
        {benchmark: days - {gap}}, {"A": days - {latest}},
    ]
    service.yahoo.get_historical_prices.side_effect = [
        bars(benchmark, []), bars("A", [latest]),
    ]
    with patch("app.services.alpha_price_service.AlphaHistoryRepository") as history:
        history.return_value.get_events_before.return_value = [
            event(1, "A", "ADD", "2026-09-13T10:00:00+00:00"),
        ]
        result = service.refresh_historical_market(market, now)
    assert result["reason"] == "benchmark_history_incomplete"
    assert result["missing_benchmark"] == [gap] and result["covered"] == ["A"]
    assert service.yahoo.get_historical_prices.call_count == 2
    assert [p["date"] for p in service.price_service.store_prices.call_args.args[1]] == [latest]
