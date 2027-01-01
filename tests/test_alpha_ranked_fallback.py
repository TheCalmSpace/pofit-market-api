"""Ranked fallback: provider gaps never erase an existing portfolio."""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.services.alpha_portfolio_service import AlphaPortfolioService
from app.services.egress_errors import EgressLimitError
from app.services.yahoo_service import MarketDataUnavailableError, SymbolNotFoundError


FINAL = {
    "IN": datetime(2026, 12, 30, 3, 35, tzinfo=timezone.utc),
    "US": datetime(2026, 12, 30, 12, 50, tzinfo=timezone.utc),
}


def setup(market):
    now = FINAL[market]
    svc = AlphaPortfolioService.__new__(AlphaPortfolioService)
    svc.alpha_repo, svc.market, svc.logger = MagicMock(), MagicMock(), MagicMock()
    current = [f"OLD{i}" for i in range(15)]
    ranked = [f"NEW{i}" for i in range(1, 51)]
    rows = [{"symbol": sym, "rank": rank, "generated_at": now.isoformat()}
            for rank, sym in enumerate(ranked, 1)]
    svc.alpha_repo.get_all.return_value = [{"symbol": sym} for sym in current]
    svc.alpha_repo.recover_inactive.return_value = {"status": "healthy", "holdings": 15}
    svc.alpha_repo.reconcile_ranked_fallback.return_value = 15
    return svc, current, ranked, rows, now


@pytest.mark.parametrize("market", ["IN", "US"])
def test_skip_only_missing_entries_keep_unpriceable_old_holding(market):
    svc, current, ranked, rows, now = setup(market)
    def reference(sym, *_):
        if sym == "NEW3":
            raise SymbolNotFoundError(sym)
        return sym not in {"OLD14", "NEW1"}
    svc.market.ensure_alpha_entry_reference.side_effect = reference
    assert svc.reconcile_ranked_fallback(market, rows, now) == 15
    args = svc.alpha_repo.reconcile_ranked_fallback.call_args.args
    assert args[:3] == (market, current, ranked)
    assert args[3] == ["OLD14", "NEW2"] + [f"NEW{i}" for i in range(4, 17)]
    assert args[4] == "2026-12-29"
    assert svc.market.ensure_alpha_entry_reference.call_args.args[0] == "NEW16"
    svc.alpha_repo.reconcile_verified.assert_not_called()
    svc.alpha_repo.delete.assert_not_called()
    svc.alpha_repo.insert_one.assert_not_called()


@pytest.mark.parametrize("market", ["IN", "US"])
def test_gap_is_not_permanent_and_rank_one_can_return_next_cycle(market):
    svc, current, ranked, rows, now = setup(market)
    svc.market.ensure_alpha_entry_reference.side_effect = lambda sym, *_: sym != "NEW1"
    svc.reconcile_ranked_fallback(market, rows, now)
    assert svc.alpha_repo.reconcile_ranked_fallback.call_args.args[3] == ranked[1:16]
    svc.market.ensure_alpha_entry_reference.side_effect = None
    svc.market.ensure_alpha_entry_reference.return_value = True
    svc.reconcile_ranked_fallback(market, rows, now)
    assert svc.alpha_repo.reconcile_ranked_fallback.call_args.args[3] == ranked[:15]


@pytest.mark.parametrize("market", ["IN", "US"])
@pytest.mark.parametrize("failure", [EgressLimitError("budget"),
                                    MarketDataUnavailableError("transport"),
                                    RuntimeError("database")])
def test_system_level_failure_defers_every_membership_write(market, failure):
    svc, _, _, rows, now = setup(market)
    def reference(sym, *_):
        if sym == "NEW2":
            raise failure
        return True
    svc.market.ensure_alpha_entry_reference.side_effect = reference
    with pytest.raises(type(failure)):
        svc.reconcile_ranked_fallback(market, rows, now)
    svc.alpha_repo.reconcile_ranked_fallback.assert_not_called()


@pytest.mark.parametrize("market", ["IN", "US"])
def test_insufficient_candidates_preserves_whole_portfolio(market):
    svc, _, _, rows, now = setup(market)
    svc.market.ensure_alpha_entry_reference.side_effect = lambda sym, *_: sym.startswith("OLD")
    with pytest.raises(RuntimeError, match="lacks 15"):
        svc.reconcile_ranked_fallback(market, rows, now)
    svc.alpha_repo.reconcile_ranked_fallback.assert_not_called()
    svc.alpha_repo.delete.assert_not_called()


@pytest.mark.parametrize("market", ["IN", "US"])
def test_missing_exits_preserve_entire_portfolio_when_no_exit_possible(market):
    svc, _, _, rows, now = setup(market)
    svc.market.ensure_alpha_entry_reference.return_value = False
    assert svc.reconcile_ranked_fallback(market, rows, now) == 15
    assert svc.market.ensure_alpha_entry_reference.call_count == 15
    svc.alpha_repo.reconcile_ranked_fallback.assert_not_called()


@pytest.mark.parametrize("market", ["IN", "US"])
def test_incomplete_ranking_does_not_fetch_or_write(market):
    svc, _, _, rows, now = setup(market)
    with pytest.raises(ValueError, match="complete Top 50"):
        svc.reconcile_ranked_fallback(market, rows[:49], now)
    svc.market.ensure_alpha_entry_reference.assert_not_called()
    svc.alpha_repo.reconcile_ranked_fallback.assert_not_called()


@pytest.mark.parametrize("market,now", [
    ("IN", datetime(2026, 12, 30, 3, 15, tzinfo=timezone.utc)),
    ("IN", datetime(2026, 12, 30, 4, 0, tzinfo=timezone.utc)),
    ("US", datetime(2026, 12, 30, 7, 0, tzinfo=timezone.utc)),
    ("US", datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc)),
])
def test_fallback_only_in_final_premarket_window(market, now):
    svc, _, _, rows, _ = setup(market)
    assert svc.reconcile_ranked_fallback(market, rows, now) == 15
    svc.market.ensure_alpha_entry_reference.assert_not_called()
    svc.alpha_repo.reconcile_ranked_fallback.assert_not_called()


@pytest.mark.parametrize("market", ["IN", "US"])
def test_normal_retry_also_preserves_missing_exit(market):
    svc, _, _, rows, now = setup(market)
    svc.market.ensure_alpha_entry_reference.side_effect = lambda sym, *_: sym != "OLD14"
    with pytest.raises(RuntimeError, match="exit reference"):
        svc.reconcile_verified_market(market, rows, now)
    svc.alpha_repo.reconcile_verified.assert_not_called()


@pytest.mark.parametrize("market", ["IN", "US"])
def test_final_scheduler_retry_routes_to_ranked_fallback(market):
    from app import scheduler
    svc, _, _, rows, now = setup(market)
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)
    with patch.object(scheduler, "datetime", FixedClock), \
            patch.object(scheduler, "coordinated_automation", return_value=True), \
            patch.object(scheduler, "DailyTopPicksService") as daily, \
            patch.object(scheduler, "AlphaPortfolioService") as alpha:
        daily.return_value.get_country.return_value = rows
        alpha.return_value.audit_membership.return_value = {"consistent": True}
        alpha.return_value.alpha_repo.get_all.return_value = svc.alpha_repo.get_all.return_value
        scheduler.retry_daily_rankings(market)
        alpha.return_value.reconcile_ranked_fallback.assert_called_once_with(market, rows)
        alpha.return_value.reconcile_verified_market.assert_not_called()
