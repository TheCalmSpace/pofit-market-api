"""Growth data regression tests; no live Yahoo or Supabase calls."""
from unittest.mock import MagicMock

import pandas as pd

from app.models.financial_history import FinancialHistoryAnnualItem, FinancialHistoryResponse
from app.services.market_data_service import MarketDataService
from app.services.metrics_service import MetricsService
from app.services.yahoo_service import YahooService


def test_annual_reported_aliases_and_zero_take_precedence():
    statement = pd.DataFrame(
        {pd.Timestamp("2025-12-31"): [120.0, 0.0, 8.0, 2.0]},
        index=["total_revenue", "Diluted Earnings Per Share", "Diluted NI Availto Com Stockholders", "Diluted Average Shares"],
    )
    service = YahooService()
    assert service._get_annual_revenue(statement, 2025) == 120.0
    assert service._get_annual_eps(statement, 2025) == 0.0


def test_same_period_reported_components_can_restore_missing_growth_inputs():
    statement = pd.DataFrame(
        {
            pd.Timestamp("2025-12-31"): [30.0, 70.0, 15.0, 3.0],
            pd.Timestamp("2024-12-31"): [20.0, 60.0, 9.0, 0.0],
        },
        index=["Gross Profit", "Cost Of Revenue", "Diluted NI Availto Com Stockholders", "Diluted Average Shares"],
    )
    service = YahooService()
    assert service._get_annual_revenue(statement, 2025) == 100.0
    assert service._get_annual_eps(statement, 2025) == 5.0
    assert service._get_annual_revenue(statement, 2024) == 80.0
    assert service._get_annual_eps(statement, 2024) is None


def test_missing_components_not_combined_across_reporting_periods():
    statement = pd.DataFrame(
        {
            pd.Timestamp("2025-03-31"): [30.0, None, 15.0, None],
            pd.Timestamp("2025-12-31"): [None, 70.0, None, 3.0],
        },
        index=["Gross Profit", "Cost Of Revenue", "Diluted NI Availto Com Stockholders", "Diluted Average Shares"],
    )
    service = YahooService()
    assert service._get_annual_revenue(statement, 2025) is None
    assert service._get_annual_eps(statement, 2025) is None


def test_growth_uses_actual_years_not_array_positions():
    history = FinancialHistoryResponse(
        symbol="ABC",
        annual=[
            FinancialHistoryAnnualItem(year=2022, revenue=100, eps=10, free_cash_flow=10),
            FinancialHistoryAnnualItem(year=2025, revenue=133.1, eps=13.31, free_cash_flow=10),
            FinancialHistoryAnnualItem(year=2023, revenue=121),
        ],
    )
    growth = MetricsService._build_growth(history)
    assert growth.revenue_cagr_1y is None
    assert growth.revenue_cagr_3y == 10.0
    assert growth.eps_cagr_3y == 10.0
    assert growth.free_cash_flow_cagr_3y == 0.0


def test_growth_duplicate_latest_year_is_not_assumed():
    history = FinancialHistoryResponse(
        symbol="ABC",
        annual=[
            FinancialHistoryAnnualItem(year=2025, revenue=100),
            FinancialHistoryAnnualItem(year=2025, revenue=200),
            FinancialHistoryAnnualItem(year=2024, revenue=100),
        ],
    )
    assert MetricsService._build_growth(history).revenue_cagr_1y is None


def test_growth_coverage_regression_and_genuine_lower_results():
    old = {"annual": [{"year": 2025, "revenue": 100, "eps": 4, "free_cash_flow": 10}]}
    assert MarketDataService._loses_growth_history(old, {"annual": [{"year": 2025, "eps": 4}]})
    assert MarketDataService._loses_growth_history(old, {"annual": [{"year": 2024, "revenue": 90}]})
    assert not MarketDataService._loses_growth_history(
        old, {"annual": [{"year": 2025, "revenue": 90, "eps": -1, "free_cash_flow": 0}]}
    )


def test_incomplete_history_does_not_overwrite_previous_score():
    from app.models.financials import FinancialsResponse
    from app.models.quote import QuoteResponse

    cached = {
        "score_json": {"overall_score": 75},
        "score_calculated_at": "2026-12-01T00:00:00",
        "financial_history_json": {"annual": [{"year": 2025, "revenue": 100, "eps": 4}]},
    }
    market = MarketDataService.__new__(MarketDataService)
    market.stock_repo = MagicMock()
    market.stock_data_repo = MagicMock()
    market.stock_data_repo.get.return_value = cached
    market.yahoo = MagicMock()
    market.eligibility = MagicMock()
    market.metrics = MagicMock()
    market.yahoo.get_stock_snapshot.return_value = (
        QuoteResponse(symbol="ABC", company_name="ABC", current_price=10),
        FinancialsResponse(symbol="ABC"),
        FinancialHistoryResponse(symbol="ABC", annual=[
            FinancialHistoryAnnualItem(year=2025, eps=4)
        ]),
    )
    result = market.refresh_stock("ABC", stock={"exchange": "NASDAQ"})
    assert result["refresh_status"] == "incomplete"
    assert result["score_json"] == cached["score_json"]
    assert result["score_calculated_at"] == cached["score_calculated_at"]
    market.stock_data_repo.save.assert_not_called()
    market.metrics.build_metrics.assert_not_called()
