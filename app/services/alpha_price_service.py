import logging
from datetime import datetime, timedelta, date
from typing import Any, Dict, List, Optional, Set

from app.services.yahoo_run_scope import bounded_yahoo_run
from app.core.supabase import supabase
from app.repositories.stock_repository import StockRepository
from app.services.historical_price_service import HistoricalPriceService
from app.services.yahoo_egress import create_yahoo_service
from app.utils.symbol import resolve_yahoo_symbol

logger = logging.getLogger(__name__)

BENCHMARKS = {"IN": "^NSEI", "US": "^IXIC"}


class AlphaPriceService:
    """Dedicated price ingestion for Alpha portfolio constituents and benchmarks."""

    def __init__(self) -> None:
        self.yahoo = create_yahoo_service()
        self.stock_repo = StockRepository()
        self.price_service = HistoricalPriceService()

    def get_required_symbols(self) -> List[str]:
        """Get all unique Alpha constituents + benchmarks."""
        r = supabase.table("alpha_portfolio").select("market, symbol").execute()
        symbols = set()
        for row in (r.data or []):
            symbols.add(row["symbol"].upper())
        for bench in BENCHMARKS.values():
            symbols.add(bench)
        return sorted(symbols)

    def get_price_coverage(self) -> Dict[str, Any]:
        """Check price coverage for all Alpha instruments."""
        symbols = self.get_required_symbols()
        coverage = {}
        for sym in symbols:
            prices = self.price_service.get_cached_prices(sym)
            coverage[sym] = {
                "cached_count": len(prices) if prices else 0,
                "has_data": bool(prices),
            }
        return coverage

    def ingest_prices(self, symbol: str, period: str = "5y") -> Dict[str, Any]:
        """Retrieve and store historical prices for a single symbol."""
        try:
            resolved = self._resolve_symbol(symbol)
            result = self.yahoo.get_historical_prices(symbol=resolved, period=period, interval="1d")
            if result and hasattr(result, "prices") and result.prices:
                price_dicts = [
                    {
                        "date": p.date.isoformat() if hasattr(p.date, "isoformat") else str(p.date),
                        "open": p.open,
                        "high": p.high,
                        "low": p.low,
                        "close": p.close,
                        "adj_close": p.adj_close,
                        "volume": p.volume,
                    }
                    for p in result.prices
                ]
                stored = self.price_service.store_prices(symbol, price_dicts)
                return {"symbol": symbol, "stored": stored, "status": "success"}
            return {"symbol": symbol, "stored": 0, "status": "no_data"}
        except Exception as e:
            logger.warning("Failed to ingest prices for %s: %s", symbol, e)
            return {"symbol": symbol, "stored": 0, "status": "error", "error": str(e)[:200]}

    def _resolve_symbol(self, symbol: str) -> str:
        if symbol in BENCHMARKS.values():
            return symbol
        try:
            stock = self.stock_repo.get_by_symbol_for_top_picks(symbol)
            exchange = stock.get("exchange") if stock else None
            return resolve_yahoo_symbol(symbol, exchange)
        except Exception:
            return symbol

    @bounded_yahoo_run
    def ingest_all(self) -> Dict[str, Any]:
        """Ingest prices for all Alpha instruments. Returns summary."""
        symbols = self.get_required_symbols()
        results = []
        for sym in symbols:
            r = self.ingest_prices(sym)
            results.append(r)
        success = sum(1 for r in results if r["status"] == "success")
        total_stored = sum(r["stored"] for r in results)
        return {
            "total_instruments": len(symbols),
            "success": success,
            "failed": len(symbols) - success,
            "total_prices_stored": total_stored,
            "results": results,
        }
