from collections import OrderedDict
from datetime import datetime, timezone
import logging
import math
from threading import Lock
from time import monotonic

from fastapi import APIRouter, BackgroundTasks, HTTPException, status

from app.models import ErrorResponse, QuoteResponse
from app.repositories.stock_data_repository import StockDataRepository
from app.services.market_data_service import MarketDataService, CACHE_TTL
from app.services.yahoo_service import SymbolNotFoundError
from app.utils.market_timestamp import parse_market_timestamp

router = APIRouter(prefix="/quote", tags=["Quote"])
market_service = MarketDataService()
stock_data_repo = StockDataRepository()
logger = logging.getLogger(__name__)

# Public cache hits must never start an unbounded queue of provider work.
# The shared Yahoo ledger still enforces the existing per-run and daily budgets.
_quote_refresh_lock = Lock()
_quote_refresh_attempts = OrderedDict()
_QUOTE_RETRY_SECONDS = 15 * 60
_QUOTE_GLOBAL_GAP_SECONDS = 60
_QUOTE_ATTEMPT_CACHE_LIMIT = 2048
_last_quote_refresh = None


def _refresh_cached_quote(symbol: str) -> None:
    """Best-effort, bounded refresh after sending a cached HTTP response."""
    global _last_quote_refresh
    if not _quote_refresh_lock.acquire(blocking=False):
        return
    try:
        now = monotonic()
        last = _quote_refresh_attempts.get(symbol)
        if last is not None and now - last < _QUOTE_RETRY_SECONDS:
            return
        if _last_quote_refresh is not None and now - _last_quote_refresh < _QUOTE_GLOBAL_GAP_SECONDS:
            return
        _last_quote_refresh = now
        _quote_refresh_attempts[symbol] = now
        _quote_refresh_attempts.move_to_end(symbol)
        if len(_quote_refresh_attempts) > _QUOTE_ATTEMPT_CACHE_LIMIT:
            _quote_refresh_attempts.popitem(last=False)
        market_service.refresh_quote(symbol)
    except Exception:
        # Failure must not invalidate a previously verified price or the response.
        logger.debug("Deferred quote refresh unavailable for %s", symbol)
    finally:
        _quote_refresh_lock.release()


def _valid_quote(row):
    try:
        quote = QuoteResponse(**(row or {}).get("quote_json", {}))
        return quote if math.isfinite(quote.current_price) and quote.current_price > 0 else None
    except (TypeError, ValueError):
        return None


@router.get(
    "/{symbol}",
    response_model=QuoteResponse,
    responses={404: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
)
def get_quote(symbol: str, background_tasks: BackgroundTasks) -> QuoteResponse:
    # Quote freshness depends on the provider's market timestamp, not on
    # whether an unrelated financial statement or score was downloaded.
    cached = None
    try:
        cached = _valid_quote(stock_data_repo.get_quote_data(symbol))
        timestamp = parse_market_timestamp(cached.market_timestamp) if cached else None
        now = datetime.now(timezone.utc)
        if cached and timestamp and timestamp <= now and now - timestamp < CACHE_TTL:
            return cached
        if cached:
            # Preserve the provider timestamp so the client can identify old data.
            # A slow or unavailable provider must not delay a valid cached price.
            background_tasks.add_task(_refresh_cached_quote, symbol.upper())
            return cached
        # A cold quote request must not download full financial statements.
        refreshed = _valid_quote(market_service.refresh_quote(symbol))
        if refreshed:
            return refreshed
        if cached:
            return cached
        raise HTTPException(status_code=503, detail="No usable price available.")
    except SymbolNotFoundError as exc:
        if cached:
            return cached
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        if cached:
            return cached
        # Avoid exposing provider internals or credentials in a public response.
        raise HTTPException(status_code=503, detail="Price temporarily unavailable.") from exc
