import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.core.supabase import supabase
from app.services.market_data_service import MarketDataService
from app.services.yahoo_egress import (
    get_shared_budget,
    EgressLimitError,
)
from app.services.yahoo_service import MarketDataUnavailableError

logger = logging.getLogger(__name__)

BATCH_SIZE = int(os.getenv("SCORE_REFRESH_BATCH_SIZE", "25"))
STALE_DAYS = int(os.getenv("SCORE_REFRESH_STALE_DAYS", "7"))


class ScoreRefreshWorker:
    """Resumable, budget-aware score refresh worker."""

    def __init__(self) -> None:
        self.market_service = MarketDataService()

    def get_pending_symbols(self, limit: int = BATCH_SIZE) -> List[str]:
        """Get symbols that need refreshing, prioritised."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=STALE_DAYS)).isoformat()

        # Priority 1: stocks without scores
        r = (
            supabase.table("stock_data")
            .select("symbol")
            .is_("score_json", "null")
            .limit(limit)
            .execute()
        )
        symbols = [row["symbol"] for row in (r.data or [])]

        if len(symbols) < limit:
            # Priority 2: stale scores
            remaining = limit - len(symbols)
            r2 = (
                supabase.table("stock_data")
                .select("symbol")
                .lt("updated_at", cutoff)
                .not_.is_("score_json", "null")
                .limit(remaining)
                .execute()
            )
            symbols.extend(row["symbol"] for row in (r2.data or []))

        return symbols[:limit]

    def run_batch(self) -> Dict[str, Any]:
        """Process one batch of stocks. Returns summary."""
        symbols = self.get_pending_symbols(BATCH_SIZE)
        if not symbols:
            return {"processed": 0, "success": 0, "failed": 0, "message": "No pending stocks"}

        success = 0
        failed = 0
        errors = []

        for symbol in symbols:
            try:
                stock = self.market_service.get_stock(symbol)
                if stock and stock.get("score_json"):
                    success += 1
                    logger.info("Refreshed %s", symbol)
                else:
                    failed += 1
                    errors.append(f"{symbol}: no score produced")
            except Exception as exc:
                failed += 1
                errors.append(f"{symbol}: {type(exc).__name__}: {exc}")
                logger.warning("Failed to refresh %s: %s", symbol, exc)

        return {
            "processed": len(symbols),
            "success": success,
            "failed": failed,
            "symbols": symbols,
            "errors": errors[:10],
        }
