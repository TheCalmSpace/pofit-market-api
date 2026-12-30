from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.services.alpha_portfolio_service import AlphaPortfolioService
from app.services.egress_errors import EgressLimitError


def service_with_candidates():
    service = AlphaPortfolioService.__new__(AlphaPortfolioService)
    service.alpha_repo, service.market, service.logger = MagicMock(), MagicMock(), MagicMock()
    current = [{"symbol": f"A{i}"} for i in range(15)]
    picks = current[:12] + [{"symbol": f"B{i}"} for i in range(3)]
    service.alpha_repo.get_all.return_value = current
    service.market.ensure_alpha_entry_reference.return_value = True
    return service, picks


@pytest.mark.parametrize("market,now,reference", [
    ("IN", datetime(2026, 12, 30, 1, 35, tzinfo=timezone.utc), "2026-12-29"),
    ("US", datetime(2026, 12, 30, 3, 35, tzinfo=timezone.utc), "2026-12-29"),
])
def test_preflight_only_warms_entrants_and_never_writes_membership(market, now, reference):
    service, picks = service_with_candidates()
    report = service.prepare_entry_references(market, picks, now)
    assert report["status"] == "prepared"
    assert report["ready"] == ["B0", "B1", "B2"]
    assert report["reference"] == reference
    assert [c.args[0] for c in service.market.ensure_alpha_entry_reference.call_args_list] == report["ready"]
    service.alpha_repo.reconcile_verified.assert_not_called()
    service.alpha_repo.recover_inactive.assert_not_called()


def test_preflight_stops_on_budget_and_preserves_remaining_candidates():
    service, picks = service_with_candidates()
    service.market.ensure_alpha_entry_reference.side_effect = [True, EgressLimitError("budget")]
    report = service.prepare_entry_references("IN", picks, datetime(2026, 12, 30, 1, 35, tzinfo=timezone.utc))
    assert report["ready"] == ["B0"]
    assert report["missing"] == ["B1", "B2"]
    assert report["budget_paused"]
    assert service.market.ensure_alpha_entry_reference.call_count == 2
    service.alpha_repo.reconcile_verified.assert_not_called()


@pytest.mark.parametrize("market,now", [
    ("IN", datetime(2026, 12, 30, 4, tzinfo=timezone.utc)),
    ("US", datetime(2026, 12, 30, 15, tzinfo=timezone.utc)),
    ("IN", datetime(2026, 12, 25, 2, tzinfo=timezone.utc)),
    # Live session before an early-close day: tomorrow's earlier close isn't permission.
    ("US", datetime(2026, 11, 25, 19, tzinfo=timezone.utc)),
    ("US", datetime(2026, 12, 23, 19, tzinfo=timezone.utc)),
])
def test_no_reference_fetch_or_membership_change_in_live_or_closed_session(market, now):
    service, picks = service_with_candidates()
    assert service.prepare_entry_references(market, picks, now)["status"] == "outside_premarket"
    assert service.reconcile_verified_market(market, picks, now) == 15
    service.market.ensure_alpha_entry_reference.assert_not_called()
    service.alpha_repo.reconcile_verified.assert_not_called()
    service.alpha_repo.recover_inactive.assert_not_called()


def test_scheduler_preflight_skips_incomplete_rankings():
    from app import scheduler
    with patch.object(scheduler, "coordinated_automation", return_value=True), \
            patch.object(scheduler, "DailyTopPicksService") as daily, \
            patch.object(scheduler, "AlphaPortfolioService") as alpha:
        daily.return_value.get_country.return_value = [{"symbol": "A", "rank": 1}]
        scheduler.prepare_alpha_entry_references("IN")
        alpha.assert_not_called()


def test_verified_cached_close_avoids_yahoo_and_rejects_intraday_timestamp():
    from app.services.market_data_service import MarketDataService
    service = MarketDataService.__new__(MarketDataService)
    service.stock_repo, service.stock_data_repo, service.yahoo = MagicMock(), MagicMock(), MagicMock()
    service.stock_repo.get_by_symbol.return_value = {"exchange": "NSE"}
    service.stock_data_repo.get_quote_data.return_value = {
        "quote_json": {"current_price": 99, "market_timestamp": "2026-12-29T10:00:00+05:30"}
    }
    with patch("app.services.historical_price_service.HistoricalPriceService.get_verified_session_closes",
               return_value={"2026-12-29": 102, "2026-12-28": 100}):
        assert service.ensure_alpha_entry_reference(
            "A", "IN", "2026-12-29", datetime(2026, 12, 30, 1, 35, tzinfo=timezone.utc))
    service.yahoo.get_historical_prices.assert_not_called()
    quote = service.stock_data_repo.save.call_args.args[1]["quote_json"]
    assert quote["current_price"] == 102 and quote["previous_close"] == 100
    assert quote["market_timestamp"] == "2026-12-29T15:30:00+05:30"


def test_missing_exact_close_does_not_use_prior_older_price():
    from app.services.market_data_service import MarketDataService
    from types import SimpleNamespace
    service = MarketDataService.__new__(MarketDataService)
    service.stock_repo, service.stock_data_repo, service.yahoo = MagicMock(), MagicMock(), MagicMock()
    service.stock_repo.get_by_symbol.return_value = {"exchange": "NSE"}
    service.stock_data_repo.get_quote_data.return_value = {"quote_json": {}}
    service.yahoo.get_historical_prices.return_value = SimpleNamespace(prices=[
        SimpleNamespace(date="2026-12-28", close=100)])
    with patch("app.services.historical_price_service.HistoricalPriceService.get_verified_session_closes", return_value={}):
        assert not service.ensure_alpha_entry_reference(
            "A", "IN", "2026-12-29", datetime(2026, 12, 30, 1, 35, tzinfo=timezone.utc))
    service.stock_data_repo.save.assert_not_called()
