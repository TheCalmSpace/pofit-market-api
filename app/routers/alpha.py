from typing import List, Optional
from datetime import datetime, timezone

from fastapi import APIRouter, Query

from app.models import AlphaPerformanceReportResponse
from app.repositories.alpha_portfolio_repository import AlphaPortfolioRepository
from app.repositories.portfolio_performance_repository import PortfolioPerformanceRepository
from app.repositories.alpha_history_repository import AlphaHistoryRepository
from app.services.performance_service import PerformanceService
from app.services.automation_mode import coordinated_automation
from app.services.alpha_score_view import with_latest_scores
from app.repositories.stock_data_repository import StockDataRepository
import logging
from app.core.supabase import supabase


router = APIRouter(
	prefix="/alpha",
	tags=["Alpha"],
)


alpha_repo = AlphaPortfolioRepository()
history_repo = AlphaHistoryRepository()
perf_repo = PortfolioPerformanceRepository()
score_repo = StockDataRepository()
logger = logging.getLogger(__name__)


def _holdings_with_scores(market):
    holdings = alpha_repo.get_all(market)
    try:
        cached = score_repo.get_alpha_scores([h["symbol"] for h in holdings if h.get("symbol")])
    except Exception:
        logger.exception("Could not read latest Alpha scores for %s", market)
        cached = []
    return with_latest_scores(holdings, cached)


@router.get("/india")
def india():
	return _holdings_with_scores("IN")


@router.get("/us")
def us():
	return _holdings_with_scores("US")


@router.get("/history")
def history(market: Optional[str] = None, limit: int = 200):
	if market:
		return history_repo.get_recent(market, limit=limit)
	result = (
		supabase.table("alpha_history")
		.select("*")
		.order("performed_at", desc=True)
		.limit(limit)
		.execute()
	)
	return result.data or []


def _public_performance_report(market: str, period: str) -> dict:
    service = PerformanceService()
    if coordinated_automation():
        # Existing snapshots extend an unverified price/membership history.
        # Acquisition now runs independently, but returns must not be
        # presented as verified until historical reconciliation is approved.
        return service._not_available(
            market, period, service.BENCHMARKS.get(market),
            datetime.now(timezone.utc),
            "Alpha performance is undergoing historical price and membership validation.",
        )
    return service.report_performance(market, period)


def _build_performance_summary(market: str) -> dict:
	"""Build the Alpha performance payload from stored NAV snapshots.

	Returns are derived with the canonical `report_performance`
	calculation over the stored NAV series, then converted from a
	fraction to a percentage because the Alpha page renders these fields
	with a `%` suffix and does not rescale them.

	Reads are database-only. When fewer than two snapshots exist the
	canonical calculation reports `not_available` and every return stays
	None, so the page can show an explicit "building history" state
	instead of a fabricated figure.
	"""
	market = (market or "").upper()
	report = _public_performance_report(market, "since-inception")
	snapshot = perf_repo.get_latest(market) or {}

	portfolio_pct = report.get("portfolio_return")
	benchmark_pct = report.get("benchmark_return")
	excess_return = report.get("excess_return")

	if portfolio_pct is not None:
		portfolio_pct = portfolio_pct * 100.0
	if benchmark_pct is not None:
		benchmark_pct = benchmark_pct * 100.0

	alpha = (
		portfolio_pct - benchmark_pct
		if portfolio_pct is not None and benchmark_pct is not None
		else None
	)

	return {
		"market": market,
		"period": report.get("period"),
		"status": report.get("status"),
		"portfolio_return": portfolio_pct,
		"benchmark_return": benchmark_pct,
		"alpha": alpha,
		"excess_return": excess_return,
		"portfolio_nav": snapshot.get("portfolio_nav") if not coordinated_automation() else None,
		"benchmark_nav": snapshot.get("benchmark_nav") if not coordinated_automation() else None,
		"as_of": snapshot.get("as_of") or report.get("as_of"),
		"date": snapshot.get("date"),
		"holdings_count": snapshot.get("holdings_count") or 0,
		"benchmark": report.get("benchmark"),
		"reason": report.get("reason"),
	}


@router.get("/performance")
def performance(market: Optional[str] = None):
	if market:
		return _build_performance_summary(market)
	return {
		"india": _build_performance_summary("IN"),
		"usa": _build_performance_summary("US"),
	}


@router.get("/performance-report", response_model=AlphaPerformanceReportResponse)
def alpha_performance_report(
	market: str = Query(..., description="Market code: IN or US"),
	period: str = Query(
		...,
		description="Period: 1m, 3m, 6m, 1y, since-inception, or fy2025-26",
	),
):
	return _public_performance_report(market.upper(), period.lower())