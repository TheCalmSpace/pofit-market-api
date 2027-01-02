from unittest.mock import MagicMock, patch

import pytest


class TestPriceRefreshResumable:
    def test_cli_args(self):
        import subprocess
        result = subprocess.run(
            ["python", "run_price_refresh.py", "--help"],
            capture_output=True, text=True, cwd="."
        )
        assert "--limit" in result.stdout
        assert "--symbol" in result.stdout
        assert "--market" in result.stdout
        assert "--dry-run" in result.stdout


class TestLightweightRefresh:
    @patch("yfinance.Ticker")
    def test_no_info_call(self, mock_ticker_cls):
        """refresh_quote should use fast_info, not ticker.info."""
        mock_ticker = MagicMock()
        mock_ticker.fast_info.last_price = 2500.0
        mock_ticker.fast_info.previous_close = 2480.0
        mock_ticker_cls.return_value = mock_ticker

        from app.services.market_data_service import MarketDataService
        service = MarketDataService()
        service.stock_repo = MagicMock()
        service.stock_repo.get_by_symbol.return_value = {"exchange": "NSE"}
        service.stock_data_repo = MagicMock()
        service.stock_data_repo.get_quote_data.return_value = {"quote_json": {"company_name": "Reliance", "currency": "INR", "current_price": 2400.0}}

        result = service.refresh_quote("RELIANCE")
        assert result is not None
        assert mock_ticker_cls.called
        assert "info" not in mock_ticker.__dict__ or not mock_ticker.info.called
        assert service.stock_data_repo.save.call_args.args[1].keys() == {"quote_json"}
        assert result["quote_json"]["company_name"] == "Reliance"

    @patch("yfinance.Ticker")
    def test_market_timestamp_persisted(self, mock_ticker_cls):
        """refresh_quote should persist actual provider market timestamp, not server time."""
        mock_ticker = MagicMock()
        mock_ticker.fast_info.last_price = 2500.0
        mock_ticker.fast_info.previous_close = 2480.0
        mock_ticker.fast_info.regular_market_time = "2026-12-08T15:30:00+05:30"
        mock_ticker_cls.return_value = mock_ticker

        from app.services.market_data_service import MarketDataService
        service = MarketDataService()
        service.stock_repo = MagicMock()
        service.stock_repo.get_by_symbol.return_value = {"exchange": "NSE"}
        service.stock_data_repo = MagicMock()
        service.stock_data_repo.get_quote_data.return_value = {"quote_json": {"company_name": "Reliance", "currency": "INR", "current_price": 2400.0}}

        result = service.refresh_quote("RELIANCE")
        assert result is not None
        call_args = service.stock_data_repo.save.call_args
        assert call_args is not None
        payload = call_args[0][1]
        assert payload["quote_json"]["market_timestamp"] == "2026-12-08T10:00:00+00:00"


# Completed-session entry references are intentionally separate from financial
# refreshes and from any quote taken during the current/open session.
@pytest.fixture
def entry_reference_service():
    from datetime import datetime, timezone
    from app.services.market_data_service import MarketDataService
    service = MarketDataService.__new__(MarketDataService)
    service.stock_repo = MagicMock()
    service.stock_repo.get_by_symbol.return_value = {"exchange": "NSE"}
    service.stock_data_repo = MagicMock()
    service.stock_data_repo.get_quote_data.return_value = {
        "quote_json": {"current_price": 90, "market_timestamp": "2026-12-29T10:00:00Z"}
    }
    service.yahoo = MagicMock()
    with patch("app.services.historical_price_service.HistoricalPriceService") as history:
        history.return_value.get_verified_session_closes.return_value = {}
        history.return_value.store_prices.return_value = 1
        yield service, history.return_value, datetime(2026, 12, 31, 3, 30, tzinfo=timezone.utc)


def _daily_result(*bars):
    from types import SimpleNamespace
    return SimpleNamespace(prices=[SimpleNamespace(date=day, close=close) for day, close in bars])


def test_entry_reference_recovers_exact_close_using_monthly_fallback(entry_reference_service):
    service, history, now = entry_reference_service
    service.yahoo.get_historical_prices.side_effect = [
        _daily_result(("2026-12-29", 90)),
        _daily_result(("2026-12-29", 90), ("2026-12-30", 100), ("2026-12-31", 101)),
    ]
    assert service.ensure_alpha_entry_reference("SJS", "IN", "2026-12-30", now)
    assert [c.kwargs["period"] for c in service.yahoo.get_historical_prices.call_args_list] == ["5d", "1mo"]
    history.store_prices.assert_called_once()
    stored = history.store_prices.call_args.args[1]
    assert [(b["date"], b["close"]) for b in stored] == [("2026-12-30", 100)]
    assert history.store_prices.call_args.kwargs["source"] == "yahoo_alpha_daily"
    symbol, payload = service.stock_data_repo.save.call_args.args
    assert symbol == "SJS" and set(payload) == {"quote_json"}
    assert payload["quote_json"]["current_price"] == 100
    assert payload["quote_json"]["previous_close"] == 90
    assert payload["quote_json"]["market_timestamp"] == "2026-12-30T15:30:00+05:30"


def test_entry_reference_uses_verified_cache_without_provider(entry_reference_service):
    service, history, now = entry_reference_service
    history.get_verified_session_closes.return_value = {"2026-12-29": 90, "2026-12-30": 100}
    assert service.ensure_alpha_entry_reference("SJS", "IN", "2026-12-30", now)
    service.yahoo.get_historical_prices.assert_not_called()
    history.store_prices.assert_not_called()


def test_entry_reference_rejects_old_open_and_nonfinite_bars(entry_reference_service):
    service, history, now = entry_reference_service
    service.yahoo.get_historical_prices.return_value = _daily_result(
        ("2026-12-29", 90), ("2026-12-30", float("nan")), ("2026-12-31", 101))
    assert not service.ensure_alpha_entry_reference("SJS", "IN", "2026-12-30", now)
    assert service.yahoo.get_historical_prices.call_count == 2
    history.store_prices.assert_not_called()
    service.stock_data_repo.save.assert_not_called()


def test_entry_reference_does_not_retry_budget_failure(entry_reference_service):
    from app.services.egress_errors import EgressLimitError
    service, history, now = entry_reference_service
    service.yahoo.get_historical_prices.side_effect = EgressLimitError("budget")
    with pytest.raises(EgressLimitError):
        service.ensure_alpha_entry_reference("SJS", "IN", "2026-12-30", now)
    service.yahoo.get_historical_prices.assert_called_once()
    history.store_prices.assert_not_called()
    service.stock_data_repo.save.assert_not_called()


def test_entry_reference_refuses_unpersisted_close(entry_reference_service):
    service, history, now = entry_reference_service
    service.yahoo.get_historical_prices.return_value = _daily_result(("2026-12-30", 100))
    history.store_prices.return_value = 0
    with pytest.raises(RuntimeError, match="verified close write failed"):
        service.ensure_alpha_entry_reference("SJS", "IN", "2026-12-30", now)
    service.yahoo.get_historical_prices.assert_called_once()
    service.stock_data_repo.save.assert_not_called()


def test_entry_reference_preserves_a_newer_concurrent_quote(entry_reference_service):
    service, history, now = entry_reference_service
    service.yahoo.get_historical_prices.return_value = _daily_result(("2026-12-30", 100))
    service.stock_data_repo.get_quote_data.side_effect = [
        {"quote_json": {"current_price": 90, "market_timestamp": "2026-12-29T10:00:00Z"}},
        {"quote_json": {"current_price": 101, "market_timestamp": "2026-12-31T03:30:00Z"}},
    ]
    assert not service.ensure_alpha_entry_reference("SJS", "IN", "2026-12-30", now)
    service.stock_data_repo.save.assert_not_called()
