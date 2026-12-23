from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.dependencies import get_optional_authenticated_user
from app.models import ErrorResponse, HistoricalResponse
from app.repositories.stock_data_repository import StockDataRepository
from app.repositories.stock_repository import StockRepository
from app.services import (
    InvalidMarketDataRequestError,
    MarketDataUnavailableError,
    SymbolNotFoundError,
)
from app.services.market_data_service import MarketDataService
from app.services.yahoo_egress import create_yahoo_service, EgressLimitError
from app.services.historical_price_service import HistoricalPriceService
from app.utils.symbol import resolve_yahoo_symbol

router = APIRouter(
    prefix="/historical",
    tags=["Historical"],
)
yahoo_service = create_yahoo_service()
stock_repo = StockRepository()
stock_data_repo = StockDataRepository()
market_service = MarketDataService()
historical_price_service = HistoricalPriceService()


@router.get(
    "/{symbol}",
    response_model=HistoricalResponse,
    responses={
        400: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
)
def get_historical_prices(
    symbol: str,
    period: str = Query("1mo", min_length=2),
    interval: str = Query("1d", min_length=2),
) -> HistoricalResponse:
    try:
        # Validate both arguments before consulting a daily-only cache.
        period = yahoo_service._normalize_period(period)
        interval = yahoo_service._normalize_interval(interval)
        cached_prices = historical_price_service.get_cached_prices(symbol, period) if interval == "1d" else None
        if cached_prices and historical_price_service.covers_requested_period(cached_prices, period):
            return HistoricalResponse(
                symbol=symbol.upper(),
                period=period,
                interval=interval,
                prices=cached_prices,
            )

        # Fallback to direct Yahoo call
        resolved = _resolve_symbol(symbol)
        try:
            result = yahoo_service.get_historical_prices(
                symbol=resolved,
                period=period,
                interval=interval,
            )
            if not result.prices and cached_prices:
                return HistoricalResponse(symbol=symbol.upper(), period=period, interval=interval,
                    prices=cached_prices, data_status="partial",
                    unavailable_reason="Cached history does not cover the full current period.")
            # Store in cache for future requests
            try:
                if interval == "1d" and hasattr(result, "prices") and result.prices:
                    historical_price_service.store_prices(
                        symbol, [dict(p.model_dump(), date=p.date.isoformat()) for p in result.prices],
                        source="yahoo_daily",
                    )
            except Exception:
                pass
            return result
        except InvalidMarketDataRequestError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        except SymbolNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc
        except (MarketDataUnavailableError, EgressLimitError) as exc:
            if cached_prices:
                return HistoricalResponse(symbol=symbol.upper(), period=period, interval=interval,
                    prices=cached_prices, data_status="partial",
                    unavailable_reason="Cached history does not cover the full current period.")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(exc),
            ) from exc
    except InvalidMarketDataRequestError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


def _resolve_symbol(symbol: str) -> str:
    stock = stock_repo.get_by_symbol_for_top_picks(symbol.upper())
    exchange = stock.get("exchange") if stock else None
    return resolve_yahoo_symbol(symbol.upper(), exchange)
