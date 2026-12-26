"""Regression coverage for the whole-universe growth recovery."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
from app.models.financial_history import FinancialHistoryAnnualItem, FinancialHistoryResponse
from app.models.score import ScoreResponse, ScoreSummary
from app.routers.score import _annotate_growth
from app.services.market_data_service import MarketDataService
from app.services.metrics_service import MetricsService
from app.services.score_refresh_worker import ScoreRefreshWorker
from app.services.yahoo_service import YahooService

# Capture the method before the autouse outbound guard is installed. Only invoke
# it with an injected, fully fake ticker; the guard remains active everywhere else.
_get_quote_with_fake_ticker = YahooService.get_quote


def test_complete_quote_does_not_fetch_fast_info():
    class Ticker:
        info = {"currentPrice": 100, "longName": "Test Company", "currency": "USD",
                "exchange": "NASDAQ", "marketCap": 1000, "previousClose": 99,
                "averageDailyVolume3Month": 500}
        @property
        def fast_info(self):
            raise AssertionError("must not request fast_info")
    service = YahooService()
    with patch.object(service, "_get_fast_info", wraps=service._get_fast_info) as fast:
        quote = _get_quote_with_fake_ticker(service, "TEST", _ticker=Ticker())
        assert quote.current_price == 100
        assert quote.average_volume_90d == 500
        assert fast.call_args.kwargs["keys"] == []


def test_fast_info_only_asked_for_missing_fields():
    ticker = MagicMock()
    ticker.info = {"currentPrice": 100, "longName": "Test Company", "currency": "USD",
                   "exchange": "NASDAQ", "marketCap": 1000, "previousClose": 99}
    ticker.fast_info = {"average_volume": 500}
    service = YahooService()
    with patch.object(service, "_get_fast_info", wraps=service._get_fast_info) as fast:
        quote = _get_quote_with_fake_ticker(service, "TEST", _ticker=ticker)
        assert quote.average_volume_90d == 500
        assert fast.call_args.kwargs["keys"] == ["average_volume"]


def test_missing_eps_uses_common_share_income_not_generic_income():
    date = pd.Timestamp("2025-12-31")
    stmt = pd.DataFrame({date: [20, 100, 5]},
                        index=["Net Income Common Stockholders", "Net Income", "Basic Average Shares"])
    service = YahooService()
    assert service._get_annual_eps(stmt, 2025) == 4
    assert service._get_annual_eps(stmt.drop("Net Income Common Stockholders"), 2025) is None


def test_fcf_uses_signed_capex_and_preserves_reported_zero():
    date = pd.Timestamp("2025-12-31")
    service = YahooService()
    stmt = pd.DataFrame({date: [100, -30]}, index=["Operating Cash Flow", "Capital Expenditure"])
    assert service._get_annual_fcf(stmt, 2025) == 70
    stmt.loc["Capital Expenditure", date] = 30
    assert service._get_annual_fcf(stmt, 2025) is None
    stmt.loc["Free Cash Flow", date] = 0
    assert service._get_annual_fcf(stmt, 2025) == 0


def histories():
    new = FinancialHistoryResponse(symbol="TEST", currency="USD", annual=[
        FinancialHistoryAnnualItem(year=2026, net_income=20, total_assets=200),
        FinancialHistoryAnnualItem(year=2023, revenue=120, net_income=12, total_assets=120),
    ])
    old = {"symbol": "TEST", "currency": "USD", "data_status": "available", "annual": [
        {"year": 2026, "revenue": 200, "eps": 4, "net_income": 20, "total_assets": 200},
        {"year": 2023, "revenue": 999, "eps": 2, "net_income": 12, "total_assets": 120},
        {"year": 2022, "revenue": 115},
        {"year": 2021, "revenue": 100},
        {"year": 2020, "revenue": 95},
    ]}
    return old, new


def test_recover_corroborated_fields_and_retain_six_year_window():
    old, new = histories()
    result = MarketDataService._recover_reported_growth_history(old, new)
    assert [(row.year, row.revenue) for row in result.annual] == [
        (2026, 200), (2023, 120), (2022, 115), (2021, 100)]
    assert [item.eps for item in result.annual[:2]] == [4, 2]
    assert MetricsService._build_growth(result).revenue_cagr_5y == 14.87
    assert not MarketDataService._loses_growth_history(old, result.model_dump())
    assert MarketDataService._recover_reported_growth_history({**old, "currency": "INR"}, new) is new
    assert MarketDataService._recover_reported_growth_history({**old, "symbol": "OTHER"}, new) is new


def test_conflicting_year_refuses_supplementation_and_split_basis():
    old, new = histories()
    new.annual[0].total_assets = 201
    result = MarketDataService._recover_reported_growth_history(old, new)
    assert result.annual[0].revenue is None
    assert result.annual[0].eps is None
    old, new = histories()
    new.annual[1].eps = 1
    result = MarketDataService._recover_reported_growth_history(old, new)
    assert result.annual[0].revenue == 200
    assert result.annual[0].eps is None
    assert result.annual[1].eps == 1


def test_no_financial_anchors_refuses_to_match_ticker_and_year_alone():
    old, new = histories()
    for item in new.annual:
        item.total_assets = None
    assert MarketDataService._recover_reported_growth_history(old, new) is new


def test_public_score_distinguishes_unavailable_growth_from_real_zero():
    def score():
        return ScoreResponse(symbol="TEST", overall_score=45, growth_score=0,
                             summary=ScoreSummary(growth="Weak", quality="Good",
                                                  financial_strength="Good", valuation="Fair"))
    missing = _annotate_growth(score(), {"metrics_json": {"growth": {}}})
    assert missing.growth_score is None
    assert missing.overall_score == 45
    assert missing.summary.growth == "Unavailable"
    actual = _annotate_growth(score(), {"metrics_json": {"growth": {"revenue_cagr_3y": 0}}})
    assert actual.growth_score == 0
    assert actual.summary.growth == "Weak"


def test_non_alpha_jobs_progress_before_operation_limit():
    with patch("app.services.score_refresh_worker._queue_table_exists", return_value=True), patch(
        "app.services.score_refresh_worker.MarketDataService"
    ):
        worker = ScoreRefreshWorker()
    worker.priority_symbols = ["ALPHA1", "ALPHA2", "ALPHA3"]
    with patch("app.services.score_refresh_worker.supabase") as db:
        due = db.table.return_value.select.return_value.in_.return_value.or_.return_value
        due.in_.return_value.order.return_value.order.return_value.limit.return_value.execute.return_value = SimpleNamespace(
            data=[{"symbol": s, "attempts": 2} for s in worker.priority_symbols])
        due.order.return_value.order.return_value.order.return_value.limit.return_value.execute.return_value = SimpleNamespace(
            data=[{"symbol": "ALPHA1"}, {"symbol": "GENERAL1"}, {"symbol": "GENERAL2"}])
        assert worker.get_pending_symbols(3) == ["ALPHA1", "GENERAL1", "ALPHA2"]
        assert worker._attempts["ALPHA1"] == 2


def test_worker_continues_after_expected_missing_data():
    with patch("app.services.score_refresh_worker._queue_table_exists", return_value=True), patch(
        "app.services.score_refresh_worker.MarketDataService"
    ):
        worker = ScoreRefreshWorker()
    worker.prepare_queue = MagicMock()
    worker.recover_abandoned_locks = MagicMock()
    worker.run_batch = MagicMock(side_effect=[
        {"processed": 2, "success": 0, "failed": 2, "provider_failures": 0},
        {"processed": 1, "success": 1, "failed": 0, "provider_failures": 0},
        {"processed": 0, "success": 0, "failed": 0},
    ])
    report = worker.run_multiple_batches()
    assert report["total_success"] == 1
    assert report["total_failed"] == 2
