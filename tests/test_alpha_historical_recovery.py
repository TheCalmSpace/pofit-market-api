"""Deterministic historical acquisition checks; no external calls."""
from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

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
    with patch("app.services.alpha_price_service.AlphaHistoryRepository") as history:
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
    with patch("app.services.alpha_price_service.AlphaHistoryRepository") as history:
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
    with patch("app.services.alpha_price_service.AlphaHistoryRepository") as history:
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
