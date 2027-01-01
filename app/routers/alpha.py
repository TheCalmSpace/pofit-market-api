from typing import List, Literal, Optional

from fastapi import APIRouter, Query

from app.models import AlphaPerformanceReportResponse
from app.repositories.alpha_portfolio_repository import AlphaPortfolioRepository
from app.repositories.portfolio_performance_repository import PortfolioPerformanceRepository
from app.repositories.alpha_history_repository import AlphaHistoryRepository
from app.services.performance_service import PerformanceService
from app.services.automation_mode import coordinated_automation
from app.services.alpha_score_view import with_latest_scores
from app.services.alpha_verified_reporting import get_verified_report, get_verified_reports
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
    if coordinated_automation() or period in {"verified-forward", "reconstructed-inception", "reconstructed-1m"}:
        return get_verified_report(market, period)
    return PerformanceService().report_performance(market, period)


def _build_performance_summary(market: str, period: str = "since-inception") -> dict:
	"""Build the Alpha performance payload from verified closes or legacy NAVs.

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
	report = _public_performance_report(market, period)
	coordinated = coordinated_automation() or period in {"verified-forward", "reconstructed-inception", "reconstructed-1m"}
	snapshot = {} if coordinated else (perf_repo.get_latest(market) or {})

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
		"portfolio_nav": report.get("portfolio_nav") if coordinated else snapshot.get("portfolio_nav"),
		"benchmark_nav": report.get("benchmark_nav") if coordinated else snapshot.get("benchmark_nav"),
		"as_of": snapshot.get("as_of") or report.get("as_of"),
		"date": report.get("date_end") if coordinated else snapshot.get("date"),
		"holdings_count": report.get("holdings_count", 0) if coordinated else snapshot.get("holdings_count") or 0,
		"benchmark": report.get("benchmark"),
		"reason": report.get("reason"),
		**({"benchmark_only": True, "benchmark_status": report["benchmark_status"]}
		   if report.get("benchmark_only") else {}),
		**({
			"verified_cumulative": report.get("verified_cumulative", False),
			"date_start": report.get("date_start"),
			"daily_complete": report.get("daily_complete"),
			"omitted_special_sessions": report.get("omitted_special_sessions", []),
			"price_basis": report.get("price_basis"),
			"coverage_warning": report.get("coverage_warning"),
			"original_portfolio_return": (report["original_portfolio_return"] * 100
				if report.get("original_portfolio_return") is not None else None),
			"original_alpha": (report["original_alpha"]
				if report.get("original_alpha") is not None else None),
			"original_portfolio_nav": report.get("original_portfolio_nav"),
			"original_holdings_count": report.get("original_holdings_count"),
		} if coordinated else {}),
		**({
			"baseline_date": report.get("baseline_date"),
			"removal_event_id": report.get("removal_event_id"),
			"period_label": report.get("period_label"),
		} if period == "verified-forward" else {}),
		**({
			"hypothetical": report.get("hypothetical", False),
			"excluded_symbols": report.get("excluded_symbols", []),
			"reconstruction_method": report.get("reconstruction_method"),
			"initial_valid_holdings_count": report.get("initial_valid_holdings_count"),
			"period_label": report.get("period_label"),
		} if period in {"reconstructed-inception", "reconstructed-1m"} else {}),
		**({"forward_performance": _build_performance_summary("US", "verified-forward"),
		    "reconstructed_inception": _build_performance_summary("US", "reconstructed-inception")}
		   if coordinated and market == "US" and period == "since-inception" else {}),
	}


@router.get("/performance")
def performance(market: Optional[str] = None, period: str = "since-inception"):
	period = period.lower()
	if market:
		return _build_performance_summary(market, period)
	return {
		"india": _build_performance_summary("IN", period),
		"usa": _build_performance_summary("US", period),
	}


@router.get("/performance-report", response_model=AlphaPerformanceReportResponse)
def alpha_performance_report(
	market: str = Query(..., description="Market code: IN or US"),
	period: str = Query(
		...,
		description="Period: 1m, 3m, 6m, 1y, since-inception, fy2025-26, verified-forward, reconstructed-inception, or reconstructed-1m (last three US only)",
	),
):
	return _public_performance_report(market.upper(), period.lower())

@router.get("/performance-periods", response_model=List[AlphaPerformanceReportResponse])
def alpha_performance_periods(market: Literal["IN", "US"]):
    """One read for all dashboard periods; keep actual and reconstructed separate."""
    periods = ["1m", "6m", "1y", "since-inception"]
    if market == "US":
        periods.extend(["reconstructed-1m", "reconstructed-inception", "verified-forward"])
    if coordinated_automation():
        return get_verified_reports(market, periods)
    return [_public_performance_report(market, period) for period in periods]
