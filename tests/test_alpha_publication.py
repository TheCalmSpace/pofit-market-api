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


def test_incomplete_or_unapproved_period_does_not_publish():
    with patch.object(reporting, "_reports", {}):
        r = result_with_gap()
        reporting.record_verified_audit("IN", r)
        assert reporting.get_verified_report("IN", "1m")["status"] == "not_available"
        assert reporting.get_verified_report("US", "since-inception")["portfolio_return"] is None
        r["original"]["status"] = "incomplete"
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
    reconstructed = reconstruct_us_inception_without_cprx(official, prices)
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
        official["reconstructed_inception"] = reconstruct_us_inception_without_cprx(official, prices)
        assert official["reconstructed_inception"]["status"] == "blocked"
        reporting.record_verified_audit("US", official)
        assert alpha.performance("US")["reconstructed_inception"]["portfolio_return"] is None
