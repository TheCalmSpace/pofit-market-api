"""Budget-boundary and quote preservation checks; no live acquisition."""
from unittest.mock import MagicMock, patch

import pytest

from app.models.financial_history import FinancialHistoryAnnualItem, FinancialHistoryResponse
from app.models.financials import FinancialsResponse
from app.models.quote import QuoteResponse
from app.services.market_data_service import MarketDataService
from app.services.score_refresh_worker import ScoreRefreshWorker
from app.services.yahoo_run_scope import yahoo_run


@pytest.mark.parametrize("request_cost,byte_cost", [(18, 100_000), (4, 2_000_000)])
def test_worker_does_not_claim_stock_that_cannot_fit_observed_cost(request_cost, byte_cost):
    with patch("app.services.score_refresh_worker._queue_table_exists", return_value=True), patch(
        "app.services.score_refresh_worker.MarketDataService"
    ):
        worker = ScoreRefreshWorker()
    worker.get_pending_symbols = MagicMock(return_value=["A", "B", "C"])
    worker._claim_job = MagicMock(return_value=True)
    worker._complete_job = MagicMock()

    def refresh(symbol):
        with yahoo_run() as usage:
            usage.requests += request_cost
            usage.bytes += byte_cost
        return {"score_json": {"overall_score": 0}, "score_calculated_at": "actual"}

    worker.market_service.refresh_stock.side_effect = refresh
    result = worker.run_batch()
    assert result["boundary_pause"] and result["run_limit_reached"]
    assert not result["budget_exhausted"] and result["success"] == 2
    assert result["requests"] == request_cost * 2
    assert result["response_bytes"] == byte_cost * 2
    assert [call.args[0] for call in worker._claim_job.call_args_list] == ["A", "B"]
    assert "C" not in worker._attempted_in_run


def test_boundary_pause_resumes_next_batch_with_full_operation_allowance():
    with patch("app.services.score_refresh_worker._queue_table_exists", return_value=True), patch(
        "app.services.score_refresh_worker.MarketDataService"
    ):
        worker = ScoreRefreshWorker()
    worker.recover_abandoned_locks = MagicMock()
    worker.prepare_queue = MagicMock()
    worker.get_pending_symbols = MagicMock(side_effect=[["A", "B", "C"], ["C", "D"]])
    worker._claim_job = MagicMock(return_value=True)
    worker._complete_job = MagicMock()

    def refresh(symbol):
        with yahoo_run() as usage:
            usage.requests += 18
            usage.bytes += 100_000
        return {"score_json": {"overall_score": 75}, "score_calculated_at": "actual"}

    worker.market_service.refresh_stock.side_effect = refresh
    with patch("app.services.score_refresh_worker.MAX_BATCHES", 2), patch(
        "app.services.score_refresh_worker.oracle_score_worker_is_active", return_value=False
    ):
        report = worker.run_multiple_batches()
    assert report["total_success"] == 4 and report["total_failed"] == 0
    assert report["requests"] == 72 and report["response_bytes"] == 400_000
    assert report["boundary_pauses"] == 1 and not report["budget_exhausted"]
    assert [call.args[0] for call in worker._claim_job.call_args_list] == ["A", "B", "C", "D"]


def make_quote(price, timestamp):
    return {"symbol": "ABC", "company_name": "ABC", "current_price": price,
            "market_timestamp": timestamp}


def test_full_refresh_never_downgrades_timestamped_quote():
    previous = make_quote(100, "2026-12-24T10:00:00Z")
    assert MarketDataService._select_quote(make_quote(90, None), previous) == previous
    assert MarketDataService._select_quote(make_quote(90, "2026-12-23T10:00:00Z"), previous) == previous
    assert MarketDataService._select_quote(make_quote(0, "2026-12-25T10:00:00Z"), previous) == previous
    assert MarketDataService._select_quote(make_quote(90, "2099-01-01T00:00:00Z"), previous) == previous
    later = make_quote(101, "2026-12-25T10:00:00Z")
    assert MarketDataService._select_quote(later, previous) == later


@pytest.mark.parametrize("timestamp,expected_write", [
    ("2026-12-24T10:00:00Z", True), ("2026-12-22T10:00:00Z", False),
    ("2026-12-23T10:00:00Z", False), (None, False),
])
def test_incomplete_financial_snapshot_preserves_score_but_can_save_newer_quote(timestamp, expected_write):
    previous = make_quote(100, "2026-12-23T10:00:00Z")
    cached = {
        "quote_json": previous, "score_json": {"overall_score": 75},
        "score_calculated_at": "2026-12-01T00:00:00", "updated_at": "2026-12-01T00:00:00",
        "financial_history_json": {"annual": [{"year": 2025, "revenue": 100}]},
    }
    market = MarketDataService.__new__(MarketDataService)
    market.stock_repo = MagicMock()
    market.stock_data_repo = MagicMock()
    market.stock_data_repo.get.return_value = cached
    market.yahoo = MagicMock()
    market.eligibility = MagicMock()
    market.metrics = MagicMock()
    incoming = QuoteResponse(**make_quote(101, timestamp))
    market.yahoo.get_stock_snapshot.return_value = (
        incoming, FinancialsResponse(symbol="ABC", data_status="partial"),
        FinancialHistoryResponse(symbol="ABC", annual=[FinancialHistoryAnnualItem(year=2025)]),
    )
    result = market.refresh_stock("ABC", stock={"exchange": "NASDAQ"})
    assert result["refresh_status"] == "incomplete"
    for key in ("score_json", "score_calculated_at", "updated_at", "financial_history_json"):
        assert result[key] == cached[key]
    market.metrics.build_metrics.assert_not_called()
    if expected_write:
        market.stock_data_repo.save.assert_called_once_with("ABC", {"quote_json": incoming.model_dump()})
        assert result["quote_json"]["current_price"] == 101
    else:
        market.stock_data_repo.save.assert_not_called()
        assert result["quote_json"] == previous


def test_score_heartbeat_includes_measured_usage_only_after_worker_runs():
    from app import scheduler
    with patch.object(scheduler, "ScoreRefreshWorker") as worker, patch.object(
        scheduler, "_score_heartbeat", {}
    ), patch.object(scheduler, "scheduler") as scheduled:
        worker.return_value.run_multiple_batches.return_value = {
            "total_processed": 4, "total_success": 4, "total_failed": 0,
            "budget_exhausted": False, "requests": 72, "response_bytes": 400_000,
            "boundary_pauses": 1,
        }
        scheduled.running = True
        scheduler.refresh_scores()
        report = scheduler.automation_status()
    assert report["score_run_status"] == "progress"
    assert report["score_run_usage"] == {"requests": 72, "response_bytes": 400_000, "boundary_pauses": 1}
