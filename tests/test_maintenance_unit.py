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


def test_alpha_view_uses_latest_score_without_mutating_holdings():
    from datetime import datetime, timezone
    from app.services.alpha_score_view import SCORE_FIELDS, with_latest_scores
    now = datetime(2026, 12, 23, tzinfo=timezone.utc)
    original = {"symbol": "ABC", "entry_price": 100, "overall_score": 70}
    score = dict.fromkeys(SCORE_FIELDS, 0)
    rows = [{"symbol": "ABC", "score_json": score, "score_calculated_at": "2026-12-22T12:00:00"}]
    result = with_latest_scores([original], rows, now)[0]
    assert result["overall_score"] == 0 and result["score_status"] == "fresh"
    assert result["entry_price"] == original["entry_price"]
    assert original["overall_score"] == 70
    rows[0]["score_calculated_at"] = "2026-11-01T00:00:00Z"
    assert with_latest_scores([original], rows, now)[0]["score_status"] == "stale"
    rows[0]["score_json"] = {"overall_score": None}
    result = with_latest_scores([original], rows, now)[0]
    assert result["overall_score"] == 70 and result["score_status"] == "unverified"


def test_shared_transport_operation_limit_does_not_poison_next_operation():
    from app.services.yahoo_egress import SharedYahooSession
    from app.services.yahoo_run_scope import yahoo_run
    import pytest
    budget = MagicMock()
    budget.reserve.return_value = (100, 1)
    session = SharedYahooSession(max_requests=1, max_response_bytes=100, budget=budget)
    with patch("app.services.yahoo_egress.Session.request", return_value=MagicMock(content=b"OK")) as http:
        with yahoo_run():
            session.request("GET", "https://example.invalid")
            with yahoo_run():
                with pytest.raises(EgressLimitError):
                    session.request("GET", "https://example.invalid")
        with yahoo_run():
            session.request("GET", "https://example.invalid")
        assert http.call_count == 2
        assert budget.reserve.call_count == 2
        assert budget.release.call_count == 2
    session.close()


def test_queue_enrolls_only_missing_active_symbols_and_sets_alpha_priority():
    from types import SimpleNamespace
    with patch("app.services.score_refresh_worker._queue_table_exists", return_value=True), patch(
        "app.services.score_refresh_worker.MarketDataService"
    ):
        worker = ScoreRefreshWorker()
    with patch("app.services.score_refresh_worker.supabase") as db, patch(
        "app.services.score_refresh_worker.AlphaPortfolioRepository"
    ) as alpha:
        alpha.return_value.get_all.side_effect = [[{"symbol": "ALPHA"}], [{"symbol": "US"}]]
        queue = MagicMock()
        stocks = MagicMock()
        db.table.side_effect = lambda name: queue if name == "score_refresh_queue" else stocks
        queue.select.return_value.order.return_value.range.return_value.execute.return_value = SimpleNamespace(
            data=[{"symbol": "OLD"}, {"symbol": "ALPHA"}]
        )
        stocks.select.return_value.order.return_value.eq.return_value.range.return_value.execute.return_value = SimpleNamespace(
            data=[{"symbol": "ALPHA"}, {"symbol": "US"}, {"symbol": "NEW"}]
        )
        worker.prepare_queue()
        assert worker.priority_symbols == ["ALPHA", "US"]
        queue.upsert.assert_called_once_with(
            [{"symbol": "NEW"}, {"symbol": "US"}],
            on_conflict="symbol", ignore_duplicates=True, returning="minimal",
        )


def test_due_alpha_jobs_precede_general_jobs():
    from types import SimpleNamespace
    with patch("app.services.score_refresh_worker._queue_table_exists", return_value=True), patch(
        "app.services.score_refresh_worker.MarketDataService"
    ):
        worker = ScoreRefreshWorker()
    worker.priority_symbols = ["ALPHA"]
    with patch("app.services.score_refresh_worker.supabase") as db:
        due = db.table.return_value.select.return_value.in_.return_value.or_.return_value
        due.in_.return_value.order.return_value.order.return_value.limit.return_value.execute.return_value = SimpleNamespace(
            data=[{"symbol": "ALPHA", "attempts": 2}]
        )
        due.order.return_value.order.return_value.order.return_value.limit.return_value.execute.return_value = SimpleNamespace(
            data=[{"symbol": "ALPHA"}, {"symbol": "GENERAL"}]
        )
        assert worker.get_pending_symbols(2) == ["ALPHA", "GENERAL"]
        assert worker._attempts["ALPHA"] == 2


def test_worker_resumes_after_operation_limit_but_stops_on_daily_limit():
    from app.services.score_refresh_worker import RunEgressLimitError
    with patch("app.services.score_refresh_worker._queue_table_exists", return_value=True), patch(
        "app.services.score_refresh_worker.MarketDataService"
    ):
        worker = ScoreRefreshWorker()
    worker.prepare_queue = MagicMock()
    worker.recover_abandoned_locks = MagicMock()
    worker.get_pending_symbols = MagicMock(side_effect=[["A", "B"], ["B", "C"]])
    worker._claim_job = MagicMock(return_value=True)
    worker._complete_job = MagicMock()
    score = {"score_json": {"overall_score": 70}, "score_calculated_at": "actual"}
    worker.market_service.refresh_stock.side_effect = [
        score, RunEgressLimitError("operation limit"),
        score, EgressLimitError("daily request budget exhausted"),
    ]
    with patch("app.services.score_refresh_worker.MAX_BATCHES", 5):
        report = worker.run_multiple_batches()
    assert report["total_success"] == 2
    assert report["total_failed"] == 0
    assert report["operation_pauses"] == 1
    assert report["budget_exhausted"]
    assert worker.get_pending_symbols.call_count == 2


def test_worker_does_not_spin_when_first_stock_exceeds_operation_budget():
    from app.services.yahoo_egress import RunEgressLimitError
    with patch("app.services.score_refresh_worker._queue_table_exists", return_value=True), patch(
        "app.services.score_refresh_worker.MarketDataService"
    ):
        worker = ScoreRefreshWorker()
    worker.prepare_queue = MagicMock()
    worker.recover_abandoned_locks = MagicMock()
    worker.get_pending_symbols = MagicMock(return_value=["A"])
    worker._claim_job = MagicMock(return_value=True)
    worker._complete_job = MagicMock()
    worker.market_service.refresh_stock.side_effect = RunEgressLimitError("operation limit")
    report = worker.run_multiple_batches()
    assert report["budget_exhausted"]
    assert report["total_processed"] == 0
    worker.market_service.refresh_stock.assert_called_once_with("A")


def test_valuation_peer_snapshot_reuses_reads_only_within_worker_run():
    from app.services.valuation_benchmark_service import (
        ValuationBenchmarkService, valuation_peer_snapshot,
    )
    stocks, data = MagicMock(), MagicMock()
    symbols = ["A", "B", "C", "D", "E", "F"]
    stocks.list_all_active.return_value = [
        {"symbol": s, "sector": "Sector", "industry": "Industry"} for s in symbols
    ]
    data.list_all_metrics.return_value = [
        {"symbol": s, "metrics_json": {"valuation": {"pe": 10}}} for s in symbols
    ]
    with valuation_peer_snapshot():
        assert ValuationBenchmarkService(stocks, data).build_relative_pe("A", 20) == 2
        assert ValuationBenchmarkService(stocks, data).build_relative_pe("B", 30) == 3
        stocks.list_all_active.assert_called_once()
        data.list_all_metrics.assert_called_once()
    with valuation_peer_snapshot():
        assert ValuationBenchmarkService(stocks, data).build_relative_pe("A", 20) == 2
        assert stocks.list_all_active.call_count == 2
        assert data.list_all_metrics.call_count == 2


def test_operation_limit_propagates_through_provider_retry():
    import pytest
    from app.services.egress_errors import RunEgressLimitError
    from app.services.yahoo_service import YahooService
    operation = MagicMock(side_effect=RunEgressLimitError("operation exhausted"))
    with pytest.raises(RunEgressLimitError):
        YahooService()._with_transient_retries(operation)
    operation.assert_called_once()
