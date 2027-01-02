"""Regression tests for the overnight ranking/entry pipeline."""
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.repositories.daily_top_picks_repository import DailyTopPicksRepository
from app.services.market_data_service import MarketDataService


def rows(market, count=50):
    return [{"country": market, "rank": i, "symbol": f"NEW{i}"}
            for i in range(1, count + 1)]


@pytest.mark.parametrize("market", ["IN", "US"])
def test_complete_ranking_is_replaced_without_deleting(market):
    with patch("app.repositories.daily_top_picks_repository.supabase") as db:
        table = db.table.return_value
        table.select.return_value.eq.return_value.execute.return_value.data = [
            {"rank": i, "id": 100+i} for i in range(1, 51)]
        assert DailyTopPicksRepository().replace_country(market, rows(market))
        table.delete.assert_not_called()
        table.insert.assert_not_called()
        payload = table.upsert.call_args.args[0]
        assert len(payload) == 50
        assert {r["generated_at"] for r in payload} == {payload[0]["generated_at"]}
        assert payload[0]["id"] == 101 and payload[-1]["id"] == 150
        assert table.upsert.call_args.kwargs == {"on_conflict": "id", "default_to_null": False}
        table.upsert.return_value.execute.assert_called_once()


def test_partial_ranking_preserves_existing_complete_list():
    with patch("app.repositories.daily_top_picks_repository.supabase") as db:
        table = db.table.return_value
        table.select.return_value.eq.return_value.execute.return_value.data = [
            {"rank": i, "id": i} for i in range(1, 51)]
        assert not DailyTopPicksRepository().replace_country("IN", rows("IN", 49))
        table.delete.assert_not_called()
        table.upsert.assert_not_called()
        table.insert.assert_not_called()


@pytest.mark.parametrize("market,symbol,exchange,expected_time", [
    ("IN", "ABC", "NSE", "2026-12-24T15:30:00+05:30"),
    ("US", "ABC", "NASDAQ", "2026-12-24T13:00:00-05:00"),
])
def test_entry_fallback_uses_exact_completed_bar_not_fetch_time(market, symbol, exchange, expected_time):
    svc = MarketDataService.__new__(MarketDataService)
    svc.stock_data_repo, svc.stock_repo, svc.yahoo = MagicMock(), MagicMock(), MagicMock()
    svc.stock_data_repo.get_quote_data.return_value = {"quote_json": {"current_price": 77, "currency": "X"}}
    svc.stock_repo.get_by_symbol.return_value = {"exchange": exchange}
    svc.yahoo.get_historical_prices.return_value.prices = [
        SimpleNamespace(date=date(2026,12,23), close=90),
        SimpleNamespace(date=date(2026,12,24), close=100),
        SimpleNamespace(date=date(2026,12,28), close=1),
    ]
    now = datetime(2026,12,28,2,tzinfo=timezone.utc)
    with patch("app.services.historical_price_service.HistoricalPriceService") as history:
        history.return_value.get_verified_session_closes.return_value = {}
        history.return_value.store_prices.return_value = 1
        assert svc.ensure_alpha_entry_reference(symbol, market, "2026-12-24", now)
        history.return_value.store_prices.assert_called_once()
    saved = svc.stock_data_repo.save.call_args.args[1]
    assert set(saved) == {"quote_json"}
    assert saved["quote_json"]["current_price"] == 100
    assert saved["quote_json"]["previous_close"] == 90
    assert saved["quote_json"]["currency"] == "X"
    assert saved["quote_json"]["market_timestamp"] == expected_time


def test_no_completed_bar_never_writes_quote():
    svc = MarketDataService.__new__(MarketDataService)
    svc.stock_data_repo, svc.stock_repo, svc.yahoo = MagicMock(), MagicMock(), MagicMock()
    svc.stock_data_repo.get_quote_data.return_value = {"quote_json": {}}
    svc.stock_repo.get_by_symbol.return_value = {"exchange": "NSE"}
    svc.yahoo.get_historical_prices.return_value.prices = [SimpleNamespace(date=date(2026,12,23), close=100)]
    now = datetime(2026,12,28,2,tzinfo=timezone.utc)
    with patch("app.services.historical_price_service.HistoricalPriceService") as history:
        history.return_value.get_verified_session_closes.return_value = {}
        assert not svc.ensure_alpha_entry_reference("ABC", "IN", "2026-12-24", now)
        history.return_value.store_prices.assert_not_called()
    svc.stock_data_repo.save.assert_not_called()


@pytest.mark.parametrize("market", ["IN", "US"])
def test_retry_reuses_persisted_ranking_and_skips_if_already_rebalanced(market):
    from app import scheduler
    now = datetime(2026, 12, 30, 3, 15 if market == "IN" else 0, tzinfo=timezone.utc)
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)
    stamp = now.isoformat()
    picks = [{**row, "generated_at": stamp} for row in rows(market)]
    with patch.object(scheduler, "datetime", FixedClock), \
            patch.object(scheduler, "coordinated_automation", return_value=True), \
            patch.object(scheduler, "DailyTopPicksService") as daily, \
            patch.object(scheduler, "AlphaPortfolioService") as alpha:
        daily.return_value.get_country.return_value = picks
        alpha.return_value.audit_membership.return_value = {"consistent": True}
        alpha.return_value.alpha_repo.get_all.return_value = [{"symbol":"OLD"}]
        scheduler.retry_daily_rankings(market)
        alpha.return_value.reconcile_verified_market.assert_called_once_with(market, picks)
        daily.return_value.generate_country.assert_not_called()
        alpha.return_value.alpha_repo.get_all.return_value = picks[:15]
        scheduler.retry_daily_rankings(market)
        alpha.return_value.reconcile_verified_market.assert_called_once()


@pytest.mark.parametrize("market", ["IN", "US"])
@pytest.mark.parametrize("initial", ["stale", "malformed", "missing"])
def test_final_retry_rebuilds_and_uses_fallback_for_persisted_ranking(market, initial):
    from app import scheduler
    now = datetime(2026, 12, 30, 3, 35, tzinfo=timezone.utc) if market == "IN" else datetime(2026, 12, 30, 12, 50, tzinfo=timezone.utc)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    fresh = [{**row, "generated_at": now.isoformat()} for row in rows(market)]
    before = [] if initial == "missing" else [
        {**row, "generated_at": "bad timestamp" if initial == "malformed" else "2026-12-29T00:00:00Z"}
        for row in rows(market)
    ]
    with patch.object(scheduler, "datetime", FixedClock), \
            patch.object(scheduler, "coordinated_automation", return_value=True), \
            patch.object(scheduler, "DailyTopPicksService") as daily, \
            patch.object(scheduler, "AlphaPortfolioService") as alpha, \
            patch.object(scheduler, "_ranking_retry_heartbeat", {}) as heartbeat:
        daily.return_value.get_country.side_effect = [before, fresh]
        alpha.return_value.audit_membership.return_value = {"consistent": True}
        alpha.return_value.alpha_repo.get_all.side_effect = [
            [{"symbol": f"OLD{i}"} for i in range(15)], fresh[:15]]
        scheduler.retry_daily_rankings(market)
        daily.return_value.generate_country.assert_called_once_with(market, refresh_budget=0, quote_refresh_budget=0)
        alpha.return_value.reconcile_ranked_fallback.assert_called_once_with(market, fresh)
        alpha.return_value.reconcile_verified_market.assert_not_called()
        assert heartbeat[market]["status"] == "updated"


@pytest.mark.parametrize("market", ["IN", "US"])
def test_retry_preserves_portfolio_when_rebuild_remains_incomplete(market):
    from app import scheduler
    now = datetime(2026, 12, 30, 3, 35, tzinfo=timezone.utc) if market == "IN" else datetime(2026, 12, 30, 12, 50, tzinfo=timezone.utc)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    with patch.object(scheduler, "datetime", FixedClock), \
            patch.object(scheduler, "coordinated_automation", return_value=True), \
            patch.object(scheduler, "DailyTopPicksService") as daily, \
            patch.object(scheduler, "AlphaPortfolioService") as alpha, \
            patch.object(scheduler, "_ranking_retry_heartbeat", {}) as heartbeat:
        daily.return_value.get_country.return_value = rows(market, 49)
        scheduler.retry_daily_rankings(market)
        daily.return_value.generate_country.assert_called_once()
        alpha.assert_not_called()
        assert heartbeat[market]["status"] == "ranking_unavailable"


@pytest.mark.parametrize("market,exchange", [("IN", "NSE"), ("US", "NASDAQ")])
def test_entry_reference_write_failure_is_not_a_missing_provider_price(market, exchange):
    svc = MarketDataService.__new__(MarketDataService)
    svc.stock_data_repo, svc.stock_repo, svc.yahoo = MagicMock(), MagicMock(), MagicMock()
    svc.stock_data_repo.get_quote_data.return_value = {"quote_json": {}}
    svc.stock_repo.get_by_symbol.return_value = {"exchange": exchange}
    svc.yahoo.get_historical_prices.return_value.prices = [
        SimpleNamespace(date=date(2026, 12, 24), close=100)]
    now = datetime(2026, 12, 28, 2, tzinfo=timezone.utc)
    with patch("app.services.historical_price_service.HistoricalPriceService") as history:
        history.return_value.get_verified_session_closes.return_value = {}
        history.return_value.store_prices.return_value = 0
        with pytest.raises(RuntimeError, match="verified close write failed"):
            svc.ensure_alpha_entry_reference("ABC", market, "2026-12-24", now)
    svc.stock_data_repo.save.assert_not_called()


@pytest.mark.parametrize("market", ["IN", "US"])
def test_rebuild_crossing_final_retry_uses_fallback(market):
    from datetime import timedelta
    from app import scheduler
    final = datetime(2026, 12, 30, 3, 35, tzinfo=timezone.utc) if market == "IN" else datetime(2026, 12, 30, 12, 50, tzinfo=timezone.utc)
    times = iter([final - timedelta(minutes=1), final, final])

    class MovingClock(datetime):
        @classmethod
        def now(cls, tz=None):
            now = next(times)
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    fresh = [{**row, "generated_at": final.isoformat()} for row in rows(market)]
    with patch.object(scheduler, "datetime", MovingClock), \
            patch.object(scheduler, "coordinated_automation", return_value=True), \
            patch.object(scheduler, "DailyTopPicksService") as daily, \
            patch.object(scheduler, "AlphaPortfolioService") as alpha, \
            patch.object(scheduler, "_ranking_retry_heartbeat", {}):
        daily.return_value.get_country.side_effect = [[], fresh]
        alpha.return_value.audit_membership.return_value = {"consistent": True}
        alpha.return_value.alpha_repo.get_all.return_value = [{"symbol": f"OLD{i}"} for i in range(15)]
        scheduler.retry_daily_rankings(market)
        alpha.return_value.reconcile_ranked_fallback.assert_called_once_with(market, fresh)
        alpha.return_value.reconcile_verified_market.assert_not_called()
