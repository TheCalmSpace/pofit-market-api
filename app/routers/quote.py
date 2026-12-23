from datetime import datetime, timezone
import math

from fastapi import APIRouter, HTTPException, status

from app.models import ErrorResponse, QuoteResponse
from app.repositories.stock_data_repository import StockDataRepository
from app.services.market_data_service import MarketDataService, CACHE_TTL
from app.services.yahoo_service import SymbolNotFoundError
from app.utils.market_timestamp import parse_market_timestamp

router = APIRouter(prefix="/quote", tags=["Quote"])
market_service = MarketDataService()
stock_data_repo = StockDataRepository()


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
def get_quote(symbol: str) -> QuoteResponse:
    # Quote freshness depends on the provider's market timestamp, not on
    # whether an unrelated financial statement or score was downloaded.
    cached = None
    try:
        cached = _valid_quote(stock_data_repo.get_quote_data(symbol))
        timestamp = parse_market_timestamp(cached.market_timestamp) if cached else None
        now = datetime.now(timezone.utc)
        if cached and timestamp and timestamp <= now and now - timestamp < CACHE_TTL:
            return cached
        # A quote request must not download full financial statements.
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
