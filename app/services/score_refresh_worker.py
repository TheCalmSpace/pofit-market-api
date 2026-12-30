import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from app.services.yahoo_run_scope import yahoo_run
from app.core.supabase import supabase
from app.repositories.alpha_portfolio_repository import AlphaPortfolioRepository
from app.repositories.daily_top_picks_repository import DailyTopPicksRepository
from app.utils.postgrest import batched
from app.utils.market_timestamp import parse_market_timestamp
from app.services.market_data_service import MarketDataService
from app.services.yahoo_egress import (
    EgressLimitError, RunEgressLimitError, SHARED_MAX_REQUESTS, SHARED_MAX_RESPONSE_BYTES,
)
from app.services.valuation_benchmark_service import valuation_peer_snapshot
from app.services.automation_mode import oracle_score_worker_is_active
from app.services.yahoo_service import SymbolNotFoundError
from uuid import uuid4

logger = logging.getLogger(__name__)

BATCH_SIZE = int(os.getenv("SCORE_REFRESH_BATCH_SIZE", "10"))
STALE_DAYS = int(os.getenv("SCORE_REFRESH_STALE_DAYS", "7"))
LEASE_EXPIRY_MINUTES = int(os.getenv("SCORE_REFRESH_LEASE_MINUTES", "30"))
MAX_BATCHES = int(os.getenv("SCORE_REFRESH_MAX_BATCHES", "5"))
MAX_RUNTIME_SECONDS = int(os.getenv("SCORE_REFRESH_MAX_RUNTIME", "300"))

# Conservative starting estimate; adapt to measured stock downloads within
# each batch. These are admission hints, not replacement transport limits.
_MIN_STOCK_REQUESTS = 10
_MIN_STOCK_RESPONSE_BYTES = 256 * 1024
# Spare capacity only: never open another provider run for optional quotes.
_SPARE_QUOTE_REQUESTS = 8
_SPARE_QUOTE_BYTES = 256 * 1024
_SPARE_QUOTE_WINDOW = 12


def _queue_table_exists() -> bool:
    try:
        supabase.table("score_refresh_queue").select("id").limit(1).execute()
        return True
    except Exception:
        return False


def _recent_ranking_symbols(repository, now):
    """Use only complete, recent published rankings as refresh hints."""
    symbols = set()
    for market in ("IN", "US"):
        try:
            rows = repository.get_country(market, limit=50)
            stamps = {parse_market_timestamp(row.get("generated_at")) for row in rows}
            stamp = next(iter(stamps)) if len(stamps) == 1 else None
            if (len(rows) == 50 and [row.get("rank") for row in rows] == list(range(1, 51))
                    and all(row.get("country") == market and row.get("symbol") for row in rows)
                    and len({row["symbol"] for row in rows}) == 50
                    and stamp is not None and now - timedelta(days=7) <= stamp <= now):
                symbols.update(row["symbol"] for row in rows)
        except Exception:
            logger.warning("Could not read %s ranking for score priority; normal refresh continues", market)
    return symbols


def _fair_due_rows(rows, country_by_symbol, alpha_symbols, now, attempted, limit,
                   ranking_symbols=()):
    """Interleave Alpha with ranked and general research without changing due times.

    Each non-Alpha lane alternates markets. The least recently attempted lane
    goes first so a short batch cannot indefinitely starve ordinary stocks or
    published Top Picks. Persisted attempt times carry fairness across runs.
    """
    def time_value(value):
        return parse_market_timestamp(value) or datetime.min.replace(tzinfo=timezone.utc)

    alpha = set(alpha_symbols)
    ranked = set(ranking_symbols) - alpha
    lanes = ("ranked", "general")
    markets = ("IN", "US", "OTHER")
    groups = {lane: {market: [] for market in markets} for lane in lanes}
    priority = []
    recent = {lane: {market: datetime.min.replace(tzinfo=timezone.utc)
                     for market in markets} for lane in lanes}
    for row in rows:
        symbol = row["symbol"]
        if symbol not in country_by_symbol:
            continue
        market = country_by_symbol[symbol]
        market = market if market in markets else "OTHER"
        lane = "ranked" if symbol in ranked else "general"
        if symbol not in alpha:
            recent[lane][market] = max(recent[lane][market], time_value(row.get("last_attempt_at")))
        if (symbol in attempted or row.get("status", "pending") not in {"pending", "failed", "completed"}
                or time_value(row.get("next_retry_at")) > now):
            continue
        (priority if symbol in alpha else groups[lane][market]).append(row)

    def key(row):
        return (time_value(row.get("last_attempt_at")), row["priority"] if row.get("priority") is not None else 5,
                time_value(row.get("created_at")), row["symbol"])

    def market_order(lane):
        group = groups[lane]
        for items in group.values():
            items.sort(key=key)
        order = sorted(("IN", "US"), key=lambda market: (recent[lane][market], market))
        selected = []
        for i in range(max(len(group["IN"]), len(group["US"]))):
            for market in order:
                if i < len(group[market]):
                    selected.append(group[market][i])
            if len(selected) >= limit:
                break
        return (selected + group["OTHER"][:limit])[:limit]

    def interleave(sequences):
        return [rows[i] for i in range(max(map(len, sequences), default=0))
                for rows in sequences if i < len(rows)][:limit]

    priority.sort(key=key)
    lane_order = sorted(lanes, key=lambda lane: (max(recent[lane].values()), lanes.index(lane)))
    general = interleave([market_order(lane) for lane in lane_order])
    return interleave([priority, general])



def _new_listing_priority(stock, now):
    """Prioritize a recent catalogue insertion, not a guessed IPO date."""
    discovered = parse_market_timestamp(stock.get("created_at"))
    return 1 if discovered is not None and now - timedelta(days=7) <= discovered <= now else 5


def _incomplete_retry_delay(row, has_score, is_alpha):
    """Back off repeated missing fundamentals, not transient transport errors."""
    row = row or {}
    if has_score or is_alpha or row.get("last_success_at") or row.get("status") != "failed":
        return timedelta(days=1)
    attempts = max(1, min(3, int(row.get("attempts") or 0)))
    return timedelta(days=min(7, 2 ** attempts))


def _spare_quote_candidates(rows, countries, excluded, now, cursor):
    """Rotate deferred active stocks; don't duplicate imminent full refreshes."""
    candidates = []
    for symbol, row in rows.items():
        if (symbol in excluded or symbol not in countries
                or row.get("status") not in {"completed", "failed"}
                or "not found" in str(row.get("failure_reason") or "").lower()):
            continue
        retry = parse_market_timestamp(row.get("next_retry_at"))
        if retry is not None and retry > now:
            candidates.append(symbol)
    candidates.sort()
    if not candidates:
        return []
    window = min(_SPARE_QUOTE_WINDOW, len(candidates))
    slot = int(now.timestamp()) // (4 * 3600)
    start = (slot * MAX_BATCHES * _SPARE_QUOTE_WINDOW + cursor * _SPARE_QUOTE_WINDOW) % len(candidates)
    return [candidates[(start + i) % len(candidates)] for i in range(window)]


class ScoreRefreshWorker:
    def __init__(self) -> None:
        self.market_service = MarketDataService()
        self.use_queue = _queue_table_exists()
        self.worker_id = str(uuid4())
        self._attempts = {}
        self.priority_symbols = []
        self.ranking_symbols = set()
        self._queue_rows = None
        self._active_countries = {}
        self._attempted_in_run = set()
        self._spare_quotes_attempted = set()
        self._spare_quote_cursor = 0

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

    def prepare_queue(self) -> None:
        """Enroll active symbols and prioritize Alpha and recent daily rankings."""
        if not self.use_queue:
            raise RuntimeError("Score refresh queue unavailable; refusing untracked refresh")
        self.priority_symbols = list(dict.fromkeys(
            row["symbol"].upper()
            for market in ("IN", "US")
            for row in AlphaPortfolioRepository().get_all(market)
            if row.get("symbol")
        ))
        def paged_rows(table, fields, active=False):
            rows_by_symbol = {}
            offset = 0
            while True:
                query = supabase.table(table).select(fields).order("symbol")
                if active:
                    query = query.eq("is_active", True)
                rows = query.range(offset, offset + 999).execute().data or []
                rows_by_symbol.update((row["symbol"], row) for row in rows)
                if len(rows) < 1000:
                    return rows_by_symbol
                offset += 1000

        existing = paged_rows("score_refresh_queue",
            "symbol,attempts,status,priority,last_attempt_at,next_retry_at,created_at,last_success_at,failure_reason")
        active = paged_rows("stocks", "symbol,country,created_at", active=True)
        missing = sorted(active.keys() - existing.keys())
        now = datetime.now(timezone.utc)
        self.ranking_symbols = _recent_ranking_symbols(DailyTopPicksRepository(), now)
        for batch in batched(missing, 200):
            supabase.table("score_refresh_queue").upsert(
                [{"symbol": symbol} for symbol in batch],
                on_conflict="symbol", ignore_duplicates=True, returning="minimal",
            ).execute()
        for symbol in missing:
            existing[symbol] = {"symbol": symbol, "status": "pending", "attempts": 0,
                                "priority": 5, "created_at": now.isoformat()}
        # Newly discovered stocks should not wait behind thousands of never-
        # attempted jobs. Do not alter existing retry times or Alpha priority.
        for symbol, row in active.items():
            job = existing[symbol]
            if not job.get("last_attempt_at") and not job.get("attempts"):
                job["priority"] = min(job.get("priority") or 5, _new_listing_priority(row, now))
        self._queue_rows = existing
        self._active_countries = {symbol: row.get("country") or "OTHER"
                                  for symbol, row in active.items()}
        self._attempted_in_run.clear()
        self._spare_quotes_attempted.clear()
        self._spare_quote_cursor = 0
        logger.info("Score queue: %d active, %d enrolled, %d Alpha and %d ranking priorities",
                    len(active), len(missing), len(self.priority_symbols), len(self.ranking_symbols))

    def _get_pending_from_queue(self, limit: int) -> List[str]:
        if self._queue_rows is not None:
            selected = _fair_due_rows(self._queue_rows.values(), self._active_countries,
                                      self.priority_symbols, datetime.now(timezone.utc),
                                      self._attempted_in_run, limit, self.ranking_symbols)
            self._attempts = {row["symbol"]: row.get("attempts") or 0 for row in selected}
            return list(self._attempts)
        cutoff = datetime.now(timezone.utc).isoformat()

        def due():
            return (supabase.table("score_refresh_queue")
                    .select("symbol, attempts")
                    .in_("status", ["pending", "failed", "completed"])
                    .or_(f"next_retry_at.is.null,next_retry_at.lte.{cutoff}"))

        priority = []
        if self.priority_symbols:
            priority = (due().in_("symbol", self.priority_symbols)
                        .order("last_attempt_at", nullsfirst=True)
                        .order("symbol").limit(limit).execute().data or [])
        # Interleave priority and general jobs from the first request. A
        # bounded batch can stop after just a few stocks.
        general = (due().order("last_attempt_at", nullsfirst=True)
                   .order("priority").order("created_at")
                   .limit(limit + len(self.priority_symbols)).execute().data or [])
        prioritized = set(self.priority_symbols)
        general = [row for row in general if row["symbol"] not in prioritized]
        ordered = []
        for index in range(max(len(priority), len(general))):
            if index < len(priority):
                ordered.append(priority[index])
            if index < len(general):
                ordered.append(general[index])
        self._attempts = {}
        for row in ordered:
            self._attempts.setdefault(row["symbol"], row.get("attempts") or 0)
        self._attempts = dict(list(self._attempts.items())[:limit])
        return list(self._attempts)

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
            now = datetime.now(timezone.utc).isoformat()
            r = (
                supabase.table("score_refresh_queue")
                .update({"status": "processing", "locked_at": now, "locked_by": self.worker_id, "attempts": self._attempts.get(symbol, 0) + 1, "last_attempt_at": now})
                .eq("symbol", symbol)
                .in_("status", ["pending", "failed", "completed"])
                .or_(f"next_retry_at.is.null,next_retry_at.lte.{now}")
                .execute()
            )
            return bool(r.data)
        except Exception:
            return False

    def _complete_job(self, symbol: str, success: bool, error: str = None,
                      retry_delay: timedelta = timedelta(minutes=30),
                      deferred: bool = False) -> None:
        if not self.use_queue:
            return
        now = datetime.now(timezone.utc)
        payload = {
            "status": "completed" if success else "pending" if deferred else "failed",
            "locked_by": None,
            "locked_at": None,
            "failure_reason": None if success else (error or "")[:500],
            "next_retry_at": (now + (timedelta(days=STALE_DAYS) if success else retry_delay)).isoformat(),
        }
        if success:
            payload["last_success_at"] = now.isoformat()
        elif deferred and self._queue_rows is not None and symbol in self._queue_rows:
            # A budget pause is not a completed refresh attempt. Retain its
            # position and attempt count so the next bounded batch does not
            # repeatedly favor the other market over this deferred job.
            prior = self._queue_rows[symbol]
            payload["last_attempt_at"] = prior.get("last_attempt_at")
            payload["attempts"] = prior.get("attempts") or 0
        try:
            (supabase.table("score_refresh_queue").update(payload)
             .eq("symbol", symbol).eq("status", "processing")
             .eq("locked_by", self.worker_id).execute())
        except Exception as e:
            logger.warning("Failed to update queue for %s: %s", symbol, e)

    def run_batch(self) -> Dict[str, Any]:
        with yahoo_run() as usage:
            report = self._run_batch(usage)
            # Only use the unused part of a score batch that has already
            # reached its admission boundary. The next financial job stays
            # unclaimed, and a quote never changes its score queue status.
            if (report.get("boundary_pause") and report.get("success")
                    and not report.get("provider_failures")
                    and not report.get("budget_exhausted")):
                self._refresh_spare_quote(usage, report)
            return report

    def _refresh_spare_quote(self, usage, report):
        if (not self._queue_rows
                or usage.requests + _SPARE_QUOTE_REQUESTS > SHARED_MAX_REQUESTS
                or usage.bytes + _SPARE_QUOTE_BYTES > SHARED_MAX_RESPONSE_BYTES):
            return
        now = datetime.now(timezone.utc)
        symbols = _spare_quote_candidates(
            self._queue_rows, self._active_countries,
            self._attempted_in_run | self._spare_quotes_attempted, now,
            self._spare_quote_cursor,
        )
        self._spare_quote_cursor += 1
        if not symbols:
            return
        initial_requests, initial_bytes = usage.requests, usage.bytes
        try:
            rows = self.market_service.stock_data_repo.get_quote_data_many(symbols)
            cached = {row["symbol"]: row.get("quote_json") or {} for row in rows}
            for symbol in symbols:
                quote = cached.get(symbol, {})
                price = quote.get("current_price")
                before = parse_market_timestamp(quote.get("market_timestamp"))
                if (not isinstance(price, (int, float)) or isinstance(price, bool)
                        or not math.isfinite(price) or price <= 0
                        or (before is not None and now - before < timedelta(days=1))):
                    continue
                self._spare_quotes_attempted.add(symbol)
                report["quote_attempts"] = 1
                result = self.market_service.refresh_quote(symbol)
                after = parse_market_timestamp((result.get("quote_json") or {}).get("market_timestamp"))
                report["quote_updates"] = int(after is not None and after <= now and
                                              (before is None or after > before))
                break
        except RunEgressLimitError:
            logger.info("Optional quote reached the existing operation limit")
        except EgressLimitError:
            report["budget_exhausted"] = True
        except Exception:
            logger.warning("Optional quote refresh unavailable", exc_info=True)
        finally:
            report["requests"] = report.get("requests", 0) + usage.requests - initial_requests
            report["response_bytes"] = report.get("response_bytes", 0) + usage.bytes - initial_bytes

    def _run_batch(self, usage) -> Dict[str, Any]:
        symbols = self.get_pending_symbols(BATCH_SIZE)
        if not symbols:
            return {"processed": 0, "success": 0, "failed": 0, "message": "No pending stocks"}
        success = failed = processed = provider_failures = 0
        budget_exhausted = False
        run_limit_reached = False
        boundary_pause = False
        errors = []
        # Measure actual transport usage, not the number of service calls.
        initial_requests, initial_bytes = usage.requests, usage.bytes
        request_hint = _MIN_STOCK_REQUESTS
        byte_hint = _MIN_STOCK_RESPONSE_BYTES
        for symbol in symbols:
            if processed and (
                usage.requests + request_hint > SHARED_MAX_REQUESTS
                or usage.bytes + byte_hint > SHARED_MAX_RESPONSE_BYTES
            ):
                # Keep the next stock unclaimed and in its existing queue
                # position. The next batch starts with a fresh allowance.
                run_limit_reached = boundary_pause = True
                logger.info("Score batch paused before %s: insufficient remaining operation headroom", symbol)
                break
            self._attempted_in_run.add(symbol)
            if not self._claim_job(symbol):
                continue
            attempted_at = datetime.now(timezone.utc).isoformat()
            processed += 1
            before_requests, before_bytes = usage.requests, usage.bytes
            try:
                stock = self.market_service.refresh_stock(symbol)
                score = stock.get("score_json") if stock else None
                if isinstance(score, dict) and score.get("overall_score") is not None and stock.get("score_calculated_at") and stock.get("refresh_status") != "incomplete":
                    success += 1
                    self._complete_job(symbol, True)
                    logger.info("Refreshed %s", symbol)
                else:
                    failed += 1
                    reason = (stock or {}).get("refresh_reason") or "No new score produced"
                    delay = _incomplete_retry_delay(
                        (self._queue_rows or {}).get(symbol),
                        isinstance(score, dict) and score.get("overall_score") is not None,
                        symbol in self.priority_symbols,
                    )
                    self._complete_job(symbol, False, reason, delay)
                    errors.append(f"{symbol}: {reason}")
            except RunEgressLimitError as exc:
                processed -= 1
                run_limit_reached = True
                # A subsequent bounded batch can try this stock with a new
                # operation allowance. If even its first stock cannot fit,
                # defer it instead of repeatedly retrying the same work.
                delay = timedelta(0) if processed else timedelta(hours=1)
                self._complete_job(symbol, False, str(exc), delay, deferred=True)
                logger.info("Score batch reached its operation limit: %s", exc)
                break
            except EgressLimitError as exc:
                processed -= 1
                budget_exhausted = True
                self._complete_job(symbol, False, str(exc), timedelta(hours=1), deferred=True)
                logger.info("Score refresh paused: %s", exc)
                break
            except SymbolNotFoundError as exc:
                failed += 1
                self._complete_job(symbol, False, str(exc), timedelta(days=7))
                errors.append(f"{symbol}: symbol unavailable")
            except Exception as exc:
                failed += 1
                provider_failures += 1
                self._complete_job(symbol, False, f"{type(exc).__name__}: {exc}")
                errors.append(f"{symbol}: {type(exc).__name__}: {str(exc)[:100]}")
                logger.warning("Failed to refresh %s: %s", symbol, exc)
            request_hint = max(request_hint, usage.requests - before_requests)
            byte_hint = max(byte_hint, usage.bytes - before_bytes)
            # Budget branches break before reaching this update; their
            # persisted and in-memory queue position both remain unchanged.
            if self._queue_rows is not None and symbol in self._queue_rows:
                self._queue_rows[symbol]["last_attempt_at"] = attempted_at
        return {
            "processed": processed,
            "success": success,
            "failed": failed,
            "provider_failures": provider_failures,
            "budget_exhausted": budget_exhausted,
            "run_limit_reached": run_limit_reached,
            "boundary_pause": boundary_pause,
            "requests": usage.requests - initial_requests,
            "response_bytes": usage.bytes - initial_bytes,
            "symbols": symbols,
            "errors": errors[:10],
            "queue_mode": self.use_queue,
        }

    @valuation_peer_snapshot()
    def run_multiple_batches(self) -> Dict[str, Any]:
        if oracle_score_worker_is_active():
            logger.info("Oracle score worker owns scheduled refresh; Actions fallback not needed")
            return {"budget_exhausted": False, "batches": 0,
                    "total_processed": 0, "total_success": 0, "total_failed": 0,
                    "runtime_seconds": 0, "operation_pauses": 0, "owner": "oracle"}
        # Each batch has its own conservative 50-request/5-MB operation
        # allowance; all batches still share the persistent DAILY ledger.
        # The batch and runtime ceilings bound the whole invocation.
        start_time = time.monotonic()
        total_processed = 0
        total_success = 0
        total_failed = 0
        batches = 0
        budget_exhausted = False
        operation_pauses = 0
        boundary_pauses = 0
        requests = response_bytes = 0
        quote_attempts = quote_updates = 0
        self.recover_abandoned_locks()
        self.prepare_queue()
        while batches < MAX_BATCHES and (time.monotonic() - start_time) < MAX_RUNTIME_SECONDS:
            batch = self.run_batch()
            budget_exhausted = batch.get("budget_exhausted", False)
            run_limit_reached = batch.get("run_limit_reached", False)
            operation_pauses += int(run_limit_reached)
            boundary_pauses += int(batch.get("boundary_pause", False))
            requests += batch.get("requests", 0)
            response_bytes += batch.get("response_bytes", 0)
            quote_attempts += batch.get("quote_attempts", 0)
            quote_updates += batch.get("quote_updates", 0)
            if batch["processed"] == 0:
                # No forward progress: do not spin on an oversized stock.
                budget_exhausted = budget_exhausted or run_limit_reached
                break
            total_processed += batch["processed"]
            total_success += batch["success"]
            total_failed += batch["failed"]
            batches += 1
            if budget_exhausted:
                break
            if run_limit_reached and batch["success"] > 0:
                continue
            if (batch["failed"] == batch["processed"] and batch["processed"] > 0
                    and batch.get("provider_failures", batch["failed"]) > 0):
                logger.warning("Batch failed with upstream errors, stopping")
                break
        return {
            "budget_exhausted": budget_exhausted,
            "batches": batches,
            "total_processed": total_processed,
            "total_success": total_success,
            "total_failed": total_failed,
            "runtime_seconds": round(time.monotonic() - start_time, 1),
            "operation_pauses": operation_pauses,
            "boundary_pauses": boundary_pauses,
            "requests": requests,
            "response_bytes": response_bytes,
            "quote_attempts": quote_attempts,
            "quote_updates": quote_updates,
        }
