"""Offline regression checks for cached research and bounded quote refresh."""
from collections import OrderedDict
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import BackgroundTasks

from app.repositories.stock_data_repository import StockDataRepository
from app.routers import financial_history, financials, metrics, quote
from app.services.yahoo_service import YahooService


@pytest.mark.parametrize("module,section,method,payload", [
    (metrics, "metrics_json", "get_metrics", {
        "symbol": "ABC", "growth": {}, "quality": {},
        "financial_strength": {}, "valuation": {},
    }),
    (financials, "financials_json", "get_financials", {
        "symbol": "ABC", "company_name": "ABC",
    }),
    (financial_history, "financial_history_json", "get_financial_history", {
        "symbol": "ABC", "annual": [],
    }),
])
def test_cached_sections_use_only_requested_data(module, section, method, payload):
    with patch.object(module, "stock_data_repo") as repo:
        repo.get_research_section.return_value = {section: payload}
        response = getattr(module, method)("abc")
        assert response.symbol == "ABC"
        repo.get_research_section.assert_called_once_with("ABC", section)
        repo.get.assert_not_called()


def test_research_section_projection_and_minimal_write():
    repository = StockDataRepository()
    with patch("app.repositories.stock_data_repository.supabase") as db:
        query = db.table.return_value
        query.select.return_value.eq.return_value.limit.return_value.execute.return_value = SimpleNamespace(
            data=[{"symbol": "ABC", "metrics_json": {}}]
        )
        assert repository.get_research_section("abc", "metrics_json") == {
            "symbol": "ABC", "metrics_json": {},
        }
        query.select.assert_called_once_with("symbol,metrics_json")
        with pytest.raises(ValueError):
            repository.get_research_section("abc", "anything_else")
        repository.save("abc", {"quote_json": {"current_price": 100}})
        query.upsert.assert_called_once_with(
            {"symbol": "ABC", "quote_json": {"current_price": 100}},
            returning="minimal",
        )


def test_background_refresh_cooldowns_and_no_overlapping_work():
    with (patch.object(quote, "market_service") as market,
          patch.object(quote, "_last_quote_refresh", None),
          patch.object(quote, "_quote_refresh_attempts", OrderedDict()),
          patch.object(quote, "monotonic", return_value=1000) as clock):
        quote._refresh_cached_quote("ABC")
        quote._refresh_cached_quote("ABC")
        quote._refresh_cached_quote("DEF")
        market.refresh_quote.assert_called_once_with("ABC")
        clock.return_value += quote._QUOTE_GLOBAL_GAP_SECONDS
        quote._refresh_cached_quote("DEF")
        assert market.refresh_quote.call_count == 2
        # Same ticker remains on cooldown, even when the global gap has passed.
        clock.return_value += quote._QUOTE_GLOBAL_GAP_SECONDS
        quote._refresh_cached_quote("ABC")
        assert market.refresh_quote.call_count == 2
        # Another refresh in progress cannot create a queue.
        with quote._quote_refresh_lock:
            quote._refresh_cached_quote("XYZ")
        assert market.refresh_quote.call_count == 2
        clock.return_value += quote._QUOTE_RETRY_SECONDS
        quote._refresh_cached_quote("ABC")
        assert market.refresh_quote.call_count == 3


def test_cold_quote_still_fetches_and_returns_current_price():
    tasks = BackgroundTasks()
    with patch.object(quote, "stock_data_repo") as repo, patch.object(quote, "market_service") as market:
        repo.get_quote_data.return_value = None
        market.refresh_quote.return_value = {
            "quote_json": {"symbol": "ABC", "company_name": "ABC", "current_price": 100}
        }
        assert quote.get_quote("ABC", tasks).current_price == 100
        market.refresh_quote.assert_called_once_with("ABC")
        assert not tasks.tasks


@pytest.mark.parametrize("reported_price,expected", [(100.0, True), (101.0, False), (None, False)])
def test_yahoo_quote_timestamp_is_attached_only_to_matching_price(reported_price, expected):
    provider = YahooService.__new__(YahooService)
    timestamp = datetime(2026, 12, 24, 10, tzinfo=timezone.utc)
    info = {
        "currentPrice": 100.0, "regularMarketPrice": reported_price,
        "regularMarketTime": int(timestamp.timestamp()), "longName": "ABC",
    }
    with (patch.object(provider, "_get_info", return_value=info),
          patch.object(provider, "_get_fast_info", return_value={})):
        response = provider.get_quote("ABC", _ticker=MagicMock())
    assert response.current_price == 100.0
    assert response.market_timestamp == (timestamp.isoformat() if expected else None)
