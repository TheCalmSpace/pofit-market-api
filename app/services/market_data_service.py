from datetime import datetime, timedelta, timezone
import logging
import math
from typing import Any, Dict, Optional

from app.models.financial_history import FinancialHistoryAnnualItem, FinancialHistoryResponse
from app.services.yahoo_run_scope import bounded_yahoo_run
from app.repositories.stock_repository import StockRepository
from app.repositories.stock_data_repository import StockDataRepository

from app.services.yahoo_service import YahooService, SymbolNotFoundError
from app.services.yahoo_egress import create_yahoo_service, EgressLimitError
from app.services.metrics_service import MetricsService
from app.services.score_service import ScoreService
from app.services.explanation_service import ExplanationService
from app.services.eligibility_service import EligibilityService

from app.utils.model_utils import to_dict
from app.utils.market_timestamp import parse_market_timestamp
from app.utils.symbol import BENCHMARK_SYMBOLS


logger = logging.getLogger(__name__)
CACHE_TTL = timedelta(hours=6)

# A benchmark row holds a quote and nothing else. "partial" is the existing
# cache_status value for a row whose quote is usable but whose fundamentals are
# not, which is exactly true for an index, so no new status is introduced.
BENCHMARK_CACHE_STATUS = "partial"


class MarketDataService:

    def __init__(self):
        self.stock_repo = StockRepository()
        self.stock_data_repo = StockDataRepository()

        self.yahoo = create_yahoo_service()
        self.metrics = MetricsService()
        self.score = ScoreService()
        self.explanation = ExplanationService()
        self.eligibility = EligibilityService()

    def get_stock(
        self,
        symbol: str,
    ) -> Dict[str, Any]:

        symbol = symbol.upper()

        stock = self.stock_repo.get_by_symbol(symbol)

        if stock is None:
            raise SymbolNotFoundError(symbol)

        cached = self.stock_data_repo.get(symbol)

        if self._is_cache_valid(cached):
            return cached

        return self.refresh_stock(symbol)

    def get_stock_for_top_picks(
        self,
        symbol: str,
    ) -> Dict[str, Any]:
        symbol = symbol.upper()

        stock = self.stock_repo.get_by_symbol_for_top_picks(symbol)

        if stock is None:
            raise SymbolNotFoundError(symbol)

        cached = self.stock_data_repo.get_for_top_picks(symbol)

        if self._is_cache_valid(cached):
            return cached

        return self.refresh_stock(symbol, stock=stock)

    def _yahoo_symbol_for(self, symbol: str, exchange: str) -> str:
        yahoo_symbol = symbol

        if "." not in yahoo_symbol:
            if exchange == "NSE":
                yahoo_symbol = f"{symbol}.NS"
            elif exchange == "BSE":
                yahoo_symbol = f"{symbol}.BO"

        return yahoo_symbol

    @bounded_yahoo_run
    def refresh_quote(
        self,
        symbol: str,
        stock: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Update only the cached quote for a symbol.

        Metrics, score, eligibility and explanation are all derived from
        fundamentals and price history, so a quote-only update leaves every
        derived value exactly as the previous full refresh computed it. This
        keeps prices current for the handful of symbols that can actually
        enter a portfolio without re-downloading the full financial history.
        """

        symbol = symbol.upper()

        if stock is None:
            stock = self.stock_repo.get_by_symbol(symbol)

        if stock is None:
            raise SymbolNotFoundError(symbol)

        exchange = (stock.get("exchange") or "").upper()
        yahoo_symbol = self._yahoo_symbol_for(symbol, exchange)

        # Lightweight: use fast_info only, no ticker.info call
        import yfinance as yf
        ticker = yf.Ticker(yahoo_symbol, session=self.yahoo._session)
        fast_info = ticker.fast_info

        current_price = getattr(fast_info, "last_price", None) or getattr(fast_info, "lastPrice", None)
        previous_close = getattr(fast_info, "previous_close", None) or getattr(fast_info, "previousClose", None)
        market_timestamp = (
            getattr(fast_info, "regular_market_time", None)
            or getattr(fast_info, "regularMarketTime", None)
            or getattr(fast_info, "last_trade_time", None)
            or getattr(fast_info, "lastTradeTime", None)
        )

        if current_price is None:
            raise SymbolNotFoundError(symbol)

        # A price-only refresh must never replace the whole research record or
        # advance its financial freshness timestamp.
        try:
            price = float(current_price)
        except (TypeError, ValueError):
            raise SymbolNotFoundError(symbol)
        if not math.isfinite(price) or price <= 0:
            raise SymbolNotFoundError(symbol)

        stored = self.stock_data_repo.get_quote_data(symbol) or {}
        previous_quote = stored.get("quote_json") or {}
        quote_data = dict(previous_quote)
        quote_data.setdefault("symbol", yahoo_symbol)
        quote_data.setdefault("company_name", stock.get("company_name") or symbol)
        quote_data["current_price"] = price
        if previous_close is not None:
            try:
                close = float(previous_close)
                if math.isfinite(close) and close > 0:
                    quote_data["previous_close"] = close
            except (TypeError, ValueError):
                pass
        timestamp = parse_market_timestamp(market_timestamp)
        if timestamp is None:
            try:
                metadata = ticker.get_history_metadata()
                # The timestamp must belong to the price we are storing.
                if isinstance(metadata, dict) and metadata.get("regularMarketPrice") is not None:
                    if math.isclose(float(metadata["regularMarketPrice"]), price, rel_tol=1e-9):
                        timestamp = parse_market_timestamp(metadata.get("regularMarketTime"))
            except EgressLimitError:
                raise
            except (AttributeError, TypeError, ValueError, KeyError):
                pass
        old_timestamp = parse_market_timestamp(previous_quote.get("market_timestamp"))
        if old_timestamp is not None and (timestamp is None or timestamp < old_timestamp):
            return {"quote_json": previous_quote}
        # Unknown provider time is not the time the HTTP request happened.
        quote_data["market_timestamp"] = (
            timestamp.isoformat() if timestamp else None
        )

        payload = {"quote_json": quote_data}
        if quote_data != previous_quote:
            self.stock_data_repo.save(symbol, payload)
        return payload

    @bounded_yahoo_run
    def ensure_alpha_entry_reference(self, symbol: str, market: str, session: str, now: datetime) -> bool:
        """Use a dated cached quote or the actual completed session close.

        Do not download fundamentals, advance score freshness or invent a
        quote time. A daily bar is explicitly identified as a session close.
        The existing atomic membership RPC still validates every entry.
        """
        from app.services.alpha_verified_reconstruction import expected_sessions, session_close, ZONES

        cutoff = session_close(market, session)
        if now < cutoff:
            return False

        def usable(quote):
            try:
                stamp = parse_market_timestamp(quote.get("market_timestamp"))
                price = float(quote.get("current_price"))
                return (stamp is not None and cutoff <= stamp <= now + timedelta(minutes=5)
                        and stamp.astimezone(ZONES[market]).date().isoformat() == session
                        and math.isfinite(price) and price > 0)
            except (TypeError, ValueError, OverflowError):
                return False

        existing = (self.stock_data_repo.get_quote_data(symbol) or {}).get("quote_json") or {}
        if usable(existing):
            return True

        stock = self.stock_repo.get_by_symbol(symbol)
        if not stock:
            return False
        resolved = self._yahoo_symbol_for(symbol.upper(), (stock.get("exchange") or "").upper())
        from app.services.historical_price_service import HistoricalPriceService
        sessions = expected_sessions(market, datetime.fromisoformat(session).date())
        if not sessions or sessions[-1] != session:
            return False
        previous_session = sessions[-2] if len(sessions) >= 2 else None
        history = HistoricalPriceService()
        closes = history.get_verified_session_closes(symbol, session)
        if session not in closes:
            # A short Yahoo window can lag or omit a bar that is available in
            # the normal monthly daily-history response. Only retry a coverage
            # gap, never a transport or budget failure, and never use another
            # session's close as a substitute.
            for period in ("5d", "1mo"):
                result = self.yahoo.get_historical_prices(resolved, period=period, interval="1d")
                bars = {}
                for bar in result.prices or []:
                    try:
                        day = str(bar.date)
                        price = float(bar.close)
                        if day in (session, previous_session) and math.isfinite(price) and price > 0:
                            bars[day] = {
                                "date": day, "close": price, "open": getattr(bar, "open", None),
                                "high": getattr(bar, "high", None), "low": getattr(bar, "low", None),
                                "adj_close": getattr(bar, "adj_close", None), "volume": getattr(bar, "volume", None),
                            }
                    except (TypeError, ValueError, OverflowError):
                        continue
                if session not in bars:
                    logger.info("Alpha %s entry reference %s: Yahoo %s missing completed %s",
                                market, symbol, period, session)
                    continue
                # Persist the newly acquired exact bar, not an older or open
                # session. Future preflights and Alpha NAV recovery can reuse it.
                if history.store_prices(symbol, [bars[session]], source="yahoo_alpha_daily") != 1:
                    # A database write failure is not a provider coverage gap.
                    # The ranked fallback must defer, not skip this candidate.
                    raise RuntimeError(
                        f"Alpha {market} entry reference {symbol}: verified close write failed for {session}"
                    )
                closes = {day: bar["close"] for day, bar in bars.items()}
                break
        if session not in closes:
            logger.warning("Alpha %s entry reference %s: no verified close for %s",
                           market, symbol, session)
            return False

        # Re-read before saving; a newer concurrent quote always wins.
        existing = (self.stock_data_repo.get_quote_data(symbol) or {}).get("quote_json") or {}
        if usable(existing):
            return True
        old_stamp = parse_market_timestamp(existing.get("market_timestamp"))
        if old_stamp is not None and old_stamp > cutoff:
            return False
        quote = dict(existing)
        quote.setdefault("symbol", resolved)
        quote.setdefault("company_name", stock.get("company_name") or symbol)
        quote.update(current_price=closes[session],
                     previous_close=closes.get(previous_session),
                     market_timestamp=cutoff.isoformat())
        self.stock_data_repo.save(symbol, {"quote_json": quote})
        return True

    @bounded_yahoo_run
    def refresh_benchmark_quote(self, symbol: str) -> Dict[str, Any]:
        """Refresh the cached quote for a benchmark index.

        A benchmark index is not a stock, so `refresh_quote` cannot be used:
        that method requires a `stocks` row to resolve the exchange, and a
        benchmark deliberately has none. `refresh_stock` must never be pointed
        at an index either, because it would re-download financials and five
        years of price history on a schedule that never retires.

        This is therefore a quote-only path that stores exactly what the
        performance calculation needs - `current_price` and `previous_close`
        inside `quote_json`, plus `updated_at` as the freshness marker - and
        nothing else. Eligibility, metrics, score, explanation and every
        financial column are left untouched: an index has no fundamentals, so
        writing any value for them would be fabricating data.

        EGRESS: one `get_quote` call, measured at roughly 30 KB for ^NSEI and
        34 KB for ^IXIC. No historical download, no per-stock request, and no
        call at all outside a scheduled market snapshot.

        Raises SymbolNotFoundError for anything that is not a known benchmark,
        so this can never be used to write a partial row for a real stock.
        """
        symbol = (symbol or "").strip().upper()

        if symbol not in BENCHMARK_SYMBOLS:
            raise SymbolNotFoundError(symbol)

        # The benchmark symbol is already a Yahoo index ticker. There is no
        # `stocks` row to map an exchange from, so it is passed through as-is.
        quote = self.yahoo.get_quote(symbol)

        payload = {
            "quote_json": to_dict(quote),
            "cache_status": BENCHMARK_CACHE_STATUS,
            "updated_at": datetime.utcnow().isoformat(),
        }

        self.stock_data_repo.save(symbol, payload)

        return payload

    @bounded_yahoo_run
    def refresh_stock(
        self,
        symbol: str,
        stock: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:

        symbol = symbol.upper()

        if stock is None:
            stock = self.stock_repo.get_by_symbol(symbol)

        if stock is None:
            raise SymbolNotFoundError(symbol)

        exchange = (stock.get("exchange") or "").upper()

        yahoo_symbol = self._yahoo_symbol_for(symbol, exchange)

        print("=" * 80)
        print(f"DB SYMBOL    : {symbol}")
        print(f"EXCHANGE     : {exchange}")
        print(f"YAHOO SYMBOL : {yahoo_symbol}")
        print("=" * 80)

        quote, financials, history = self.yahoo.get_stock_snapshot(yahoo_symbol)

        self.stock_repo.update_metadata(
            symbol=symbol,
            sector=financials.sector,
            industry=financials.industry,
        )

        eligibility = self.eligibility.build(
            quote=quote,
            financials=financials,
        )

        required_financial_data_available = (
            financials.data_status == "available"
            and history.data_status == "available"
        )

        cached = self.stock_data_repo.get(symbol)
        cached = cached if isinstance(cached, dict) else {}
        history = self._recover_reported_growth_history(cached.get("financial_history_json"), history)
        old_score = cached.get("score_json")
        previous_quote = cached.get("quote_json")
        new_quote = to_dict(quote)
        selected_quote = self._select_quote(new_quote, previous_quote)
        refresh_reason = None
        if not required_financial_data_available:
            refresh_reason = f"Financial snapshot incomplete: financials={financials.data_status}, history={history.data_status}"
        elif (isinstance(old_score, dict) and old_score.get("overall_score") is not None
              and self._loses_growth_history(cached.get("financial_history_json"), to_dict(history))):
            refresh_reason = "Provider growth history coverage regressed"
        if refresh_reason and isinstance(old_score, dict) and old_score.get("overall_score") is not None:
            # A financial coverage gap is not a price coverage gap. Store a
            # genuinely newer, timestamped quote without changing financial
            # or score timestamps, eligibility, or the existing score.
            incoming_time = self._verified_quote_time(new_quote)
            previous_time = self._verified_quote_time(previous_quote)
            if incoming_time is not None and (previous_time is None or incoming_time > previous_time):
                self.stock_data_repo.save(symbol, {"quote_json": new_quote})
                cached = {**cached, "quote_json": new_quote}
            return {**cached, "refresh_status": "incomplete", "refresh_reason": refresh_reason}

        metrics = None
        score = None
        explanation = None
        score_calculated_at = None
        if required_financial_data_available:
            metrics = self.metrics.build_metrics(history, financials)
            score = self.score.build_score(metrics)
            explanation = self.explanation.build_explanation(score)
            score_calculated_at = datetime.utcnow().isoformat()

        payload = {
            "quote_json": selected_quote,
            "metrics_json": to_dict(metrics) if metrics else None,
            "score_json": to_dict(score) if score else None,
            "eligibility_json": to_dict(eligibility),
            "explanation_json": to_dict(explanation) if explanation else None,
            "financials_json": to_dict(financials),
            "financial_history_json": to_dict(history),
            "cache_status": "fresh" if required_financial_data_available else "partial",
            "updated_at": datetime.utcnow().isoformat(),
        }
        if score_calculated_at:
            payload["score_calculated_at"] = score_calculated_at

        self.stock_data_repo.save(
            symbol,
            payload,
        )

        if refresh_reason:
            return {**payload, "refresh_status": "incomplete", "refresh_reason": refresh_reason}
        return payload

    @staticmethod
    def _verified_quote_time(quote):
        if not isinstance(quote, dict):
            return None
        price = quote.get("current_price")
        if (not isinstance(price, (int, float)) or isinstance(price, bool)
                or not math.isfinite(price) or price <= 0):
            return None
        timestamp = parse_market_timestamp(quote.get("market_timestamp"))
        return timestamp if timestamp and timestamp <= datetime.now(timezone.utc) else None

    @classmethod
    def _select_quote(cls, incoming, previous):
        """A full financial refresh must not downgrade an already dated quote."""
        old_time = cls._verified_quote_time(previous)
        new_time = cls._verified_quote_time(incoming)
        if old_time is not None and (new_time is None or new_time < old_time):
            return previous
        return incoming

    @staticmethod
    def _recover_reported_growth_history(previous: Any, current: FinancialHistoryResponse) -> FinancialHistoryResponse:
        """Recover already reported values only with corroborated fiscal periods.

        Old caches have year labels, not exact period ends. Require matching
        security/currency and at least two independent nonzero statement
        anchors, with no conflicts among available anchors, before joining
        same-year values. Refuse ambiguous histories or EPS basis changes.
        """
        if (not isinstance(previous, dict) or current.data_status != "available"
                or previous.get("data_status") != "available"
                or not current.currency or previous.get("currency") != current.currency
                or previous.get("symbol") != current.symbol or not current.annual):
            return current
        old_rows = previous.get("annual")
        if not isinstance(old_rows, list):
            return current

        def reported(value):
            return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

        def same(a, b):
            return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-9)

        old = {}
        for row in old_rows:
            if not isinstance(row, dict) or type(row.get("year")) is not int:
                return current
            if row["year"] in old:
                return current
            old[row["year"]] = row
        new = {item.year: item for item in current.annual}
        if len(new) != len(current.annual):
            return current

        # Across the three statements, corroborate the fiscal period rather
        # than assuming the same calendar-year label is sufficient.
        anchors = ("net_income", "gross_profit", "operating_income",
                   "operating_cash_flow", "total_assets", "shareholders_equity")
        verified = set()
        for year in old.keys() & new.keys():
            pairs = [(old[year].get(k), getattr(new[year], k)) for k in anchors]
            common = [(a, b) for a, b in pairs if reported(a) and reported(b)]
            if (sum(a != 0 and b != 0 and same(a, b) for a, b in common) >= 2
                    and all(same(a, b) for a, b in common)):
                verified.add(year)
        if not verified:
            return current

        # EPS may be restated after a split. Supplement only when overlapping
        # reported EPS agrees, or when all current EPS is missing (no mixing).
        eps_pairs = [(old[y].get("eps"), new[y].eps) for y in verified
                     if reported(old[y].get("eps")) and reported(new[y].eps)]
        eps_compatible = (all(not reported(x.eps) for x in new.values())
                          or bool(eps_pairs) and all(same(a, b) for a, b in eps_pairs))
        annual = []
        for item in current.annual:
            patch = {}
            if item.year in verified:
                for field in ("revenue", "eps", "free_cash_flow"):
                    value = old[item.year].get(field)
                    if (getattr(item, field) is None and reported(value)
                            and (field != "eps" or eps_compatible)):
                        patch[field] = value
            annual.append(item.model_copy(update=patch) if patch else item)

        # Keep the rolling six-year window needed for exact five-year CAGR.
        # Never replace a current year containing reported statement values.
        for year, row in old.items():
            if max(new) - 5 <= year < min(new):
                try:
                    item = FinancialHistoryAnnualItem.model_validate(row)
                except (TypeError, ValueError):
                    continue
                if not eps_compatible:
                    item = item.model_copy(update={"eps": None})
                if any(reported(getattr(item, k)) for k in ("revenue", "eps", "free_cash_flow")):
                    annual.append(item)
        return current.model_copy(update={"annual": sorted(annual, key=lambda x: x.year, reverse=True)})

    @staticmethod
    def _loses_growth_history(previous: Any, current: Any) -> bool:
        """Detect provider coverage regressions, not legitimate lower growth."""
        def annual_rows(payload: Any) -> Dict[int, Dict[str, Any]]:
            if not isinstance(payload, dict):
                return {}
            return {
                row["year"]: row for row in payload.get("annual", []) or []
                if isinstance(row, dict) and isinstance(row.get("year"), int)
            }

        def reported(value: Any) -> bool:
            return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

        old, new = annual_rows(previous), annual_rows(current)
        if not old:
            return False
        if not new or max(new) < max(old):
            return True
        newest = max(new)
        oldest = max(min(new), newest - 5)
        for year, row in old.items():
            # A provider's rolling history may legitimately drop older years,
            # but it must not lose already reported values within its window.
            if oldest <= year <= newest:
                for field in ("revenue", "eps", "free_cash_flow"):
                    if reported(row.get(field)) and not reported(new.get(year, {}).get(field)):
                        return True
        # A new fiscal-year column can arrive before its statements are complete.
        if newest > max(old):
            for field in ("revenue", "eps", "free_cash_flow"):
                if reported(old[max(old)].get(field)) and not reported(new[newest].get(field)):
                    return True
        return False

    def _is_cache_valid(
        self,
        cached: Optional[Dict[str, Any]],
    ) -> bool:

        if cached is None:
            return False

        if cached.get("cache_status") not in {"fresh", "partial"}:
            # Allow cached entries missing cache_status if they have quote data
            # and are recent (legacy rows) - but prefer refresh if missing financials
            if cached.get("cache_status") is None and cached.get("quote_json"):
                updated = cached.get("updated_at")
                if updated:
                    try:
                        updated = datetime.fromisoformat(
                            updated.replace("Z", "+00:00")
                        )
                        updated = updated.replace(tzinfo=None)
                        # If missing financials/financial_history, treat as invalid for full data
                        if cached.get("financials_json") is None or cached.get("financial_history_json") is None:
                            return False
                        return (
                            datetime.utcnow() - updated
                        ) < CACHE_TTL
                    except Exception:
                        pass
            return False

        updated = cached.get("updated_at")

        if updated is None:
            return False

        try:
            updated = datetime.fromisoformat(
                updated.replace("Z", "+00:00")
            )
        except Exception:
            return False

        updated = updated.replace(tzinfo=None)

        if (
            datetime.utcnow() - updated
        ) >= CACHE_TTL:
            return False
        
        # If cache is fresh but missing financial data, refresh
        if cached.get("financials_json") is None or cached.get("financial_history_json") is None:
            return False

        return True
