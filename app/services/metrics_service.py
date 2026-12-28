"""
Metrics Service for POFIT.

This service converts normalized financial statements into
investment metrics that are later consumed by the POFIT scoring engine.

Responsibilities
----------------
- Growth Metrics
- Quality Metrics
- Financial Strength Metrics
- Valuation Metrics

This service NEVER talks directly to Yahoo Finance.

It only consumes normalized models returned by the Financial History
and Financials services.
"""

from app.models.financial_history import FinancialHistoryResponse
from app.models.financials import FinancialsResponse
from app.models.metrics import (
    FinancialStrengthMetrics,
    GrowthMetrics,
    MetricsResponse,
    QualityMetrics,
    ValuationMetrics,
)
from app.repositories.stock_data_repository import StockDataRepository
from app.repositories.stock_repository import StockRepository
from app.services.valuation_benchmark_service import ValuationBenchmarkService
from app.services.score_integrity import EQUITY_BASIS, exact_equity_growth

from app.utils.math_utils import (
    average,
    calculate_cagr,
    safe_divide,
    trend_direction,
)


class MetricsService:
    """
    Generates normalized investment metrics
    from company financial statements.
    """

    @staticmethod
    def build_metrics(
        history: FinancialHistoryResponse,
        financials: FinancialsResponse,
    ) -> MetricsResponse:
        """
        Build all investment metrics.

        Parameters
        ----------
        history
            Historical financial statements.

        financials
            Latest financial snapshot.

        Returns
        -------
        MetricsResponse
        """

        growth = MetricsService._build_growth(history)

        quality = MetricsService._build_quality(
            history,
            financials,
        )

        financial_strength = MetricsService._build_financial_strength(
            history,
            financials,
        )

        valuation = MetricsService._build_valuation(
            financials,
        )

        return MetricsResponse(
            symbol=history.symbol,
            growth=growth,
            quality=quality,
            financial_strength=financial_strength,
            valuation=valuation,
                )

    @staticmethod
    def _build_growth(
        history: FinancialHistoryResponse,
    ) -> GrowthMetrics:
        """
        Calculate growth metrics from historical financial statements.
        """

        # A missing fiscal year must not silently turn a two-year return into
        # a one-year CAGR. Match exact year endpoints, independent of ordering.
        by_year = {}
        for item in history.annual:
            # A duplicate year is ambiguous, rather than a basis for picking
            # an arbitrary fiscal-period value.
            by_year[item.year] = None if item.year in by_year else item
        if len(by_year) < 2:
            return GrowthMetrics()
        latest_year = max(by_year)
        if by_year[latest_year] is None:
            return GrowthMetrics()

        def cagr(field: str, years: int):
            previous = by_year.get(latest_year - years)
            if previous is None:
                return None
            return calculate_cagr(
                getattr(previous, field), getattr(by_year[latest_year], field), years
            )

        return GrowthMetrics(
            revenue_cagr_1y=cagr("revenue", 1),
            revenue_cagr_3y=cagr("revenue", 3),
            revenue_cagr_5y=cagr("revenue", 5),
            eps_cagr_3y=cagr("eps", 3),
            free_cash_flow_cagr_3y=cagr("free_cash_flow", 3),
        )

    @staticmethod
    def _build_quality(
        history: FinancialHistoryResponse,
        financials: FinancialsResponse,
    ) -> QualityMetrics:
        """
        Calculate quality metrics.
        """

        annual = sorted(history.annual, key=lambda item: item.year, reverse=True)

        roe = financials.return_on_equity

        margins = []
        revenues = []
        earnings = []

        for item in annual:

            if item.revenue is not None:
                revenues.append(item.revenue)

            if item.net_income is not None:
                earnings.append(item.net_income)

            if (
                item.revenue is not None
                and item.net_income is not None
                and item.revenue != 0
            ):
                margins.append(
                    (item.net_income / item.revenue) * 100
                )

        earnings_stability = None
        revenue_stability = None

        if len(earnings) >= 2:
            increasing = sum(
                1
                for i in range(len(earnings) - 1)
                if earnings[i] >= earnings[i + 1]
            )

            earnings_stability = round(
                (increasing / (len(earnings) - 1)) * 100,
                2,
            )

        if len(revenues) >= 2:
            increasing = sum(
                1
                for i in range(len(revenues) - 1)
                if revenues[i] >= revenues[i + 1]
            )

            revenue_stability = round(
                (increasing / (len(revenues) - 1)) * 100,
                2,
            )

        return QualityMetrics(
            average_roe=roe,
            average_profit_margin=average(margins),
            earnings_stability=earnings_stability,
            revenue_stability=revenue_stability,
        )

    @staticmethod
    def _build_financial_strength(
        history: FinancialHistoryResponse,
        financials: FinancialsResponse,
    ) -> FinancialStrengthMetrics:
        """
        Calculate financial strength metrics.
        """

        annual = sorted(history.annual, key=lambda item: item.year, reverse=True)

        latest = annual[0] if annual else None
        oldest = annual[-1] if annual else None

        cash_to_debt = safe_divide(
            financials.cash,
            financials.total_debt,
        )

        debt_trend = None

        if (
            latest
            and oldest
            and latest.total_debt is not None
            and oldest.total_debt is not None
        ):
            debt_trend = trend_direction(
                oldest.total_debt,
                latest.total_debt,
            )

        equity_growth_3y = exact_equity_growth(history.model_dump())

        return FinancialStrengthMetrics(
            cash_to_debt=cash_to_debt,
            debt_trend=debt_trend,
            equity_growth_3y=equity_growth_3y,
            equity_growth_basis=EQUITY_BASIS,
            current_ratio=financials.current_ratio,
        )
    @staticmethod
    def _build_valuation(
        financials: FinancialsResponse,
    ) -> ValuationMetrics:
        """
        Calculate valuation metrics.

        This method preserves the existing trailing PE signal and
        computes a non-mandatory relative PE benchmark when enough peers exist.
        The existing valuation score logic remains unchanged.
        """

        benchmark_service = ValuationBenchmarkService(
            StockRepository(),
            StockDataRepository(),
        )

        relative_pe = benchmark_service.build_relative_pe(
            symbol=financials.symbol,
            company_pe=financials.trailing_pe,
        )

        return ValuationMetrics(
            pe=financials.trailing_pe,
            relative_pe=relative_pe,
            peg=financials.peg_ratio,
            price_to_book=financials.price_to_book,
        )