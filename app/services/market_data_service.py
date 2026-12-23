from datetime import datetime, timedelta
import math
from typing import Any, Dict, Optional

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

        quote = self.yahoo.get_quote(yahoo_symbol)

        financials = self.yahoo.get_financials(yahoo_symbol)

        history = self.yahoo.get_financial_history(yahoo_symbol)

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

        if not required_financial_data_available:
            cached = self.stock_data_repo.get(symbol) or {}
            if isinstance(cached.get("score_json"), dict) and cached["score_json"].get("overall_score") is not None:
                # Leave the previous score and its inputs intact. The worker
                # sees an unsuccessful refresh, not a newly calculated score.
                return {**cached, "refresh_status": "incomplete"}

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
            "quote_json": to_dict(quote),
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

        return payload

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
