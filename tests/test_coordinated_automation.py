import asyncio
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.services.alpha_close_dates import completed_date_cutoff, session_cutoff_timestamp
from app.services.alpha_price_service import AlphaPriceService
from app.services.historical_price_service import HistoricalPriceService
from app.services.yahoo_egress import EgressLimitError
from app.models.quote import HistoricalPrice, HistoricalResponse
from app.scheduler import generate_india


def test_completed_cutoffs_follow_market_local_time():
    assert completed_date_cutoff("IN", datetime(2026, 12, 23, 9, tzinfo=timezone.utc)) == date(2026, 12, 22)
    assert completed_date_cutoff("IN", datetime(2026, 12, 23, 12, tzinfo=timezone.utc)) == date(2026, 12, 23)
    assert completed_date_cutoff("US", datetime(2026, 12, 23, 1, tzinfo=timezone.utc)) == date(2026, 12, 22)
    assert completed_date_cutoff("US", datetime(2026, 7, 1, 20, tzinfo=timezone.utc)) == date(2026, 6, 30)
    assert session_cutoff_timestamp("US", date(2026, 12, 22)).endswith("-05:00")
    assert session_cutoff_timestamp("US", date(2026, 7, 1)).endswith("-04:00")


def test_coordinated_scheduler_does_not_register_duplicate_ingestion():
    from app import scheduler
    fake = MagicMock()
    fake.running = False
    with patch.object(scheduler, "scheduler", fake), patch.object(scheduler, "coordinated_automation", return_value=True), patch.object(scheduler, "_scheduler_started", False), patch.object(scheduler, "_audit_alpha_from_cache") as warm:
        scheduler.start_scheduler()
        assert [call.args for call in warm.call_args_list] == [("IN",), ("US",)]
    ids = {call.kwargs["id"] for call in fake.add_job.call_args_list}
    assert ids == {"score_refresh", "alpha_prices_in", "alpha_prices_us", "india_top_picks", "usa_top_picks", "top_picks_retry_in", "top_picks_retry_us", "alpha_entry_refs_in", "alpha_entry_refs_us"}
    jobs = {call.kwargs["id"]: call.kwargs for call in fake.add_job.call_args_list}
    assert jobs["score_refresh"]["next_run_time"] < jobs["alpha_prices_in"]["next_run_time"]
    assert jobs["alpha_prices_in"]["next_run_time"] < jobs["alpha_prices_us"]["next_run_time"]
    assert jobs["alpha_prices_in"]["max_instances"] == 1
    assert jobs["alpha_prices_us"]["max_instances"] == 1


def test_coordinated_ranking_does_not_publish_legacy_nav():
    from app import scheduler
    with patch.object(scheduler, "coordinated_automation", return_value=True), patch.object(scheduler, "DailyTopPicksService") as daily, patch.object(scheduler, "AlphaPortfolioService") as alpha, patch.object(scheduler, "PerformanceService") as perf:
        daily.return_value.generate_country.return_value = [{"symbol": "A"}]
        generate_india()
        daily.return_value.generate_country.assert_called_once_with("IN", refresh_budget=0, quote_refresh_budget=0)
        alpha.return_value.reconcile_market.assert_not_called()
        perf.assert_not_called()


def bar(day, close):
    return HistoricalPrice(date=date.fromisoformat(day), close=close)


def response(symbol="ABC", bars=None):
    return HistoricalResponse(symbol=symbol, period="1mo", interval="1d",
        prices=bars if bars is not None else [bar("2026-12-21", 100), bar("2026-12-22", 101), bar("2026-12-23", 200)])


def test_alpha_close_job_includes_removed_holdings_and_excludes_open_session():
    svc = AlphaPriceService.__new__(AlphaPriceService)
    svc.yahoo = MagicMock()
    svc.yahoo.get_historical_prices.return_value = response()
    svc.price_service = MagicMock()
    svc.price_service.store_prices.side_effect = lambda symbol, rows, source: len(rows)
    svc.price_service.has_verified_daily_bars.return_value = False
    svc._resolve_symbol = lambda s: s
    with patch("app.services.alpha_price_service.supabase") as db, patch("app.services.alpha_price_service.AlphaHistoryRepository") as history:
        db.table.return_value.select.return_value.eq.return_value.execute.return_value = SimpleNamespace(data=[{"symbol": "NEW"}])
        history.return_value.get_events_before.side_effect = [
            [{"symbol": "OLD", "action": "ADD"}],
            [{"symbol": "ORIGINAL", "action": "ADD"}],
        ]
        report = svc.refresh_recent_market("IN", datetime(2026, 12, 23, 9, tzinfo=timezone.utc))
    assert [call.args[1] for call in history.return_value.get_events_before.call_args_list] == [
        "2026-12-21T15:30:00+05:30", "2026-09-15T15:30:00+05:30"
    ]
    assert report["session"] == "2026-12-22"
    assert report["previous_session"] == "2026-12-21"
    assert set(report["covered"]) == {"^NSEI", "NEW", "OLD", "ORIGINAL"}
    assert [call.args[0] for call in svc.yahoo.get_historical_prices.call_args_list] == [
        "^NSEI", "NEW", "OLD", "ORIGINAL"
    ]
    for call in svc.price_service.store_prices.call_args_list:
        assert call.kwargs["source"] == "yahoo_alpha_daily"
        assert all(b["date"] <= "2026-12-22" for b in call.args[1])


def test_alpha_budget_pause_marks_remaining_symbols_and_stops():
    svc = AlphaPriceService.__new__(AlphaPriceService)
    svc.yahoo = MagicMock()
    svc.yahoo.get_historical_prices.side_effect = [response(), EgressLimitError("budget")]
    svc.price_service = MagicMock()
    svc.price_service.store_prices.side_effect = lambda symbol, rows, source: len(rows)
    svc.price_service.has_verified_daily_bars.return_value = False
    svc._resolve_symbol = lambda s: s
    with patch("app.services.alpha_price_service.supabase") as db, patch("app.services.alpha_price_service.AlphaHistoryRepository") as history:
        db.table.return_value.select.return_value.eq.return_value.execute.return_value = SimpleNamespace(data=[{"symbol": "A"}, {"symbol": "B"}])
        history.return_value.get_events_before.return_value = []
        report = svc.refresh_recent_market("IN", datetime(2026, 12, 23, 9, tzinfo=timezone.utc))
    assert report["budget_paused"] and report["missing"] == ["A", "B"]
    assert svc.yahoo.get_historical_prices.call_count == 2


def test_quote_cache_uses_provider_timestamp_and_only_price_refresh():
    from fastapi import BackgroundTasks
    from app.routers import quote
    tasks = BackgroundTasks()
    value = {"symbol": "ABC", "company_name": "ABC", "current_price": 100,
             "market_timestamp": datetime.now(timezone.utc).isoformat()}
    with patch.object(quote, "stock_data_repo") as repo, patch.object(quote, "market_service") as market:
        repo.get_quote_data.return_value = {"quote_json": value}
        assert quote.get_quote("ABC", tasks).current_price == 100
        market.refresh_quote.assert_not_called()
        assert not tasks.tasks
        value["market_timestamp"] = "2026-01-01T00:00:00Z"
        market.refresh_quote.side_effect = EgressLimitError("budget")
        assert quote.get_quote("ABC", tasks).current_price == 100
        market.refresh_quote.assert_not_called()
        assert len(tasks.tasks) == 1
        # Running the background task must not raise on egress exhaustion.
        with patch.object(quote, "_last_quote_refresh", None), patch.object(quote, "_quote_refresh_attempts", OrderedDict()):
            asyncio.run(tasks())
        market.refresh_quote.assert_called_once_with("ABC")
        market.get_stock.assert_not_called()


def test_daily_cache_does_not_claim_short_or_incomplete_period():
    today = date(2026, 12, 23)
    assert HistoricalPriceService._start_date("1mo", today) == date(2026, 11, 23)
    assert HistoricalPriceService._start_date("5d", today) is None
    assert not HistoricalPriceService.covers_requested_period([{"date": "2026-12-22"}], "1mo", today)
    days = [today - timedelta(days=i) for i in range(1, 31)]
    valid = [{"date": d.isoformat()} for d in days if d.weekday() < 5]
    assert HistoricalPriceService.covers_requested_period(valid, "1mo", today)


def test_intraday_history_never_reads_or_writes_daily_cache():
    from app.routers import historical
    with patch.object(historical, "historical_price_service") as cache, patch.object(historical, "_resolve_symbol", return_value="ABC"), patch.object(historical.yahoo_service, "get_historical_prices", return_value=response()):
        historical.get_historical_prices("ABC", "1mo", "1h")
        cache.get_cached_prices.assert_not_called()
        cache.store_prices.assert_not_called()


def test_health_ledger_read_only(tmp_path):
    import sqlite3
    from run_health_check import ledger_status
    absent = tmp_path / "absent.sqlite3"
    assert ledger_status(absent)["status"] == "missing" and not absent.exists()
    path = tmp_path / "ledger.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE egress_daily(day TEXT, used_bytes INTEGER, request_count INTEGER)")
        conn.execute("INSERT INTO egress_daily VALUES (?, ?, ?)", (datetime.now(timezone.utc).date().isoformat(), 42, 3))
    result = ledger_status(path)
    assert result["accounted_bytes"] == 42 and result["requests"] == 3


def test_growth_coverage_distinguishes_missing_and_real_zero():
    from app.services.growth_coverage import growth_coverage
    assert growth_coverage(None)["growth_input_status"] == "unverified"
    assert growth_coverage({"growth": {}})["growth_input_status"] == "missing"
    result = growth_coverage({"growth": {"revenue_cagr_3y": 0}})
    assert result == {"growth_input_status": "partial", "growth_input_count": 1,
                      "growth_confidence": "low"}
    assert growth_coverage({"growth": {"revenue_cagr_3y": 0, "eps_cagr_3y": -2,
        "free_cash_flow_cagr_3y": 3}})["growth_input_status"] == "available"


def test_membership_replay_detects_orphan_events_and_duplicate_holdings():
    from app.services.alpha_membership_audit import membership_audit
    events = [{"symbol": "A", "action": "ADD"}, {"symbol": "OLD", "action": "ADD"},
              {"symbol": "B", "action": "ADD"}, {"symbol": "B", "action": "REMOVE"}]
    result = membership_audit([{"symbol": "A"}], events)
    assert not result["consistent"] and result["history_only"] == ["OLD"]
    assert not membership_audit([{"symbol": "A"}, {"symbol": "A"}], events[:1])["consistent"]


def test_coordinated_rank_pauses_rebalance_on_inconsistent_event_history():
    from app import scheduler
    with patch.object(scheduler, "coordinated_automation", return_value=True), patch.object(scheduler, "DailyTopPicksService") as daily, patch.object(scheduler, "AlphaPortfolioService") as alpha, patch.object(scheduler, "PerformanceService") as perf:
        daily.return_value.generate_country.return_value = [{"symbol": str(i)} for i in range(15)]
        alpha.return_value.audit_membership.return_value = {"consistent": False}
        generate_india()
        alpha.return_value.reconcile_market.assert_not_called()
        perf.assert_not_called()


def test_default_owner_is_oracle_and_legacy_is_explicit(monkeypatch):
    from app.services.automation_mode import coordinated_automation
    monkeypatch.delenv("POFIT_AUTOMATION_OWNER", raising=False)
    assert coordinated_automation()
    monkeypatch.setenv("POFIT_AUTOMATION_OWNER", "legacy")
    assert not coordinated_automation()


def test_scheduled_actions_fallback_only_skips_for_recent_healthy_oracle(monkeypatch):
    from app.services.automation_mode import oracle_score_worker_is_active
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setenv("POFIT_AUTOMATION_OWNER", "oracle")
    with patch("app.services.automation_mode.requests.get") as get:
        heartbeat = {
            "owner": "oracle", "scheduler_running": True,
            "score_job_registered": True, "score_run_status": "progress",
            "score_run_at": datetime.now(timezone.utc).isoformat(),
        }
        get.return_value.json.return_value = heartbeat
        assert oracle_score_worker_is_active()
        heartbeat["score_run_status"] = "failed"
        assert not oracle_score_worker_is_active()
        heartbeat["score_run_status"] = "progress"
        heartbeat["score_run_at"] = (datetime.now(timezone.utc) - timedelta(hours=8)).isoformat()
        assert not oracle_score_worker_is_active()
        monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
        get.reset_mock()
        assert not oracle_score_worker_is_active()
        get.assert_not_called()


def test_automation_heartbeat_is_read_only(monkeypatch):
    from app import scheduler
    monkeypatch.setenv("POFIT_AUTOMATION_OWNER", "oracle")
    stamp = datetime.now(timezone.utc).isoformat()
    with patch.object(scheduler, "scheduler") as sched, patch.object(
        scheduler, "_score_heartbeat", {"score_run_at": stamp, "score_run_status": "progress"}
    ), patch.object(scheduler, "_ranking_retry_heartbeat", {}), patch.object(scheduler, "ledger_usage", return_value={"status": "available", "today_requests": 12}):
        sched.running = True
        sched.get_job.return_value = object()
        report = scheduler.automation_status()
    assert report == {"owner": "oracle", "scheduler_running": True,
                      "score_job_registered": True, "score_run_at": stamp,
                      "score_run_status": "progress",
                      "ranking_retries": {"IN": {}, "US": {}},
                      "egress": {"status": "available", "today_requests": 12}}


def test_coordinated_mode_does_not_publish_unverified_nav(monkeypatch):
    from app.routers import alpha
    monkeypatch.setenv("POFIT_AUTOMATION_OWNER", "oracle")
    with patch.object(alpha, "perf_repo") as repo:
        repo.get_latest.return_value = {"portfolio_nav": 107, "benchmark_nav": 110,
                                        "date": "2026-12-23"}
        result = alpha.performance("IN")
        assert result["status"] == "not_available"
        assert result["alpha"] is None
        assert result["portfolio_nav"] is None
        assert result["benchmark_nav"] is None
        assert result["portfolio_return"] is None
    report = alpha.alpha_performance_report("US", "since-inception")
    assert report["status"] == "not_available"
    assert report["excess_return"] is None


def test_growth_confidence_is_coverage_based_not_score_based():
    from app.services.growth_coverage import growth_coverage

    assert growth_coverage(None)["growth_confidence"] == "unverified"
    assert growth_coverage({"growth": {}})["growth_confidence"] == "unavailable"
    assert growth_coverage({"growth": {"revenue_cagr_3y": 100}})["growth_confidence"] == "low"
    assert growth_coverage({"growth": {"revenue_cagr_3y": 0, "eps_cagr_3y": -10}})["growth_confidence"] == "moderate"
    assert growth_coverage({"growth": {"revenue_cagr_3y": 0, "eps_cagr_3y": -10,
                                      "free_cash_flow_cagr_3y": 5}})["growth_confidence"] == "high"



@pytest.mark.parametrize("market,first,late", [
    ("IN", (8, 45), (9, 5)),
    ("US", (12, 30), (18, 20)),
])
def test_ranking_retry_schedule_has_two_premarket_attempts_and_restart_recovery(market, first, late):
    from zoneinfo import ZoneInfo
    from app.scheduler import _ranking_retry_schedule
    zone = ZoneInfo("Asia/Kolkata")
    now = datetime(2026, 12, 31, 6, tzinfo=zone)
    schedule = _ranking_retry_schedule(market, now)
    assert "next_run_time" not in schedule
    trigger = schedule["trigger"]
    initial = trigger.get_next_fire_time(None, now)
    assert (initial.hour, initial.minute) == first
    second = trigger.get_next_fire_time(initial, initial)
    assert (second.hour, second.minute) == late
    restart = initial + timedelta(minutes=5)
    assert _ranking_retry_schedule(market, restart)["next_run_time"] == restart + timedelta(minutes=2)
    restart_after_final = second + timedelta(minutes=1)
    assert _ranking_retry_schedule(market, restart_after_final)["next_run_time"] == restart_after_final + timedelta(minutes=2)
    opening = datetime(2026, 12, 31, 9, 15, tzinfo=zone) if market == "IN" else datetime(2026, 12, 31, 20, 0, tzinfo=zone)
    assert "next_run_time" not in _ranking_retry_schedule(market, opening - timedelta(minutes=1))
    assert "next_run_time" not in _ranking_retry_schedule(market, opening)


def test_us_close_job_also_fills_original_only_holdings():
    svc = AlphaPriceService.__new__(AlphaPriceService)
    svc.yahoo = MagicMock()
    svc.yahoo.get_historical_prices.return_value = response()
    svc.price_service = MagicMock()
    svc.price_service.store_prices.side_effect = lambda symbol, rows, source: len(rows)
    svc.price_service.has_verified_daily_bars.return_value = False
    svc._resolve_symbol = lambda s: s
    with patch("app.services.alpha_price_service.supabase") as db, patch("app.services.alpha_price_service.AlphaHistoryRepository") as history:
        db.table.return_value.select.return_value.eq.return_value.execute.return_value = SimpleNamespace(data=[{"symbol": "NEW"}])
        history.return_value.get_events_before.side_effect = [
            [{"symbol": "OLD", "action": "ADD"}],
            [{"symbol": "ORIGINAL", "action": "ADD"}, {"symbol": "CPRX", "action": "ADD"}],
        ]
        report = svc.refresh_recent_market("US", datetime(2026, 12, 23, 9, tzinfo=timezone.utc))
    assert set(report["covered"]) == {"^IXIC", "NEW", "OLD", "ORIGINAL"}
    assert report["unrecoverable_original"] == ["CPRX"] and not report["missing"]
    assert [call.args[0] for call in svc.yahoo.get_historical_prices.call_args_list] == [
        "^IXIC", "NEW", "OLD", "ORIGINAL"]
