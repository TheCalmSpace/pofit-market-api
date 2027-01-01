from datetime import date
from typing import List, Optional

from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str
    version: str


class ErrorResponse(BaseModel):
	detail: str


class AlphaPerformanceReportResponse(BaseModel):
	market: str
	period: str
	status: str
	benchmark: Optional[str] = None
	benchmark_status: Optional[str] = None
	benchmark_only: Optional[bool] = None
	portfolio_return: Optional[float] = None
	benchmark_return: Optional[float] = None
	excess_return: Optional[float] = None
	alpha: Optional[float] = None
	as_of: str
	holdings_count: int
	reason: Optional[str] = None
	date_start: Optional[str] = None
	date_end: Optional[str] = None
	verified_cumulative: Optional[bool] = None
	baseline_date: Optional[str] = None
	removal_event_id: Optional[int] = None
	period_label: Optional[str] = None
	hypothetical: Optional[bool] = None
	excluded_symbols: Optional[List[str]] = None
	reconstruction_method: Optional[str] = None
	initial_valid_holdings_count: Optional[int] = None
	daily_complete: Optional[bool] = None
	omitted_special_sessions: Optional[List[str]] = None
	price_basis: Optional[str] = None
	coverage_warning: Optional[str] = None
	portfolio_nav: Optional[float] = None
	benchmark_nav: Optional[float] = None
	original_portfolio_return: Optional[float] = None
	original_alpha: Optional[float] = None
	original_portfolio_nav: Optional[float] = None
	original_holdings_count: Optional[int] = None


class AlphaPerformanceSummaryResponse(BaseModel):
	"""Payload consumed by the Alpha page performance tiles.

	`portfolio_return`, `benchmark_return`, and `alpha` are percentages
	(0-100 scale) because the frontend renders them with a `%` suffix and
	does not rescale. `alpha` is always `portfolio_return - benchmark_return`
	and is None whenever `benchmark_return` is None.

	`excess_return` is the same value as a fraction (0-1 scale) for API
	consistency with `/alpha/performance-report`.

	The raw stored NAV values are returned alongside so the client can show
	the series without a second request.
	"""

	market: str
	period: str
	status: str
	portfolio_return: Optional[float] = None
	benchmark_return: Optional[float] = None
	alpha: Optional[float] = None
	excess_return: Optional[float] = None
	portfolio_nav: Optional[float] = None
	benchmark_nav: Optional[float] = None
	as_of: Optional[str] = None
	date: Optional[str] = None
	holdings_count: int = 0
	benchmark: Optional[str] = None
	benchmark_status: Optional[str] = None
	benchmark_only: Optional[bool] = None
	reason: Optional[str] = None


class QuoteResponse(BaseModel):
    symbol: str
    company_name: str

    current_price: float

    currency: Optional[str] = None
    exchange: Optional[str] = None

    market_cap: Optional[int] = None

    previous_close: Optional[float] = None
    market_timestamp: Optional[str] = None

    # 3-month average daily traded volume (shares)
    average_volume_90d: Optional[int] = None


class SearchResult(BaseModel):
    symbol: str
    name: str
    exchange: Optional[str] = None
    quote_type: Optional[str] = None
    currency: Optional[str] = None


class SearchResponse(BaseModel):
    query: str
    results: List[SearchResult]


class HistoricalPrice(BaseModel):
    date: date
    open: Optional[float] = None
    high: Optional[float] = None
    low: Optional[float] = None
    close: Optional[float] = None
    adj_close: Optional[float] = None
    volume: Optional[int] = None


class HistoricalResponse(BaseModel):
    data_status: str = "available"
    unavailable_reason: Optional[str] = None
    symbol: str
    period: str
    interval: str
    prices: List[HistoricalPrice]
