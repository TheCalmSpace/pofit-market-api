import logging
import os
from typing import Any, Dict, List, Optional, Set

from app.services.yahoo_run_scope import bounded_yahoo_run
from app.services.egress_errors import EgressLimitError
from app.repositories.stock_repository import StockRepository
from app.repositories.daily_top_picks_repository import (
    DailyTopPicksRepository,
)
from app.repositories.stock_data_repository import StockDataRepository
from app.repositories.alpha_portfolio_repository import AlphaPortfolioRepository
from app.services.market_data_service import MarketDataService
from app.services.published_score import published_score
from app.services.alpha_filter_service import AlphaFilterService
from app.services.yahoo_service import (
    MarketDataUnavailableError,
    SymbolNotFoundError,
)


# Ranking the whole universe from live Yahoo data costs roughly 258 KB per
# symbol. With 3,566 NSE and 8,456 US symbols and a 6 hour cache TTL that is
# about 3 GB of Yahoo egress per daily Top Picks cycle, because the scheduled
# ingestion job can only refresh 30 symbols every 4 hours (180 a day) and the
# rest of the universe is therefore always stale at ranking time.
#
# Scores are derived from fundamentals and 5 year price history, which move
# far more slowly than quotes, so a cached score is still a valid ranking
# input. Ranking therefore runs off the cache and live Yahoo calls are capped:
#   - symbols that have never been scored get a full refresh, so newly added
#     listings still enter the ranking;
#   - only the leading candidates get a cheap quote-only refresh, so anything
#     that can actually enter the portfolio carries a current price.
REFRESH_BUDGET = int(os.getenv("TOP_PICKS_REFRESH_BUDGET", "40"))
QUOTE_REFRESH_BUDGET = int(os.getenv("TOP_PICKS_QUOTE_REFRESH_BUDGET", "40"))


def _quote_refresh_order(ranked, current_holdings):
    """Spend the limited quote allowance on prospective Alpha entries first.

    The verified rebalance demands a dated quote for every new member; retained
    stocks do not need a new entry reference. Ranking itself is never changed.
    """
    entrants = [row for row in ranked[:15] if row["symbol"].upper() not in current_holdings]
    entrant_symbols = {row["symbol"] for row in entrants}
    return entrants + [row for row in ranked if row["symbol"] not in entrant_symbols]


class DailyTopPicksService:
    """
    Generates the daily Top Picks list for each market.

    This service deliberately reuses MarketDataService so that all
    caching, metrics calculation and scoring continue to live in one
    place.
    """

    logger = logging.getLogger(__name__)

    def __init__(self):

        self.market = MarketDataService()
        self.alpha_filter = AlphaFilterService()

        self.stock_repo = StockRepository()
        self.stock_data_repo = StockDataRepository()
        self.alpha_repo = AlphaPortfolioRepository()

        self.repository = DailyTopPicksRepository()

    def generate_all(self) -> Dict[str, int]:

        india = self.generate_country("IN")

        usa = self.generate_country("US")

        return {
            "India": len(india),
            "USA": len(usa),
        }

    @bounded_yahoo_run
    def generate_country(
        self,
        country: str,
        top_n: int = 50,
        refresh_budget: Optional[int] = None,
        quote_refresh_budget: Optional[int] = None,
    ) -> List[Dict[str, Any]]:

        budget = REFRESH_BUDGET if refresh_budget is None else refresh_budget
        quote_budget = (
            QUOTE_REFRESH_BUDGET if quote_refresh_budget is None else quote_refresh_budget
        )

        universe = self.stock_repo.list_all_by_country(country)

        print("=" * 80)
        print(f"{country}: Found {len(universe)} stocks")
        print("=" * 80)

        symbols = [stock["symbol"] for stock in universe]

        stock_meta_list = self.stock_repo.get_many_by_symbol_for_top_picks(symbols)
        stock_data_list = self.stock_data_repo.get_many_for_top_picks(symbols)

        stock_meta = {s["symbol"]: s for s in stock_meta_list}
        stock_data = {s["symbol"]: s for s in stock_data_list}

        # Priority tiers for refresh budget:
        # Tier 1: Current Alpha holdings for this market
        # Tier 2: Previous day's top-50 picks (plausible replacements)
        # Tier 3: Remaining universe (rotated by score age)
        current_holdings = self._get_current_holdings(country)
        prior_top_picks = self._get_prior_top_picks(country)

        ranked: List[Dict[str, Any]] = []
        refreshes_used = 0
        refresh_failures = 0
        ranking_read_failed = False

        # Build ordered universe: priority tiers first, then remaining by score age
        ordered_universe = self._order_universe_for_refresh(
            universe, current_holdings, prior_top_picks, stock_data
        )

        for stock in ordered_universe:

            symbol = stock["symbol"]

            try:
                meta = stock_meta.get(symbol)
                if not meta:
                    self.logger.info("Skipping %s: stock metadata not found", symbol)
                    continue

                cached = stock_data.get(symbol)
                usable_cached_score = bool(
                    cached
                    and cached.get("score_json")
                    and cached.get("eligibility_json")
                )

                if cached and self.market._is_cache_valid(cached):
                    payload = cached
                elif usable_cached_score:
                    # Rank on the cached score. The underlying fundamentals and
                    # price history have not been re-downloaded, so this is the
                    # same score a refresh would have recomputed.
                    payload = cached
                else:
                    # Never scored: a refresh is the only way this symbol can
                    # ever be ranked, so it takes priority within the budget.
                    if refreshes_used >= budget:
                        self.logger.info(
                            "Skipping %s: no cached score and the Top Picks "
                            "refresh budget (%d) is exhausted",
                            symbol,
                            budget,
                        )
                        continue
                    refreshes_used += 1
                    try:
                        payload = self.market.refresh_stock(symbol, stock=meta)
                    except (MarketDataUnavailableError, SymbolNotFoundError) as exc:
                        refresh_failures += 1
                        self.logger.warning(
                            "Skipping %s: refresh failed during Top Picks: %s",
                            symbol,
                            exc,
                        )
                        continue

                eligibility = payload.get("eligibility_json")
                if not eligibility:
                    self.logger.info("Skipping %s: eligibility data unavailable", symbol)
                    continue

                if payload.get("score_json") is None:
                    self.logger.info(
                        "Skipping %s: required financial or historical financial data unavailable",
                        symbol,
                    )
                    continue

                eligible, reason = self.alpha_filter.is_eligible(
                    country=country,
                    eligibility=eligibility,
                )

                if not eligible:
                    continue

                score = published_score(payload)

                if score is None:
                    # A concurrent cache update is not a failed qualification.
                    if payload.get("score_history_unverified") and symbol in current_holdings | prior_top_picks:
                        ranking_read_failed = True
                    self.logger.warning("Skipping %s: no verified current-version score; refusing mixed-version ranking", symbol)
                    continue

                ranked.append(
                    {
                        "country": country,
                        "symbol": symbol,
                        "company_name": stock.get("company_name"),
                        "exchange": stock.get("exchange"),
                        "overall_score": score.get("overall_score", 0),
                        "growth_score": score.get("growth_score", 0),
                        "quality_score": score.get("quality_score", 0),
                        "financial_strength_score": score.get(
                            "financial_strength_score", 0
                        ),
                        "valuation_score": score.get("valuation_score", 0),
                    }
                )

            except Exception:
                if symbol in current_holdings | prior_top_picks:
                    ranking_read_failed = True
                self.logger.exception("Skipping %s after an unexpected data-processing failure", symbol)
                continue

        print("=" * 80)
        print(
            f"{country}: Ranked {len(ranked)} "
            f"(full refreshes={refreshes_used}/{budget}, failures={refresh_failures})"
        )
        print("=" * 80)

        if ranking_read_failed:
            self.logger.warning("Preserving %s ranking after a priority stock read failure", country)
            return []

        ranked.sort(
            key=lambda x: (-x["overall_score"], x["symbol"]),
        )

        ranked = ranked[:top_n]

        # Keep the leading candidates' quotes current so that the Alpha entry
        # price and the served portfolio do not depend on a stale cache. This is
        # a quote-only update: it does not touch metrics or the score.
        quotes_used = 0
        for stock in _quote_refresh_order(ranked, current_holdings)[:quote_budget]:
            symbol = stock["symbol"]
            meta = stock_meta.get(symbol)
            if meta is None:
                continue
            try:
                self.market.refresh_quote(symbol, stock=meta)
                quotes_used += 1
            except EgressLimitError as exc:
                self.logger.info("Top Picks quote refresh paused for %s: %s", country, exc)
                break
            except Exception as exc:
                self.logger.warning("Quote refresh failed for %s: %s", symbol, exc)

        print(
            f"{country}: refreshed {quotes_used}/{min(quote_budget, len(ranked))} "
            "leading candidate quotes"
        )

        rows: List[Dict[str, Any]] = []

        for index, stock in enumerate(ranked, start=1):
            rows.append(
                {
                    "country": stock["country"],
                    "symbol": stock["symbol"],
                    "company_name": stock["company_name"],
                    "exchange": stock["exchange"],
                    "overall_score": stock["overall_score"],
                    "growth_score": stock["growth_score"],
                    "quality_score": stock["quality_score"],
                    "financial_strength_score": stock[
                        "financial_strength_score"
                    ],
                    "valuation_score": stock["valuation_score"],
                    "rank": index,
                }
            )

        print(f"{country}: Saving {len(rows)} rows")

        if not rows:
            return []  # Preserve last-known-good ranking on an incomplete run.

        if self.repository.replace_country(country=country, rows=rows) is False:
            self.logger.warning("Preserving previous complete %s ranking", country)
            return []

        return rows

    def _get_current_holdings(self, country: str) -> Set[str]:
        """Get current Alpha holdings symbols for the market."""
        holdings = self.alpha_repo.get_all(country)
        return {h.get("symbol", "").upper() for h in holdings if h.get("symbol")}

    def _get_prior_top_picks(self, country: str) -> Set[str]:
        """Get previous day's top-50 picks for the market."""
        picks = self.repository.get_country(country=country, limit=50)
        return {p.get("symbol", "").upper() for p in picks if p.get("symbol")}

    def _order_universe_for_refresh(
        self,
        universe: List[Dict[str, Any]],
        current_holdings: Set[str],
        prior_top_picks: Set[str],
        stock_data: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """Order universe: Tier 1 (holdings), Tier 2 (prior picks), Tier 3 (oldest score first)."""
        tier1 = []
        tier2 = []
        tier3 = []

        for stock in universe:
            symbol = stock["symbol"].upper()
            if symbol in current_holdings:
                tier1.append(stock)
            elif symbol in prior_top_picks:
                tier2.append(stock)
            else:
                tier3.append(stock)

        # Tier 3: sort by score age (oldest score_calculated_at first, then missing score)
        def score_age_key(stock: Dict[str, Any]):
            symbol = stock["symbol"].upper()
            cached = stock_data.get(symbol)
            if cached and cached.get("score_calculated_at"):
                try:
                    return (0, cached["score_calculated_at"])
                except Exception:
                    return (1, "")
            elif cached and cached.get("updated_at"):
                try:
                    return (1, cached["updated_at"])
                except Exception:
                    return (2, "")
            return (2, "")

        tier3.sort(key=score_age_key)

        return tier1 + tier2 + tier3

    def get_country(
        self,
        country: str,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:

        return self.repository.get_country(
            country=country,
            limit=limit,
        )

