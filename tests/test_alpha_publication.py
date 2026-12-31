from datetime import date, datetime, timezone
from math import isclose
from unittest.mock import MagicMock, patch

import pytest

from app.scheduler import generate_india
from app.services import alpha_verified_reporting as reporting
from app.services.alpha_membership_audit import membership_audit
from app.services.alpha_verified_reconstruction import reconstruct, expected_sessions


def result_with_gap():
    end = date(2026, 11, 9)
    days = [d for d in expected_sessions("IN", end) if d != "2026-11-08"]
    prices = {"^NSEI": {d: 100 for d in days}, "A": {d: 100 for d in days}}
    prices["A"][days[-1]] = 90
    prices["^NSEI"][days[-1]] = 110
    events = [{"id": 1, "symbol": "A", "action": "ADD",
               "performed_at": "2026-09-13T00:00:00+00:00"}]
    return reconstruct("IN", end, events, prices, final_holdings=["A"])


def test_india_report_excess_units_warning_and_no_legacy_read(monkeypatch):
    from app.routers import alpha
    monkeypatch.setenv("POFIT_AUTOMATION_OWNER", "oracle")
    with patch.object(reporting, "_reports", {}), patch.object(alpha, "perf_repo") as legacy:
        reporting.record_verified_audit("IN", result_with_gap())
        summary = alpha.performance("IN")
        report = alpha.alpha_performance_report("IN", "since-inception")
        assert summary["verified_cumulative"] and report["verified_cumulative"]
        assert isclose(summary["portfolio_return"], -10)
        assert isclose(summary["alpha"], -20)
        assert isclose(report["alpha"], -20)
        assert isclose(report["excess_return"], -.2)
        assert isclose(summary["original_alpha"], -20)
        assert isclose(summary["original_portfolio_return"], -10)
        assert summary["date"] == "2026-11-09" and summary["holdings_count"] == 1
        assert not summary["daily_complete"] and "2026-11-08" in summary["coverage_warning"]
        assert report["omitted_special_sessions"] == ["2026-11-08"]
        legacy.get_latest.assert_not_called()


def test_independent_baskets_and_full_period_coverage():
    with patch.object(reporting, "_reports", {}):
        r = result_with_gap()
        reporting.record_verified_audit("IN", r)
        assert reporting.get_verified_report("IN", "1m")["status"] == "available"
        assert reporting.get_verified_report("IN", "6m")["status"] == "not_available"
        assert reporting.get_verified_report("US", "since-inception")["portfolio_return"] is None
        r["original"]["status"] = "incomplete"
        reporting.record_verified_audit("IN", r)
        partial = reporting.get_verified_report("IN", "since-inception")
        assert partial["status"] == "available" and partial["original_portfolio_return"] is None
        assert "Original portfolio comparison is unavailable" in partial["coverage_warning"]
        r["rebalanced"]["status"] = "incomplete"
        reporting.record_verified_audit("IN", r)
        assert reporting.get_verified_report("IN", "since-inception")["status"] == "not_available"


def test_membership_duplicate_add_blocks_even_when_set_matches():
    events = [{"symbol": "A", "action": "ADD"}] * 2
    actual = membership_audit([{"symbol": "A"}], events)
    assert not actual["consistent"] and actual["invalid_events"] == ["A"]


def test_verified_rebalance_passes_full_set_once_without_legacy_writes():
    from app.services.alpha_portfolio_service import AlphaPortfolioService
    service = AlphaPortfolioService.__new__(AlphaPortfolioService)
    service.alpha_repo = MagicMock()
    service.logger = MagicMock()
    service.market = MagicMock()
    service.market.ensure_alpha_entry_reference.return_value = True
    current = [{"symbol": f"A{i}"} for i in range(15)]
    picks = [{"symbol": f"B{i}"} for i in range(15)]
    service.alpha_repo.get_all.return_value = current
    service.alpha_repo.reconcile_verified.return_value = 15
    service.alpha_repo.recover_inactive.return_value = {"status": "healthy", "holdings": 15}
    now = datetime(2026, 12, 28, 2, tzinfo=timezone.utc)
    assert service.reconcile_verified_market("IN", picks, now) == 15
    service.alpha_repo.recover_inactive.assert_called_once_with("IN", "2026-12-24")
    service.alpha_repo.reconcile_verified.assert_called_once_with(
        "IN", [r["symbol"] for r in current], [r["symbol"] for r in picks], "2026-12-24"
    )
    with pytest.raises(ValueError):
        service.reconcile_verified_market("IN", picks[:14], now)
    service.alpha_repo.reconcile_verified.assert_called_once()
    service.alpha_repo.update.assert_not_called()
    service.alpha_repo.delete.assert_not_called()
    service.alpha_repo.insert_one.assert_not_called()


def test_weekend_does_not_change_alpha_membership():
    from app.services.alpha_portfolio_service import AlphaPortfolioService
    service = AlphaPortfolioService.__new__(AlphaPortfolioService)
    service.alpha_repo = MagicMock()
    service.logger = MagicMock()
    holdings = [{"symbol": f"A{i}"} for i in range(15)]
    service.alpha_repo.get_all.return_value = holdings
    assert service.reconcile_verified_market(
        "IN", holdings, datetime(2026, 12, 27, 2, tzinfo=timezone.utc)
    ) == 15
    service.alpha_repo.reconcile_verified.assert_not_called()


def test_coordinated_scheduler_uses_atomic_reconciliation():
    from app import scheduler
    with patch.object(scheduler, "coordinated_automation", return_value=True), \
            patch.object(scheduler, "DailyTopPicksService") as daily, \
            patch.object(scheduler, "AlphaPortfolioService") as alpha, \
            patch.object(scheduler, "PerformanceService") as legacy:
        picks = [{"symbol": f"A{i}"} for i in range(15)]
        daily.return_value.generate_country.return_value = picks
        alpha.return_value.audit_membership.return_value = {"consistent": True}
        # The function imported at collection time is tested with all writers mocked.
        generate_india()
        alpha.return_value.reconcile_verified_market.assert_called_once_with("IN", picks)
        alpha.return_value.reconcile_market.assert_not_called()
        legacy.assert_not_called()


def test_official_membership_audit_uses_inception_boundary():
    from app.services.alpha_portfolio_service import AlphaPortfolioService
    svc = AlphaPortfolioService.__new__(AlphaPortfolioService)
    svc.alpha_repo, svc.history_repo = MagicMock(), MagicMock()
    svc.alpha_repo.get_all.return_value = [{"symbol": "A"}]
    svc.history_repo.get_events_before.return_value = [{"symbol": "A", "action": "ADD"}]
    assert svc.audit_membership("IN")["consistent"]
    assert svc.history_repo.get_events_before.call_args.kwargs["since"] == "2026-09-12T00:00:00+05:30"

@pytest.mark.parametrize("market", ["IN", "US"])
@pytest.mark.parametrize("status", ["replaced", "blocked"])
def test_vacancy_recovery_never_churns_or_partially_mutates(market, status):
    from app.services.alpha_portfolio_service import AlphaPortfolioService
    service = AlphaPortfolioService.__new__(AlphaPortfolioService)
    service.alpha_repo, service.logger = MagicMock(), MagicMock()
    service.market = MagicMock()
    service.market.ensure_alpha_entry_reference.return_value = True
    holdings = [{"symbol": f"A{i}"} for i in range(15)]
    picks = [{"symbol": f"B{i}"} for i in range(15)]
    service.alpha_repo.get_all.return_value = holdings
    service.alpha_repo.recover_inactive.return_value = {"status": status}
    now = datetime(2026, 12, 28, 2, tzinfo=timezone.utc)
    assert service.reconcile_verified_market(market, picks, now) == 15
    service.alpha_repo.recover_inactive.assert_called_once_with(market, "2026-12-24")
    service.alpha_repo.reconcile_verified.assert_not_called()
    service.alpha_repo.delete.assert_not_called()
    service.alpha_repo.insert_one.assert_not_called()


def test_reconstructed_is_separate_from_actual_us_inception():
    from app.routers import alpha
    end = date(2026, 9, 15)
    days = expected_sessions("US", end)
    prices = {"^IXIC": {day: 100 for day in days},
              "A": {days[0]: 100, days[1]: 110},
              "B": {days[0]: 100, days[1]: 120}}
    events = [{"id": i, "symbol": symbol, "action": "ADD",
               "performed_at": "2026-09-13T00:00:00+00:00"}
              for i, symbol in enumerate(["A", "B", "CPRX"], 1)]
    from app.services.alpha_verified_reconstruction import reconstruct_us_inception_without_cprx
    official = reconstruct("US", end, events, prices)
    assert official["original"]["status"] == "incomplete"
    reconstructed = reconstruct_us_inception_without_cprx(official, events, prices)
    assert reconstructed["holdings_count"] == 2 and reconstructed["initial_holdings_count"] == 3
    assert isclose(reconstructed["portfolio_nav"], 115)
    official["reconstructed_inception"] = reconstructed
    with patch.object(reporting, "_reports", {}), patch.object(alpha, "coordinated_automation", return_value=True):
        reporting.record_verified_audit("US", official)
        summary = alpha.performance("US")
        assert summary["portfolio_return"] is None
        assert summary["forward_performance"]["portfolio_return"] is None
        report = summary["reconstructed_inception"]
        assert report["hypothetical"] and report["excluded_symbols"] == ["CPRX"]
        assert not report["verified_cumulative"] and isclose(report["portfolio_return"], 15)
        del prices["B"][days[1]]
        official["reconstructed_inception"] = reconstruct_us_inception_without_cprx(official, events, prices)
        assert official["reconstructed_inception"]["status"] == "blocked"
        reporting.record_verified_audit("US", official)
        assert alpha.performance("US")["reconstructed_inception"]["portfolio_return"] is None


def test_restart_restores_verified_report_before_scheduler_starts():
    from app import scheduler
    from app.routers import alpha

    fake = MagicMock()
    fake.running = False
    india = result_with_gap()
    us = {"market": "US", "status": "blocked", "reason": "missing_closes"}
    with patch.object(reporting, "_reports", {}), \
            patch.object(scheduler, "scheduler", fake), \
            patch.object(scheduler, "_scheduler_started", False), \
            patch.object(scheduler, "_alpha_audit_heartbeat", {}), \
            patch.object(scheduler, "coordinated_automation", return_value=True), \
            patch.object(alpha, "coordinated_automation", return_value=True), \
            patch.object(scheduler, "audit_cached_market", side_effect=[india, us]) as audit, \
            patch.object(scheduler, "AlphaPriceService") as provider, \
            patch.object(scheduler, "PerformanceService") as legacy:
        # The process has no in-memory reports after restarting.
        assert not reporting.get_verified_report("IN", "since-inception")["verified_cumulative"]
        def check_before_start():
            assert alpha.performance("IN")["verified_cumulative"]
            assert alpha.performance("US")["portfolio_return"] is None
        fake.start.side_effect = check_before_start
        scheduler.start_scheduler()
        assert [call.args for call in audit.call_args_list] == [("IN",), ("US",)]
        assert scheduler._alpha_audit_heartbeat["IN"]["status"] == "audit_only"
        fake.start.assert_called_once()
        provider.assert_not_called()
        legacy.assert_not_called()


def test_startup_audit_error_does_not_stop_api_or_publish_unverified_values():
    from app import scheduler

    fake = MagicMock()
    fake.running = False
    with patch.object(reporting, "_reports", {}), \
            patch.object(scheduler, "scheduler", fake), \
            patch.object(scheduler, "_scheduler_started", False), \
            patch.object(scheduler, "_alpha_audit_heartbeat", {}), \
            patch.object(scheduler, "coordinated_automation", return_value=True), \
            patch.object(scheduler, "audit_cached_market", side_effect=RuntimeError("database offline")), \
            patch.object(scheduler, "AlphaPriceService") as provider:
        scheduler.start_scheduler()
        fake.start.assert_called_once()
        assert reporting.get_verified_report("IN", "since-inception")["status"] == "not_available"
        assert scheduler._alpha_audit_heartbeat["IN"]["reason"] == "cache_audit_error"
        assert scheduler._alpha_audit_heartbeat["US"]["reason"] == "cache_audit_error"
        provider.assert_not_called()


def test_rolling_month_uses_verified_previous_close_and_rebases_both_navs():
    r = result_with_gap()
    report = reporting.build_verified_report("IN", r, "1m")
    # Oct 9 is the actual trailing baseline; the portfolio began Sep 15.
    assert report["date_start"] == "2026-10-09"
    assert report["date_end"] == "2026-11-09"
    assert isclose(report["portfolio_return"], -.1)
    assert isclose(report["benchmark_return"], .1)
    assert isclose(report["alpha"], -20)
    assert not report["daily_complete"]
    assert reporting.build_verified_report("IN", r, "3m") is None


def test_rebalanced_verified_prefix_is_dated_and_not_fabricated():
    from app.services.alpha_verified_reconstruction import latest_verified_prefix
    end = date(2026, 12, 28)
    days = [d for d in expected_sessions("IN", end) if d != "2026-11-08"]
    prices = {"^NSEI": {d: 100 for d in days}, "A": {d: 102 for d in days[:-1]}}
    events = [{"id": 1, "symbol": "A", "action": "ADD",
               "performed_at": "2026-09-13T00:00:00+00:00"}]
    result = reconstruct("IN", end, events, prices)
    assert result["rebalanced"]["status"] == "incomplete"
    result["latest_verified"] = latest_verified_prefix("IN", end, events, prices, result)
    with patch.object(reporting, "_reports", {}):
        reporting.record_verified_audit("IN", result)
        report = reporting.get_verified_report("IN", "since-inception")
        assert report["date_end"] == "2026-12-24"
        assert report["verified_cumulative"]
        assert "2026-12-28 is incomplete" in report["coverage_warning"]
        assert reporting.get_verified_report("IN", "1m")["date_end"] == "2026-12-24"
        reporting.record_verified_audit("IN", {"market": "IN", "status": "blocked", "reason": "membership_mismatch"})
        assert reporting.get_verified_report("IN", "since-inception")["status"] == "not_available"


def test_missing_benchmark_prefix_does_not_skip_gap():
    from app.services.alpha_verified_reconstruction import latest_verified_prefix
    end = date(2026, 12, 28)
    days = [d for d in expected_sessions("IN", end) if d != "2026-11-08"]
    prices = {"^NSEI": {d: 100 for d in days if d != "2026-12-22"},
              "A": {d: 100 for d in days}}
    events = [{"id": 1, "symbol": "A", "action": "ADD",
               "performed_at": "2026-09-13T00:00:00+00:00"}]
    result = reconstruct("IN", end, events, prices)
    prefix = latest_verified_prefix("IN", end, events, prices, result)
    assert prefix["end"] == "2026-12-21"
    assert prefix["awaiting_through"] == "2026-12-28"


def test_us_rolling_periods_start_only_after_verified_cprx_exit():
    from app.services.alpha_verified_reconstruction import reconstruct_us_forward
    end = date(2027, 2, 1)
    days = expected_sessions("US", end)
    symbols = [f"A{i}" for i in range(14)]
    events = [{"id": i + 1, "symbol": symbol, "action": "ADD",
               "performed_at": "2026-09-13T00:00:00+00:00"}
              for i, symbol in enumerate([*symbols, "CPRX"])]
    events.extend([
        {"id": 16, "symbol": "CPRX", "action": "REMOVE",
         "performed_at": "2026-12-27T16:40:00+00:00"},
        {"id": 17, "symbol": "NEW", "action": "ADD",
         "performed_at": "2026-12-27T16:40:00+00:00"},
    ])
    prices = {"^IXIC": {day: 100 for day in days},
              **{s: {day: 100 for day in days} for s in [*symbols, "NEW"]}}
    forward = reconstruct_us_forward(end, events, prices)
    assert forward["baseline_date"] == "2026-12-28"
    with patch.object(reporting, "_reports", {}):
        reporting.record_verified_audit("US", {"market": "US", "forward": forward})
        assert reporting.get_verified_report("US", "since-inception")["status"] == "not_available"
        assert reporting.get_verified_report("US", "verified-forward")["date_start"] == "2026-12-28"
        assert reporting.get_verified_report("US", "1m")["date_start"] == "2026-12-31"
        assert reporting.get_verified_report("US", "6m")["status"] == "not_available"


@pytest.mark.parametrize("market,now", [
    ("IN", datetime(2026, 12, 28, 2, tzinfo=timezone.utc)),
    ("US", datetime(2026, 12, 28, 4, tzinfo=timezone.utc)),
])
def test_missing_candidate_reference_preserves_membership(market, now):
    from app.services.alpha_portfolio_service import AlphaPortfolioService
    service = AlphaPortfolioService.__new__(AlphaPortfolioService)
    service.alpha_repo, service.market, service.logger = MagicMock(), MagicMock(), MagicMock()
    current = [{"symbol": f"A{i}"} for i in range(15)]
    picks = current[:-1] + [{"symbol": "NEW"}]
    service.alpha_repo.get_all.return_value = current
    service.market.ensure_alpha_entry_reference.return_value = False
    service.alpha_repo.recover_inactive.return_value = {"status": "healthy", "holdings": 15}
    with pytest.raises(RuntimeError, match="NEW"):
        service.reconcile_verified_market(market, picks, now)
    service.market.ensure_alpha_entry_reference.assert_called_once_with("NEW", market, "2026-12-24", now)
    service.alpha_repo.reconcile_verified.assert_not_called()
    service.alpha_repo.delete.assert_not_called()


def test_us_inception_benchmark_independent_of_missing_portfolio_and_gap():
    from app.routers import alpha
    end = date(2026, 9, 15)
    days = expected_sessions("US", end)
    prices = {"^IXIC": {days[0]: 100, days[-1]: 95}}
    events = [{"id": 1, "symbol": "CPRX", "action": "ADD",
               "performed_at": "2026-09-13T00:00:00+00:00"}]
    official = reconstruct("US", end, events, prices)
    assert official["original"]["status"] == official["rebalanced"]["status"] == "incomplete"
    with patch.object(reporting, "_reports", {}), patch.object(alpha, "coordinated_automation", return_value=True):
        reporting.record_verified_audit("US", official)
        result = alpha.performance("US")
        assert result["status"] == "not_available" and result["benchmark_only"]
        assert result["benchmark_status"] == "available"
        assert isclose(result["benchmark_return"], -5)
        assert result["portfolio_return"] is None and result["alpha"] is None
        assert result["excess_return"] is None and not result["verified_cumulative"]
        assert result["date_start"] == days[0] and result["date"] == days[-1]
        raw = alpha.alpha_performance_report("US", "since-inception")
        assert isclose(raw["benchmark_return"], -.05)
        assert raw["portfolio_return"] is None and raw["alpha"] is None
        del prices["^IXIC"][days[-1]]
        reporting.record_verified_audit("US", reconstruct("US", end, events, prices))
        assert alpha.performance("US")["benchmark_return"] is None


def test_independent_us_benchmark_retains_dated_verified_prefix_and_survives_membership_failure():
    from app.services.alpha_verified_reconstruction import independent_us_benchmark
    from app.routers import alpha
    days = ["2026-09-14", "2026-09-15", "2026-09-16", "2026-09-17"]
    audit = independent_us_benchmark(days, {days[0]: 100, days[1]: 95, days[3]: 105})
    assert audit["end"] == days[1] and audit["awaiting_through"] == days[3]
    assert independent_us_benchmark(days, {days[1]: 95, days[2]: 105}) is None
    with patch.object(reporting, "_reports", {}), patch.object(alpha, "coordinated_automation", return_value=True):
        reporting.record_verified_audit("US", {"market": "US", "status": "blocked",
            "reason": "membership_mismatch", "benchmark_audit": audit})
        result = alpha.performance("US")
        assert result["benchmark_only"] and isclose(result["benchmark_return"], -5)
        assert result["date"] == days[1] and days[3] in result["coverage_warning"]
        assert result["portfolio_return"] is None and result["alpha"] is None


def test_cached_us_index_is_read_even_when_portfolio_membership_mismatches():
    from types import SimpleNamespace
    from app.services.alpha_verified_reconstruction import audit_cached_market
    days = ["2026-09-14", "2026-09-15"]
    with patch("app.core.supabase.supabase") as db, \
            patch("app.repositories.alpha_history_repository.AlphaHistoryRepository") as history, \
            patch("app.repositories.alpha_portfolio_repository.AlphaPortfolioRepository") as portfolio:
        db.table.return_value.select.return_value.eq.return_value.eq.return_value.gte.return_value.lte.return_value.order.return_value.range.return_value.execute.return_value = SimpleNamespace(
            data=[{"trade_date": days[0], "close": 100}, {"trade_date": days[1], "close": 99}])
        history.return_value.get_events_before.return_value = []
        portfolio.return_value.get_all.return_value = [{"symbol": "A"}]
        result = audit_cached_market("US", datetime(2026, 9, 16, 1, tzinfo=timezone.utc))
    assert result["reason"] == "membership_mismatch"
    assert isclose(result["benchmark_audit"]["benchmark_nav"], 99)


def test_reconstructed_inception_uses_only_recorded_entry_dates_and_preserves_missing_prefix():
    from app.services.alpha_verified_reconstruction import reconstruct_us_inception_without_cprx
    end = date(2026, 9, 16)
    days = expected_sessions("US", end)
    events = [
        {"id": i, "symbol": s, "action": "ADD", "performed_at": "2026-09-13T12:00:00Z"}
        for i, s in enumerate(["A", "B", "CPRX"], 1)
    ] + [
        {"id": 4, "symbol": "CPRX", "action": "REMOVE", "performed_at": "2026-09-15T12:00:00Z"},
        {"id": 5, "symbol": "C", "action": "ADD", "performed_at": "2026-09-15T12:00:00Z"},
    ]
    prices = {"^IXIC": dict.fromkeys(days, 100),
              "A": dict(zip(days, [100, 110, 121])),
              "B": dict.fromkeys(days, 100),
              "C": {days[1]: 100, days[2]: 120}}
    official = reconstruct("US", end, events, prices)
    result = reconstruct_us_inception_without_cprx(official, events, prices)
    assert result["status"] == "calculated"
    assert result["initial_valid_holdings_count"] == 2 and result["holdings_count"] == 3
    # C has no inception close; it enters only on the actual recorded date.
    assert isclose(result["portfolio_nav"], 115.5)
    assert isclose(result["original_portfolio_nav"], 110.5)
    report = reporting.build_reconstructed_report(result)
    assert report["hypothetical"] and not report["verified_cumulative"]
    assert isclose(report["portfolio_return"], .155)
    assert report["initial_valid_holdings_count"] == 2
    # The provider is late for C on the final day. Keep the contiguous prefix,
    # not a zero return, a silent exclusion or a fake current NAV.
    del prices["C"][days[-1]]
    result = reconstruct_us_inception_without_cprx(reconstruct("US", end, events, prices), events, prices)
    assert result["end"] == days[1] and result["awaiting_through"] == days[2]
    assert isclose(result["portfolio_nav"], 105)
    assert days[2] in reporting.build_reconstructed_report(result)["coverage_warning"]
    # A missing valid constituent before the first calculated return blocks it.
    del prices["B"][days[1]]
    result = reconstruct_us_inception_without_cprx(reconstruct("US", end, events, prices), events, prices)
    assert result["status"] == "blocked"


def test_reconstructed_post_exit_returns_match_verified_forward():
    from app.services.alpha_verified_reconstruction import (
        reconstruct_us_inception_without_cprx, reconstruct_us_forward)
    end = date(2026, 12, 30)
    days = expected_sessions("US", end)
    symbols = [f"A{i}" for i in range(14)]
    events = [{"id": i, "symbol": s, "action": "ADD", "performed_at": "2026-09-13T12:00:00Z"}
              for i, s in enumerate([*symbols, "CPRX"], 1)]
    events += [
        {"id": 16, "symbol": "CPRX", "action": "REMOVE", "performed_at": "2026-12-27T12:00:00Z"},
        {"id": 17, "symbol": "NEW", "action": "ADD", "performed_at": "2026-12-27T12:00:00Z"},
    ]
    prices = {"^IXIC": dict.fromkeys(days, 100)}
    for i, symbol in enumerate([*symbols, "NEW"], 1):
        prices[symbol] = {day: 100 + j * i / 10 for j, day in enumerate(days)
                          if symbol != "NEW" or day >= "2026-12-28"}
    official = reconstruct("US", end, events, prices)
    full = reconstruct_us_inception_without_cprx(official, events, prices)
    baseline = date(2026, 12, 28)
    anchor = reconstruct_us_inception_without_cprx(reconstruct("US", baseline, events, prices), events, prices)
    forward = reconstruct_us_forward(end, events, prices)
    assert full["holdings_count"] == 15 and full["initial_valid_holdings_count"] == 14
    assert isclose(full["portfolio_nav"] / anchor["portfolio_nav"],
                   forward["rebalanced"]["latest"]["portfolio_nav"] / 100)
    assert official["rebalanced"]["status"] == "incomplete"
    # A future erroneous CPRX re-add must not be silently dropped.
    events.append({"id": 18, "symbol": "CPRX", "action": "ADD",
                   "performed_at": "2026-12-30T12:00:00Z"})
    result = reconstruct_us_inception_without_cprx(reconstruct("US", end, events, prices), events, prices)
    assert result["status"] == "blocked" and result["reason"] == "cprx_reintroduced"
