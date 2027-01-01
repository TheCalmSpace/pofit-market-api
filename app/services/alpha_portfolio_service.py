import logging
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Dict, List

from app.repositories.daily_top_picks_repository import DailyTopPicksRepository
from app.repositories.alpha_portfolio_repository import AlphaPortfolioRepository
from app.repositories.alpha_history_repository import AlphaHistoryRepository
from app.repositories.stock_data_repository import StockDataRepository
from app.services.market_data_service import MarketDataService
from app.services.alpha_membership_audit import membership_audit
from app.services.alpha_close_dates import completed_date_cutoff, inception_timestamp, MARKET_CLOSE
from app.services.alpha_verified_reconstruction import expected_sessions, session_close, SPECIAL


def _stable_unique(symbols) -> List[str]:
    """De-duplicate while preserving order.

    A symbol that appears more than once in `daily_top_picks` would otherwise
    be INSERTed (or DELETEd) more than once in the same reconcile.
    """

    seen = set()
    result: List[str] = []
    for symbol in symbols:
        if symbol and symbol not in seen:
            seen.add(symbol)
            result.append(symbol)
    return result


class AlphaPortfolioService:
    """Service that reconciles the Alpha Portfolio with today's
    `Daily Top Picks`.

    This service performs these steps for a single market:
    1. Read the current `alpha_portfolio`.
    2. Read today's `daily_top_picks` (top 15).
    3. Compare both lists and determine which symbols are `ADD` or
       `REMOVE`. Existing symbols that remain are implicitly `KEEP`.
    4. Write `ADD` and `REMOVE` events to `alpha_history`.
    5. Replace the `alpha_portfolio` table contents for the market
       with the new top-15 rows.

    Important: this class contains comparison logic only. It does not
    implement ranking, thresholds, partial rebalancing, or any
    scoring/eligibility rules.
    """

    ALPHA_SIZE = 15

    def __init__(self):
        self.daily_repo = DailyTopPicksRepository()
        self.alpha_repo = AlphaPortfolioRepository()
        self.history_repo = AlphaHistoryRepository()
        self.market = MarketDataService()
        self.stock_data_repo = StockDataRepository()
        self.logger = logging.getLogger(__name__)

    def _get_current_price(self, symbol: str) -> float:
        cached = self.stock_data_repo.get_quote_data(symbol)
        if cached:
            quote = cached.get("quote_json") or {}
            current_price = quote.get("current_price")
            if current_price is not None and float(current_price) > 0:
                return float(current_price)

        payload = self.market.get_stock(symbol)
        quote = payload.get("quote_json") or {}
        current_price = quote.get("current_price")
        if current_price is None or float(current_price) <= 0:
            raise ValueError(f"No valid current price for {symbol}")
        return float(current_price)

    def audit_membership(self, market: str) -> dict:
        holdings = self.alpha_repo.get_all(market)
        events = self.history_repo.get_events_before(
            market, datetime.now(timezone.utc).isoformat(), since=inception_timestamp(market),
        )
        return membership_audit(holdings, events)

    @staticmethod
    def _preopen_reference_session(market: str, now: datetime):
        """Only prepare or rebalance before a regular session, never mid-session."""
        zone = ZoneInfo(MARKET_CLOSE[market][0])
        local = now.astimezone(zone)
        today = local.date()
        opening = time(9, 15) if market == "IN" else time(9, 30)
        calendar = expected_sessions(market, today + timedelta(days=1))
        if today.isoformat() in calendar and (today.isoformat() in SPECIAL[market]
                or opening <= local.time() < MARKET_CLOSE[market][1]):
            return None
        upcoming = [day for day in calendar
                    if day >= today.isoformat() and day not in SPECIAL[market]
                    and now < datetime.combine(datetime.fromisoformat(day).date(), opening, tzinfo=zone)
                    and session_close(market, day) <= now + timedelta(hours=24)]
        if not upcoming:
            return None
        sessions = expected_sessions(market, completed_date_cutoff(market, now))
        return sessions[-1] if sessions else None

    def prepare_entry_references(self, market: str, picks, now=None):
        """Warm only likely entrants from the last complete ranking, no membership writes."""
        from app.services.yahoo_run_scope import priority_market_data
        from app.services.egress_errors import EgressLimitError

        now = now or datetime.now(timezone.utc)
        reference = self._preopen_reference_session(market, now)
        report = {"market": market, "reference": reference, "ready": [],
                  "missing": [], "budget_paused": False}
        if reference is None:
            return {**report, "status": "outside_premarket"}
        current = [r["symbol"].upper() for r in self.alpha_repo.get_all(market)]
        picked = [r["symbol"].upper() for r in picks[:self.ALPHA_SIZE]]
        if (len(current) != self.ALPHA_SIZE or len(set(current)) != self.ALPHA_SIZE
                or len(picked) != self.ALPHA_SIZE or len(set(picked)) != self.ALPHA_SIZE):
            return {**report, "status": "invalid_membership_or_ranking"}
        candidates = [symbol for symbol in picked if symbol not in current]
        with priority_market_data():
            for offset, symbol in enumerate(candidates):
                try:
                    ready = self.market.ensure_alpha_entry_reference(symbol, market, reference, now)
                except EgressLimitError:
                    report["budget_paused"] = True
                    report["missing"].extend(candidates[offset:])
                    break
                except Exception:
                    self.logger.exception("Alpha %s premarket reference failed for %s", market, symbol)
                    ready = False
                report["ready" if ready else "missing"].append(symbol)
        return {**report, "status": "prepared" if not report["missing"] else "incomplete"}

    def reconcile_verified_market(self, market: str, picks, now=None) -> int:
        """Coordinated mode: never partially mutate a portfolio or use stale picks."""
        live_clock = now is None
        now = now or datetime.now(timezone.utc)
        current = self.alpha_repo.get_all(market)
        current_symbols = [row["symbol"].upper() for row in current]
        picked = [row["symbol"].upper() for row in picks[:self.ALPHA_SIZE]]
        if (len(current_symbols) != self.ALPHA_SIZE or len(set(current_symbols)) != self.ALPHA_SIZE
                or len(picked) != self.ALPHA_SIZE or len(set(picked)) != self.ALPHA_SIZE):
            raise ValueError("Exactly 15 unique Alpha holdings and picks required")
        reference = self._preopen_reference_session(market, now)
        if reference is None:
            self.logger.info("No upcoming regular Alpha opening within maintenance window for %s; holdings unchanged", market)
            return len(current_symbols)
        # A quote-only refresh may lack a trustworthy provider timestamp.
        # Obtain genuine completed-session references for proposed entrants
        # before attempting the existing atomic portfolio mutation.
        missing = []
        from app.services.yahoo_run_scope import priority_market_data
        from app.services.egress_errors import EgressLimitError
        with priority_market_data():
            for symbol in picked:
                if symbol in current_symbols:
                    continue
                try:
                    if not self.market.ensure_alpha_entry_reference(symbol, market, reference, now):
                        missing.append(symbol)
                except EgressLimitError:
                    raise
                except Exception:
                    self.logger.exception("Alpha %s entry reference failed for %s", market, symbol)
                    missing.append(symbol)
        # Confirmed permanent exits get a vacancy-only repair before a normal
        # rebalance. An unavailable reference/ranking defers the whole change;
        # never silently discard a holding or immediately churn the replacement.
        if live_clock and self._preopen_reference_session(market, datetime.now(timezone.utc)) != reference:
            self.logger.warning("Alpha %s preparation crossed the reference window; holdings unchanged", market)
            return len(current_symbols)
        recovery = self.alpha_repo.recover_inactive(market, reference)
        if recovery["status"] != "healthy":
            self.logger.info("Alpha vacancy recovery %s: %s", market, recovery)
            return len(current_symbols)
        if missing:
            raise RuntimeError(f"Alpha {market} awaiting completed reference prices: {', '.join(missing)}")
        # A missing exit reference must not force a normal rebalance either.
        with priority_market_data():
            for symbol in current_symbols:
                if symbol not in picked and not self.market.ensure_alpha_entry_reference(
                        symbol, market, reference, now):
                    missing.append(symbol)
        if missing:
            raise RuntimeError(f"Alpha {market} awaiting completed exit reference prices: {', '.join(missing)}")
        if live_clock and self._preopen_reference_session(market, datetime.now(timezone.utc)) != reference:
            return len(current_symbols)
        # The RPC checks the latest ranking and official history again under
        # lock, then validates a provider-dated price for every new member.
        return self.alpha_repo.reconcile_verified(market, current_symbols, picked, reference)

    def reconcile_ranked_fallback(self, market: str, picks, now=None) -> int:
        """Final pre-open retry only: choose the highest-ranked feasible basket.

        A symbol-specific coverage gap may be skipped for this cycle. Budget,
        transport, calendar and database failures defer the whole mutation.
        The atomic RPC independently checks the same ranking and references.
        """
        from app.services.yahoo_run_scope import priority_market_data
        from app.services.yahoo_service import SymbolNotFoundError

        live_clock = now is None
        now = now or datetime.now(timezone.utc)
        final_retry = {"IN": time(9, 5), "US": time(18, 20)}[market]
        ist_now = now.astimezone(ZoneInfo("Asia/Kolkata"))
        reference = self._preopen_reference_session(market, now)
        if reference is None or ist_now.time() < final_retry:
            return self.ALPHA_SIZE
        current = [row["symbol"].upper() for row in self.alpha_repo.get_all(market)]
        ranked = [row["symbol"].upper() for row in picks]
        stamps = {row.get("generated_at") for row in picks}
        if (len(current) != self.ALPHA_SIZE or len(set(current)) != self.ALPHA_SIZE
                or len(ranked) != 50 or len(set(ranked)) != 50
                or [row.get("rank") for row in picks] != list(range(1, 51))
                or len(stamps) != 1 or None in stamps):
            raise ValueError("Fallback requires 15 holdings and one complete Top 50")
        generation = datetime.fromisoformat(str(next(iter(stamps))).replace("Z", "+00:00"))
        if (generation.tzinfo is None or generation > now
                or generation.astimezone(ist_now.tzinfo).date() != ist_now.date()):
            raise ValueError("Fallback requires today's completed ranking")

        def check_window():
            if live_clock and self._preopen_reference_session(
                    market, datetime.now(timezone.utc)) != reference:
                raise RuntimeError("Alpha fallback crossed the pre-open window")

        def ready(symbol):
            check_window()
            try:
                return self.market.ensure_alpha_entry_reference(symbol, market, reference, now)
            except SymbolNotFoundError:
                # Not permanent ineligibility: retry in the next ranking cycle.
                return False

        # Preserve the existing, independently audited terminal-event repair.
        check_window()
        recovery = self.alpha_repo.recover_inactive(market, reference)
        if recovery["status"] != "healthy":
            self.logger.info("Alpha %s vacancy recovery: %s", market, recovery)
            return self.ALPHA_SIZE

        retained = []
        selected = []
        skipped = []
        with priority_market_data():
            for symbol in current:
                if not ready(symbol):
                    retained.append(symbol)
            selected.extend(retained)
            for rank, symbol in enumerate(ranked, 1):
                if len(selected) == self.ALPHA_SIZE:
                    break
                if symbol in selected:
                    continue
                if symbol in current or ready(symbol):
                    selected.append(symbol)
                else:
                    skipped.append((rank, symbol))
        check_window()
        self.logger.info("Alpha %s ranked fallback: missing_entry_references=%s; "
                         "retained_missing_exit_references=%s; selected=%s",
                         market, skipped, retained, selected)
        if len(selected) != self.ALPHA_SIZE:
            raise RuntimeError("Alpha fallback lacks 15 feasible holdings; last portfolio preserved")
        if set(selected) == set(current):
            return self.ALPHA_SIZE
        return self.alpha_repo.reconcile_ranked_fallback(
            market, current, ranked, selected, reference,
            session_close(market, reference).isoformat(), generation.isoformat())

    def reconcile_all(self) -> Dict[str, int]:
        """Reconcile both supported markets and return resulting sizes.

        Returns a dict with keys `India` and `USA` mapping to the
        resulting portfolio sizes.
        """

        return {
            "India": self.reconcile_market("IN"),
            "USA": self.reconcile_market("US"),
        }

    def reconcile_market(self, market: str) -> int:
        """Reconcile a single market's alpha portfolio.

        Steps:
        - Load current portfolio and today's top picks.
        - Compute symbols to add and remove.
        - Record `ADD` and `REMOVE` events in `alpha_history`.
        - Replace the `alpha_portfolio` rows for the market with the
          new top-15 rows derived from the daily picks.

        Returns the resulting portfolio size (should be 15).
        """

        market = (market or "").upper()

        current_rows = self.alpha_repo.get_all(market)
        current_symbols = [r.get("symbol", "").upper() for r in current_rows]

        picks = self.daily_repo.get_country(country=market, limit=self.ALPHA_SIZE)
        picks_symbols = [r.get("symbol", "").upper() for r in picks]

        to_add = _stable_unique(s for s in picks_symbols if s not in current_symbols)
        to_remove = _stable_unique(s for s in current_symbols if s not in picks_symbols)
        to_keep = _stable_unique(s for s in picks_symbols if s in current_symbols)

        current_by_symbol = {
            (row.get("symbol") or "").upper(): row for row in current_rows
        }
        picks_by_symbol = {
            (pick.get("symbol") or "").upper(): pick for pick in picks
        }
        timestamp = datetime.now(timezone.utc).isoformat()
        new_rows: Dict[str, dict] = {}

        for pick in picks:
            symbol = (pick.get("symbol") or "").upper()
            existing = current_by_symbol.get(symbol)
            entry_price = existing.get("entry_price") if existing else None
            entry_date = existing.get("entry_date") if existing else None

            try:
                if entry_price is None or float(entry_price) <= 0:
                    raise ValueError("entry price is missing or non-positive")
                entry_price = float(entry_price)
            except (TypeError, ValueError):
                try:
                    entry_price = self._get_current_price(symbol)
                except Exception as exc:
                    self.logger.warning(
                        "Skipping Alpha holding %s without a valid entry price: %s",
                        symbol,
                        exc,
                    )
                    continue

            if entry_date is None:
                entry_date = timestamp

            # The keys below MUST match the real `public.alpha_portfolio`
            # columns. Production stores the score breakdown in
            # `overall_score`/`growth_score`/`quality_score`/
            # `financial_strength_score`/`valuation_score`; it has no `score`
            # and no `rank` column. Sending `score`/`rank` made every ADD fail
            # with SQLSTATE 42703 ("column alpha_portfolio.score does not
            # exist"), which aborted the whole reconcile before any holding
            # could be added or removed, for both markets at once.
            new_rows[symbol] = {
                "market": market,
                "symbol": symbol,
                "company_name": pick.get("company_name"),
                "exchange": pick.get("exchange"),
                "overall_score": pick.get("overall_score"),
                "growth_score": pick.get("growth_score"),
                "quality_score": pick.get("quality_score"),
                "financial_strength_score": pick.get("financial_strength_score"),
                "valuation_score": pick.get("valuation_score"),
                "entry_price": entry_price,
                "entry_date": entry_date,
            }

        for symbol in to_keep:
            if symbol not in new_rows:
                continue

            existing = current_by_symbol.get(symbol)
            row = new_rows[symbol]
            if not existing:
                continue

            changed_fields = [
                key for key in (
                    "market",
                    "symbol",
                    "company_name",
                    "exchange",
                    "overall_score",
                    "growth_score",
                    "quality_score",
                    "financial_strength_score",
                    "valuation_score",
                    "entry_price",
                    "entry_date",
                )
                if existing.get(key) != row.get(key)
            ]
            if not changed_fields:
                continue

            try:
                self.alpha_repo.update(row)
            except Exception as exc:
                self.logger.error(
                    "Failed to update Alpha holding %s (%s); continuing: %s",
                    symbol,
                    market,
                    exc,
                )
                continue

        for symbol in to_add:
            if symbol not in new_rows:
                continue
            row = new_rows[symbol]

            # A single holding must never be able to abort the whole
            # reconcile. Previously any INSERT failure raised out of this loop,
            # which skipped every remaining ADD and also every REMOVE, leaving
            # the portfolio frozen at its previous contents while the scheduler
            # logged a single line and carried on.
            try:
                inserted = self.alpha_repo.insert_one(row)
            except Exception as exc:
                self.logger.error(
                    "Failed to add Alpha holding %s (%s); continuing with the "
                    "rest of the batch: %s",
                    symbol,
                    market,
                    exc,
                )
                continue

            if inserted is None:
                self.logger.error(
                    "Alpha holding %s (%s) was not written; continuing with the "
                    "rest of the batch",
                    symbol,
                    market,
                )
                continue

            pick = picks_by_symbol[symbol]
            self.history_repo.insert_event(
                market=market,
                symbol=symbol,
                action=self.history_repo.ACTION_ADD,
                reason="Added from Daily Top Picks",
                price=row["entry_price"],
                score=pick.get("overall_score"),
                company_name=pick.get("company_name"),
            )

        for symbol in to_remove:
            row = current_by_symbol[symbol]
            try:
                self.alpha_repo.delete(symbol, market=market)
            except Exception as exc:
                self.logger.error(
                    "Failed to remove Alpha holding %s (%s); continuing: %s",
                    symbol,
                    market,
                    exc,
                )
                continue

            self.history_repo.insert_event(
                market=market,
                symbol=symbol,
                action=self.history_repo.ACTION_REMOVE,
                reason="Removed from Daily Top Picks",
                price=None,
                score=row.get("overall_score"),
                company_name=row.get("company_name"),
            )

        return len(new_rows)
