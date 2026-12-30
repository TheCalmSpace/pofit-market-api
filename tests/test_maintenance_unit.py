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
    ) as alpha, patch("app.services.score_refresh_worker.DailyTopPicksRepository") as rankings:
        rankings.return_value.get_country.return_value = []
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
    data.list_all_valuation_pe.return_value = [
        {"symbol": s, "pe": 10} for s in symbols
    ]
    with valuation_peer_snapshot():
        assert ValuationBenchmarkService(stocks, data).build_relative_pe("A", 20) == 2
        assert ValuationBenchmarkService(stocks, data).build_relative_pe("B", 30) == 3
        stocks.list_all_active.assert_called_once()
        data.list_all_valuation_pe.assert_called_once()
    with valuation_peer_snapshot():
        assert ValuationBenchmarkService(stocks, data).build_relative_pe("A", 20) == 2
        assert stocks.list_all_active.call_count == 2
        assert data.list_all_valuation_pe.call_count == 2


def test_operation_limit_propagates_through_provider_retry():
    import pytest
    from app.services.egress_errors import RunEgressLimitError
    from app.services.yahoo_service import YahooService
    operation = MagicMock(side_effect=RunEgressLimitError("operation exhausted"))
    with pytest.raises(RunEgressLimitError):
        YahooService()._with_transient_retries(operation)
    operation.assert_called_once()


def test_persistent_missing_financials_backoff_is_bounded():
    from app.services.score_refresh_worker import _incomplete_retry_delay

    failed = {"status": "failed", "attempts": 2}
    assert _incomplete_retry_delay({}, False, False) == timedelta(days=1)
    assert _incomplete_retry_delay(failed, False, False) == timedelta(days=4)
    assert _incomplete_retry_delay(dict(failed, attempts=100), False, False) == timedelta(days=7)
    assert _incomplete_retry_delay(failed, True, False) == timedelta(days=1)
    assert _incomplete_retry_delay(failed, False, True) == timedelta(days=1)
    assert _incomplete_retry_delay(dict(failed, last_success_at="verified"), False, False) == timedelta(days=1)


def test_spare_quote_candidates_exclude_due_inactive_and_missing_symbols():
    from datetime import datetime, timezone
    from app.services.score_refresh_worker import _spare_quote_candidates

    now = datetime(2026, 12, 27, tzinfo=timezone.utc)
    later = "2026-12-28T00:00:00+00:00"
    rows = {
        "A": {"status": "completed", "next_retry_at": later},
        "B": {"status": "failed", "next_retry_at": later},
        "CPRX": {"status": "failed", "next_retry_at": later, "failure_reason": "Symbol not found"},
        "DUE": {"status": "pending"},
        "INACTIVE": {"status": "completed", "next_retry_at": later},
    }
    countries = dict.fromkeys(("A", "B", "CPRX", "DUE"), "US")
    assert _spare_quote_candidates(rows, countries, {"A"}, now, 0) == ["B"]


def test_optional_quote_uses_same_run_and_never_claims_financial_job():
    from app.services.yahoo_run_scope import RunUsage

    with patch("app.services.score_refresh_worker._queue_table_exists", return_value=True), patch(
        "app.services.score_refresh_worker.MarketDataService"
    ):
        worker = ScoreRefreshWorker()
    worker._queue_rows = {"A": {"status": "completed", "next_retry_at": "2099-01-01T00:00:00+00:00"}}
    worker._active_countries = {"A": "IN"}
    worker._claim_job = MagicMock()
    worker.market_service.stock_data_repo.get_quote_data_many.return_value = [
        {"symbol": "A", "quote_json": {"current_price": 100, "market_timestamp": "2020-01-01T00:00:00+00:00"}}
    ]
    usage = RunUsage(requests=38, bytes=100)
    def refresh(symbol):
        usage.requests += 2
        usage.bytes += 100
        return {"quote_json": {"current_price": 101, "market_timestamp": "2020-01-02T00:00:00+00:00"}}
    worker.market_service.refresh_quote.side_effect = refresh
    report = {"requests": 38, "response_bytes": 100}
    worker._refresh_spare_quote(usage, report)
    assert report == {"requests": 40, "response_bytes": 200, "quote_attempts": 1, "quote_updates": 1}
    worker._claim_job.assert_not_called()
    worker.market_service.refresh_stock.assert_not_called()
    # No quote is started if remaining capacity is too small.
    worker.market_service.refresh_quote.reset_mock()
    worker._refresh_spare_quote(RunUsage(requests=49), {})
    worker.market_service.refresh_quote.assert_not_called()


def test_non_finite_growth_inputs_do_not_enter_legacy_or_current_average():
    from app.models.metrics import GrowthMetrics, MetricsResponse
    from app.services.score_service import ScoreService
    from app.services.score_integrity import score_components
    from app.services.growth_coverage import growth_coverage
    from app.utils.math_utils import calculate_cagr

    growth = GrowthMetrics(revenue_cagr_3y=12.5, eps_cagr_3y=float("inf"),
                           free_cash_flow_cagr_3y=float("nan"))
    metrics = MetricsResponse(symbol="ABC", growth=growth, quality={}, financial_strength={}, valuation={})
    legacy, _ = score_components(metrics.model_dump(), legacy_version="v1")
    assert legacy["growth_score"] == 50
    assert ScoreService().build_score(metrics).growth_score == 45
    assert growth_coverage({"growth": growth.model_dump()})["growth_input_count"] == 1
    assert calculate_cagr(100, float("inf"), 3) is None
    assert calculate_cagr(float("nan"), 110, 3) is None
    assert calculate_cagr(100, 133.1, 3) == 10


def test_recent_rankings_require_complete_unique_fresh_published_rows():
    from datetime import datetime, timezone
    from app.services.score_refresh_worker import _recent_ranking_symbols

    now = datetime(2026, 12, 30, tzinfo=timezone.utc)
    rows = [{"country": "IN", "symbol": f"IN{i}", "rank": i,
             "generated_at": now.isoformat()} for i in range(1, 51)]
    repo = MagicMock()
    repo.get_country.side_effect = [rows, RuntimeError("unavailable")]
    assert _recent_ranking_symbols(repo, now) == {r["symbol"] for r in rows}
    repo.get_country.side_effect = [rows[:-1], []]
    assert _recent_ranking_symbols(repo, now) == set()
    repo.get_country.side_effect = [[{**r, "generated_at": "2026-12-01T00:00:00Z"} for r in rows], []]
    assert _recent_ranking_symbols(repo, now) == set()
    repo.get_country.side_effect = [[{**r, "symbol": "DUP"} for r in rows], []]
    assert _recent_ranking_symbols(repo, now) == set()


def test_ranked_and_general_lanes_rotate_without_displacing_alpha():
    from datetime import datetime, timezone
    from app.services.score_refresh_worker import _fair_due_rows

    now = datetime(2026, 12, 30, tzinfo=timezone.utc)
    symbols = ["A", "RIN", "RUS", "GIN", "GUS", "LATER", "INACTIVE"]
    rows = [{"symbol": s, "priority": 5, "status": "pending"} for s in symbols]
    countries = {"A": "IN", "RIN": "IN", "RUS": "US", "GIN": "IN", "GUS": "US",
                 "LATER": "US"}
    rows[5]["next_retry_at"] = (now + timedelta(days=1)).isoformat()
    rank = {"A", "RIN", "RUS", "LATER", "INACTIVE"}
    def selected(limit=10, attempted=()):
        return [r["symbol"] for r in _fair_due_rows(
            rows, countries, ["A"], now, set(attempted), limit, rank)]
    assert selected() == ["A", "RIN", "GIN", "RUS", "GUS"]
    assert selected(2) == ["A", "RIN"]
    rows[1]["last_attempt_at"] = now.isoformat()
    assert selected(2, ["RIN"]) == ["A", "GIN"]
    # With both lanes recently attempted, choosing the least recent lane
    # also works on the next invocation (no in-memory attempted set).
    rows[3]["last_attempt_at"] = (now + timedelta(seconds=1)).isoformat()
    assert selected(2) == ["A", "RUS"]
    assert "LATER" not in selected() and "INACTIVE" not in selected()


def test_queue_uses_ranking_priorities_and_preserves_attempt_counts():
    from datetime import datetime, timezone
    with patch("app.services.score_refresh_worker._queue_table_exists", return_value=True), patch(
        "app.services.score_refresh_worker.MarketDataService"
    ):
        worker = ScoreRefreshWorker()
    worker.priority_symbols = ["A"]
    worker.ranking_symbols = {"R"}
    worker._active_countries = {"A": "IN", "R": "US", "G": "IN"}
    worker._queue_rows = {
        key: {"symbol": key, "priority": 5, "status": "pending", "attempts": i}
        for i, key in enumerate(["A", "R", "G"])
    }
    assert worker.get_pending_symbols(3) == ["A", "R", "G"]
    assert worker._attempts == {"A": 0, "R": 1, "G": 2}
