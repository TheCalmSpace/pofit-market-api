import math
from fastapi import APIRouter, Depends, HTTPException, status

from app.dependencies import get_optional_authenticated_user
from app.models.score import ScoreResponse
from app.repositories.stock_data_repository import StockDataRepository
from app.services.data_quality import DataQualityAssessor
from app.services.growth_coverage import growth_coverage
from app.services.published_score import published_score
from app.services.score_integrity import PILLARS
from app.services.data_quality_gate import DataQualityGate
from app.services.market_data_service import MarketDataService
from app.services.yahoo_service import (
    MarketDataUnavailableError,
    SymbolNotFoundError,
)

router = APIRouter()

market_service = MarketDataService()
stock_data_repo = StockDataRepository()


@router.get(
    "/score/{symbol}",
    response_model=ScoreResponse,
)
def get_score(symbol: str):
    try:
        cached = stock_data_repo.get_score_data(symbol)

        if not cached or not isinstance(cached.get("score_json"), dict) or cached["score_json"].get("overall_score") is None:
            stock = market_service.get_stock(symbol)
            cached = stock_data_repo.get_score_data(symbol)
        else:
            stock = cached

    except SymbolNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        # If we have a cached score, return it as stale instead of failing
        # (covers MarketDataUnavailableError, EgressLimitError, etc.)
        cached_fallback = stock_data_repo.get_score_data(symbol)
        if cached_fallback and cached_fallback.get("score_json") is not None:
            raw_cache = cached_fallback
            stock = cached_fallback
            cached = cached_fallback
            # Continue to return stale score below
        else:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(exc),
            ) from exc

    if stock.get("score_json") is None:
        return ScoreResponse(
            symbol=symbol.upper(),
            data_status="unavailable",
            unavailable_reason="Score unavailable because required financial data is incomplete.",
        )

    raw_cache = cached

    # If a valid cached score exists, return it as stale when quote is
    # missing/stale or the provider is unavailable, instead of blocking.
    cached_score = stock.get("score_json")
    if cached_score is not None:
        gate_report = DataQualityGate.assess(
            symbol=symbol.upper(),
            quote=stock.get("quote_json"),
            history=None,
            financials=stock.get("financials_json"),
            financial_history=stock.get("financial_history_json"),
            cached=raw_cache,
        )
        value = cached_score.get("overall_score") if isinstance(cached_score, dict) else None
        valid_score = (isinstance(value, (int, float)) and not isinstance(value, bool)
                       and math.isfinite(value) and 0 <= value <= 100)
        # Serving a last-known-good score does not authorize a new scoring
        # operation or rebalance. A recently refreshed quote must not hide a
        # valid older score merely because the score's own timestamp is stale.
        if (valid_score and not gate_report.is_scoring_allowed
                and gate_report.financial_status in ("VALID", "PARTIAL")
                and gate_report.price_validation_status != "INVALID"
                and gate_report.quote_status != "invalid"
                and (gate_report.score_status == "stale"
                     or gate_report.quote_status in ("insufficient", "partial", "stale"))):
            response = ScoreResponse(**cached_score)
            response.data_as_of = (raw_cache or {}).get("score_calculated_at")
            response.calculated_at = (raw_cache or {}).get("score_calculated_at")
            response.data_quality_status = "stale"
            response.company_type = gate_report.company_type
            response.unavailable_metrics = gate_report.unavailable_metrics
            return _annotate_growth(response, raw_cache)

    # Apply unified data quality gate
    gate_report = DataQualityGate.assess(
        symbol=symbol.upper(),
        quote=stock.get("quote_json"),
        history=None,
        financials=stock.get("financials_json"),
        financial_history=stock.get("financial_history_json"),
        cached=raw_cache,
    )

    if not gate_report.is_scoring_allowed:
        return ScoreResponse(
            symbol=symbol.upper(),
            data_status="insufficient_data",
            unavailable_reason=gate_report.overall_status,
            data_as_of=gate_report.data_as_of,
            calculated_at=gate_report.calculated_at,
            data_quality_status=gate_report.overall_status,
            company_type=gate_report.company_type,
            unavailable_metrics=gate_report.unavailable_metrics,
        )

    quality = DataQualityAssessor.assess_score(raw_cache)

    if quality["status"] == "stale":
        response = ScoreResponse(**stock["score_json"])
        response.data_as_of = quality.get("data_as_of")
        response.calculated_at = (raw_cache or {}).get("score_calculated_at")
        response.data_quality_status = "stale"
        response.company_type = gate_report.company_type
        response.unavailable_metrics = gate_report.unavailable_metrics
        return _annotate_growth(response, raw_cache)

    if quality["status"] != "fresh":
        return ScoreResponse(
            symbol=symbol.upper(),
            data_status="insufficient_data",
            unavailable_reason=f"Score data is {quality['status']}: {quality.get('reason')}",
            overall_score=quality.get("score"),
            model_version=quality.get("model_version"),
            data_as_of=quality.get("data_as_of"),
            calculated_at=gate_report.calculated_at,
            data_quality_status=quality["status"],
            company_type=gate_report.company_type,
            unavailable_metrics=gate_report.unavailable_metrics,
        )

    response = ScoreResponse(**stock["score_json"])
    response.data_as_of = (raw_cache or {}).get("score_calculated_at")
    response.calculated_at = (raw_cache or {}).get("score_calculated_at")
    response.model_version = quality.get("model_version")
    response.data_quality_status = "fresh"
    response.company_type = gate_report.company_type
    response.unavailable_metrics = gate_report.unavailable_metrics
    return _annotate_growth(response, raw_cache)


def _annotate_growth(response, cached):
    # Never label an old score with a quote-only row update timestamp.
    timestamp = DataQualityAssessor.verified_score_timestamp(cached)
    if timestamp is None:
        response.calculated_at = None
        response.data_as_of = None
    # Derive the same version as the scheduled ranking from the verified
    # source components. Preserve source timestamps and stale status.
    projected = published_score(cached)
    if projected is not None:
        for field in ("overall_score", "grade", "model_version", "pillar_input_coverage", *PILLARS):
            if field in projected:
                setattr(response, field, projected[field])
        if isinstance(projected.get("summary"), dict):
            from app.models.score import ScoreSummary
            response.summary = ScoreSummary(**projected["summary"])
    coverage = growth_coverage((cached or {}).get("metrics_json"))
    response.growth_input_status = coverage["growth_input_status"]
    response.growth_input_count = coverage["growth_input_count"]
    response.growth_confidence = coverage["growth_confidence"]
    # Missing evidence has a conservative zero contribution in the total,
    # but a null component in research responses, not a measured zero.
    for field in PILLARS:
        missing = response.pillar_input_coverage.get(field, {}).get("status") == "missing"
        if field == "growth_score":
            missing = missing or coverage["growth_input_status"] == "missing"
        if missing:
            setattr(response, field, None)
            if response.summary is not None:
                setattr(response.summary, field.removesuffix("_score"), "Unavailable")
            response.unavailable_metrics = list(dict.fromkeys([
                *response.unavailable_metrics, field + "_inputs"]))
    return response
