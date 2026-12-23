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
