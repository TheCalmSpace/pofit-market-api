from datetime import timedelta
from unittest.mock import MagicMock, patch

from app.services.score_refresh_worker import ScoreRefreshWorker
from app.services.stock_data_ingestion_service import StockDataIngestionService
from app.services.yahoo_egress import EgressLimitError
from app.services.yahoo_service import SymbolNotFoundError
from app.utils.market_timestamp import parse_market_timestamp


def test_score_worker_defers_budget_without_claiming_next_symbol():
    with patch("app.services.score_refresh_worker._queue_table_exists", return_value=True), patch(
        "app.services.score_refresh_worker.MarketDataService"
    ):
        worker = ScoreRefreshWorker()
    worker.get_pending_symbols = MagicMock(return_value=["A", "B", "C"])
    worker._claim_job = MagicMock(return_value=True)
    worker._complete_job = MagicMock()
    worker.market_service.refresh_stock.side_effect = EgressLimitError("budget")
    report = worker.run_batch()
    assert report["budget_exhausted"]
    assert report["failed"] == 0 and report["processed"] == 0
    worker._claim_job.assert_called_once_with("A")
    assert worker._complete_job.call_args.kwargs["deferred"]


def test_missing_symbol_cools_down_and_next_symbol_is_processed():
    with patch("app.services.score_refresh_worker._queue_table_exists", return_value=True), patch(
        "app.services.score_refresh_worker.MarketDataService"
    ):
        worker = ScoreRefreshWorker()
    worker.get_pending_symbols = MagicMock(return_value=["A", "B"])
    worker._claim_job = MagicMock(return_value=True)
    worker._complete_job = MagicMock()
    worker.market_service.refresh_stock.side_effect = [
        SymbolNotFoundError("A"), {"score_json": {"overall_score": 0}, "score_calculated_at": "actual"}
    ]
    report = worker.run_batch()
    assert report["success"] == 1 and report["failed"] == 1
    assert worker._complete_job.call_args_list[0].args[3] == timedelta(days=7)


def test_ingestion_stops_on_budget():
    service = StockDataIngestionService(batch_size=10, market_service=MagicMock())
    service._get_nse_universe = MagicMock(return_value=[{"symbol": s} for s in ("A", "B", "C")])
    service._check_cache_status_batched = MagicMock(return_value={})
    service.market.refresh_stock.side_effect = EgressLimitError("budget")
    report = service.run()
    assert report.budget_exhausted and report.skipped == 2
    service.market.refresh_stock.assert_called_once_with("A")


def test_market_time_not_invented():
    assert parse_market_timestamp(None) is None
    assert parse_market_timestamp("2026-12-08T15:30:00") is None
    assert parse_market_timestamp("2026-12-08T15:30:00+05:30").isoformat() == "2026-12-08T10:00:00+00:00"
    assert parse_market_timestamp(0) is None
    assert parse_market_timestamp(float("nan")) is None
