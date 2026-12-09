import logging
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from app.core.supabase import supabase

logger = logging.getLogger(__name__)


class HistoricalPriceService:
    """Cache-first historical price service."""

    def get_cached_prices(self, symbol: str, period: str = "1mo") -> Optional[List[Dict[str, Any]]]:
        """Get cached historical prices from Supabase."""
        try:
            r = (
                supabase.table("historical_prices")
                .select("trade_date, open, high, low, close, adj_close, volume")
                .eq("symbol", symbol.upper())
                .order("trade_date", desc=True)
                .limit(100)
                .execute()
            )
            if r.data:
                return [
                    {
                        "date": row.get("trade_date"),
                        "open": row.get("open"),
                        "high": row.get("high"),
                        "low": row.get("low"),
                        "close": row.get("close"),
                        "adj_close": row.get("adj_close"),
                        "volume": row.get("volume"),
                    }
                    for row in r.data
                ]
        except Exception as e:
            logger.warning("Failed to read historical prices for %s: %s", symbol, e)
        return None

    def store_prices(self, symbol: str, prices: List[Dict[str, Any]], source: str = "yahoo") -> int:
        """Store historical prices in Supabase. Returns count stored."""
        if not prices:
            return 0
        rows = []
        for p in prices:
            rows.append({
                "symbol": symbol.upper(),
                "trade_date": p.get("date"),
                "open": p.get("open"),
                "high": p.get("high"),
                "low": p.get("low"),
                "close": p.get("close"),
                "adj_close": p.get("adj_close"),
                "volume": p.get("volume"),
                "source": source,
            })
        try:
            supabase.table("historical_prices").upsert(rows, on_conflict="symbol,trade_date").execute()
            return len(rows)
        except Exception as e:
            logger.warning("Failed to store historical prices for %s: %s", symbol, e)
            return 0
