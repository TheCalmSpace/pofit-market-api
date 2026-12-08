import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.core.supabase import supabase
from app.services.market_data_service import MarketDataService
from app.services.yahoo_egress import get_shared_budget, EgressLimitError
from app.services.yahoo_service import MarketDataUnavailableError

logger = logging.getLogger(__name__)

BATCH_SIZE = int(os.getenv("SCORE_REFRESH_BATCH_SIZE", "10"))
STALE_DAYS = int(os.getenv("SCORE_REFRESH_STALE_DAYS", "7"))


def _queue_table_exists() -> bool:
    try:
        supabase.table("score_refresh_queue").select("id").limit(1).execute()
        return True
    except Exception:
        return False


class ScoreRefreshWorker:
    """Resumable, budget-aware score refresh worker using persistent queue."""

    def __init__(self) -> None:
        self.market_service = MarketDataService()
        self.use_queue = _queue_table_exists()

    def get_pending_symbols(self, limit: int = BATCH_SIZE) -> List[str]:
        """Get symbols that need refreshing, prioritised."""
        if self.use_queue:
            return self._get_pending_from_queue(limit)
        return self._get_pending_from_stock_data(limit)

    def _get_pending_from_queue(self, limit: int) -> List[str]:
        """Get pending symbols from the queue table."""
        cutoff = datetime.now(timezone.utc).isoformat()
        r = (
            supabase.table("score_refresh_queue")
            .select("symbol")
            .in_("status", ["pending", "failed"])
            .or_(f"next_retry_at.is.null,next_retry_at.lte.{cutoff}")
            .order("priority")
            .order("created_at")
            .limit(limit)
            .execute()
        )
        return [row["symbol"] for row in (r.data or [])]

    def _get_pending_from_stock_data(self, limit: int) -> List[str]:
        """Fallback: get pending symbols from stock_data table."""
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

    def _claim_job(self, symbol: str) -> bool:
        """Atomically claim a job in the queue. Returns True if claimed."""
        if not self.use_queue:
            return True
        try:
            # Try to update status to 'processing' only if currently pending/failed
            r = (
                supabase.table("score_refresh_queue")
                .update({"status": "processing", "locked_at": datetime.now(timezone.utc).isoformat(), "locked_by": "worker", "attempts": 1})
                .eq("symbol", symbol)
                .in_("status", ["pending", "failed"])
                .execute()
            )
            return bool(r.data)
        except Exception:
            return False

    def _complete_job(self, symbol: str, success: bool, error: str = None) -> None:
        """Mark a job as completed or failed in the queue."""
        if not self.use_queue:
            return
        try:
            if success:
                supabase.table("score_refresh_queue").update({
                    "status": "completed",
                    "last_success_at": datetime.now(timezone.utc).isoformat(),
                    "locked_by": None,
                    "locked_at": None,
                }).eq("symbol", symbol).execute()
            else:
                # Schedule retry with backoff
                retry_at = datetime.now(timezone.utc) + timedelta(minutes=30)
                supabase.table("score_refresh_queue").update({
                    "status": "failed",
                    "failure_reason": (error or "")[:500],
                    "next_retry_at": retry_at.isoformat(),
                    "locked_by": None,
                    "locked_at": None,
                }).eq("symbol", symbol).execute()
        except Exception as e:
            logger.warning("Failed to update queue for %s: %s", symbol, e)

    def run_batch(self) -> Dict[str, Any]:
        """Process one batch of stocks. Returns summary."""
        symbols = self.get_pending_symbols(BATCH_SIZE)
        if not symbols:
            return {"processed": 0, "success": 0, "failed": 0, "message": "No pending stocks"}

        success = 0
        failed = 0
        errors = []

        for symbol in symbols:
            if not self._claim_job(symbol):
                continue

            try:
                stock = self.market_service.get_stock(symbol)
                if stock and stock.get("score_json"):
                    success += 1
                    self._complete_job(symbol, True)
                    logger.info("Refreshed %s", symbol)
                else:
                    failed += 1
                    self._complete_job(symbol, False, "No score produced")
                    errors.append(f"{symbol}: no score produced")
            except Exception as exc:
                failed += 1
                self._complete_job(symbol, False, f"{type(exc).__name__}: {exc}")
                errors.append(f"{symbol}: {type(exc).__name__}: {str(exc)[:100]}")
                logger.warning("Failed to refresh %s: %s", symbol, exc)

        return {
            "processed": len(symbols),
            "success": success,
            "failed": failed,
            "symbols": symbols,
            "errors": errors[:10],
            "queue_mode": self.use_queue,
        }
