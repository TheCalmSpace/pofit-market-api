from fastapi import APIRouter, Depends

from app.models.metrics import (
    FinancialStrengthMetrics,
    GrowthMetrics,
    MetricsResponse,
    QualityMetrics,
    ValuationMetrics,
)
from app.dependencies import get_optional_authenticated_user
from app.repositories.stock_repository import StockRepository
from app.repositories.stock_data_repository import StockDataRepository
from app.services.metrics_service import MetricsService
from app.services.score_integrity import corrected_cached_metrics
from app.services.yahoo_service import (
    MarketDataUnavailableError,
    SymbolNotFoundError,
)
from app.services.yahoo_egress import create_yahoo_service
from app.utils.symbol import resolve_yahoo_symbol

router = APIRouter()

yahoo = create_yahoo_service()
stock_repo = StockRepository()
stock_data_repo = StockDataRepository()


@router.get("/metrics/{symbol}")
def get_metrics(symbol: str):
    # Try cache first
    try:
        cached = stock_data_repo.get_research_section(symbol.upper(), "metrics_json")
        if cached and cached.get("metrics_json") is not None:
            try:
                return MetricsResponse(**corrected_cached_metrics(cached["metrics_json"], cached.get("financial_history_json")))
            except Exception:
                pass
    except Exception:
        pass

    resolved_symbol = _resolve_symbol(symbol)

    try:
        financials = yahoo.get_financials(resolved_symbol)
    except SymbolNotFoundError:
        return MetricsResponse(
            symbol=symbol.upper(),
            data_status="insufficient_data",
            unavailable_reason="Symbol not found.",
            growth=GrowthMetrics(),
            quality=QualityMetrics(),
            financial_strength=FinancialStrengthMetrics(),
            valuation=ValuationMetrics(),
        )
    except MarketDataUnavailableError as exc:
        # Try cached fallback
        try:
            cached_fb = stock_data_repo.get_research_section(symbol.upper(), "metrics_json")
            if cached_fb and cached_fb.get("metrics_json") is not None:
                try:
                    return MetricsResponse(**corrected_cached_metrics(cached_fb["metrics_json"], cached_fb.get("financial_history_json")))
                except Exception:
                    pass
        except Exception:
            pass
        return MetricsResponse(
            symbol=symbol.upper(),
            data_status="insufficient_data",
            unavailable_reason=str(exc),
            growth=GrowthMetrics(),
            quality=QualityMetrics(),
            financial_strength=FinancialStrengthMetrics(),
            valuation=ValuationMetrics(),
        )

    try:
        history = yahoo.get_financial_history(resolved_symbol)
    except SymbolNotFoundError:
        return MetricsResponse(
            symbol=symbol.upper(),
            data_status="insufficient_data",
            unavailable_reason="Symbol not found.",
            growth=GrowthMetrics(),
            quality=QualityMetrics(),
            financial_strength=FinancialStrengthMetrics(),
            valuation=ValuationMetrics(),
        )
    except MarketDataUnavailableError as exc:
        return MetricsResponse(
            symbol=symbol.upper(),
            data_status="insufficient_data",
            unavailable_reason=str(exc),
            growth=GrowthMetrics(),
            quality=QualityMetrics(),
            financial_strength=FinancialStrengthMetrics(),
            valuation=ValuationMetrics(),
        )

    if financials.data_status != "available" or history.data_status != "available":
        missing = []
        if financials.data_status != "available":
            missing.append("financials")
        if history.data_status != "available":
            missing.append("financial_history")

        return MetricsResponse(
            symbol=symbol.upper(),
            data_status="insufficient_data",
            unavailable_reason=f"Insufficient data: {', '.join(missing)} unavailable.",
            growth=GrowthMetrics(),
            quality=QualityMetrics(),
            financial_strength=FinancialStrengthMetrics(),
            valuation=ValuationMetrics(),
        )

    try:
        return MetricsService.build_metrics(
            history=history,
            financials=financials,
        )
    except Exception as exc:
        return MetricsResponse(
            symbol=symbol.upper(),
            data_status="insufficient_data",
            unavailable_reason=f"Metrics calculation failed: {exc}",
            growth=GrowthMetrics(),
            quality=QualityMetrics(),
            financial_strength=FinancialStrengthMetrics(),
            valuation=ValuationMetrics(),
        )


def _resolve_symbol(symbol: str) -> str:
    try:
        stock = stock_repo.get_by_symbol_for_top_picks(symbol.upper())
    except Exception:
        stock = None
    exchange = stock.get("exchange") if stock else None
    return resolve_yahoo_symbol(symbol.upper(), exchange)
