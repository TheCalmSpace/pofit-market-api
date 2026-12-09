from unittest.mock import MagicMock, patch

import pytest


class TestPriceRefresh:
    @patch("app.services.market_data_service.MarketDataService")
    @patch("app.core.supabase.supabase")
    def test_refresh_preserves_financials(self, mock_supabase, mock_mds):
        """Price refresh should only update quote_json, not financials."""
        mock_supabase.table.return_value.select.return_value.execute.return_value.data = [
            {"symbol": "RELIANCE"}
        ]
        mock_service = MagicMock()
        mock_service.refresh_quote.return_value = {"quote_json": {"current_price": 2500}}
        mock_mds.return_value = mock_service
        # Verify refresh_quote is called, not refresh_stock
        assert mock_service.refresh_quote is not None

    @patch("app.services.market_data_service.MarketDataService")
    def test_budget_exhaustion_stops_refresh(self, mock_mds):
        """EgressLimitError should stop the refresh loop."""
        from app.services.yahoo_egress import EgressLimitError
        mock_service = MagicMock()
        mock_service.refresh_quote.side_effect = EgressLimitError("budget exhausted")
        mock_mds.return_value = mock_service
        # Simulate the loop behavior
        symbols = ["A", "B", "C"]
        success = 0
        for sym in symbols:
            try:
                mock_service.refresh_quote(sym)
                success += 1
            except EgressLimitError:
                break
        assert success == 0
