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
LEASE_EXPIRY_MINUTES = int(os.getenv("SCORE_REFRESH_LEASE_MINUTES", "30"))
MAX_BATCHES = int(os.getenv("SCORE_REFRESH_MAX_BATCHES", "5"))
MAX_RUNTIME_SECONDS = int(os.getenv("SCORE_REFRESH_MAX_RUNTIME", "300"))


def _queue_table_exists() -> bool:
    try:
        supabase.table("score_refresh_queue").select("id").limit(1).execute()
        return True
    except Exception:
        return False


class ScoreRefreshWorker:
    def __init__(self) -> None:
        self.market_service = MarketDataService()
        self.use_queue = _queue_table_exists()

    def recover_abandoned_locks(self) -> int:
        if not self.use_queue:
            return 0
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=LEASE_EXPIRY_MINUTES)).isoformat()
        try:
            r = (
                supabase.table("score_refresh_queue")
                .update({"status": "pending", "locked_by": None, "locked_at": None})
                .eq("status", "processing")
                .lt("locked_at", cutoff)
                .execute()
            )
            count = len(r.data or [])
            if count:
                logger.info("Recovered %d abandoned locks", count)
            return count
        except Exception as e:
            logger.warning("Failed to recover abandoned locks: %s", e)
            return 0

    def get_pending_symbols(self, limit: int = BATCH_SIZE) -> List[str]:
        if self.use_queue:
            return self._get_pending_from_queue(limit)
        return self._get_pending_from_stock_data(limit)

    def _get_pending_from_queue(self, limit: int) -> List[str]:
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
        cutoff = (datetime.now(timezone.utc) - timedelta(days=STALE_DAYS)).isoformat()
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
        if not self.use_queue:
            return True
        try:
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

    def run_multiple_batches(self) -> Dict[str, Any]:
        start_time = time.time()
        total_processed = 0
        total_success = 0
        total_failed = 0
        batches = 0
        self.recover_abandoned_locks()
        while batches < MAX_BATCHES and (time.time() - start_time) < MAX_RUNTIME_SECONDS:
            batch = self.run_batch()
            if batch["processed"] == 0:
                break
            total_processed += batch["processed"]
            total_success += batch["success"]
            total_failed += batch["failed"]
            batches += 1
            if batch["failed"] == batch["processed"] and batch["processed"] > 0:
                logger.warning("All stocks in batch failed, stopping")
                break
        return {
            "batches": batches,
            "total_processed": total_processed,
            "total_success": total_success,
            "total_failed": total_failed,
            "runtime_seconds": round(time.time() - start_time, 1),
        }
