import math
import time
from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Set

import yfinance as yf
from curl_cffi.requests import Session

from app.services.yahoo_run_scope import bounded_yahoo_run
from app.services.egress_errors import EgressLimitError
from app.utils.market_timestamp import parse_market_timestamp
from app.models import (
    FinancialHistoryAnnualItem,
    FinancialHistoryResponse,
    FinancialsResponse,
    HistoricalPrice,
    HistoricalResponse,
    QuoteResponse,
    SearchResponse,
    SearchResult,
)


class MarketDataError(Exception):
    """Base exception for market data service failures."""


class SymbolNotFoundError(MarketDataError):
    def __init__(self, symbol: str) -> None:
        super().__init__(f"Symbol '{symbol}' was not found.")


class InvalidMarketDataRequestError(MarketDataError):
    pass


class MarketDataUnavailableError(MarketDataError):
    pass


class YahooCircuitBreaker:
    """Simple circuit breaker for Yahoo provider failures."""
    def __init__(self, failure_threshold: int = 5, cooldown_seconds: float = 60.0):
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self._failures = 0
        self._opened_at = 0.0

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.failure_threshold:
            self._opened_at = time.time()

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = 0.0

    def is_open(self) -> bool:
        if self._failures < self.failure_threshold:
            return False
        if time.time() - self._opened_at >= self.cooldown_seconds:
            # Half-open: allow one probe
            return False
        return True


class YahooService:
    _circuit_breaker = YahooCircuitBreaker()
    _MAX_TRANSIENT_RETRIES = 4
    _RETRY_DELAY_SECONDS = 1.0
    _VALID_PERIODS = {
        "1d",
        "5d",
        "1mo",
        "3mo",
        "6mo",
        "1y",
        "2y",
        "5y",
        "10y",
        "ytd",
        "max",
    }
    _VALID_INTERVALS = {
        "1m",
        "2m",
        "5m",
        "15m",
        "30m",
        "60m",
        "90m",
        "1h",
        "1d",
        "5d",
        "1wk",
        "1mo",
        "3mo",
    }
    _REVENUE_ROWS = ("Total Revenue", "TotalRevenue", "Revenue", "Revenues")
    _GROSS_PROFIT_ROWS = ("Gross Profit", "GrossProfit")
    _EBITDA_ROWS = ("EBITDA", "Normalized EBITDA")
    _OPERATING_INCOME_ROWS = ("Operating Income", "OperatingIncome")
    _NET_INCOME_ROWS = ("Net Income", "Net Income Common Stockholders", "NetIncome")
    _OPERATING_CASH_FLOW_ROWS = (
        "Operating Cash Flow",
        "Total Cash From Operating Activities",
        "Cash Flow From Continuing Operating Activities",
    )
    _FREE_CASH_FLOW_ROWS = ("Free Cash Flow", "FreeCashFlow")
    _CAPITAL_EXPENDITURE_ROWS = (
        "Capital Expenditure",
        "Capital Expenditures",
        "CapitalExpenditure",
    )
    _CASH_ROWS = (
        "Cash And Cash Equivalents",
        "Cash Cash Equivalents And Short Term Investments",
        "Cash And Short Term Investments",
    )
    _TOTAL_DEBT_ROWS = ("Total Debt", "TotalDebt")
    _TOTAL_ASSETS_ROWS = ("Total Assets", "TotalAssets")
    _TOTAL_LIABILITIES_ROWS = (
        "Total Liabilities Net Minority Interest",
        "Total Liab",
        "Total Liabilities",
    )
    _SHAREHOLDERS_EQUITY_ROWS = (
        "Stockholders Equity",
        "Total Equity Gross Minority Interest",
        "Total Stockholder Equity",
    )
    _EPS_ROWS = ("Diluted EPS", "DilutedEPS", "Diluted Earnings Per Share",
                 "Basic EPS", "BasicEPS", "Basic Earnings Per Share")

    def __init__(self, session: Optional[Session] = None, historical_session: Optional[Session] = None) -> None:
        # `session` is used for all yf.Ticker calls (quote, financials, history).
        # `historical_session` is kept for backward compatibility; if `session` is
        # provided it takes precedence for historical prices as well.
        self._session = session
        self._historical_session = historical_session or session

    @bounded_yahoo_run
    def get_stock_snapshot(self, symbol: str):
        """Reuse one provider ticker for one full acquisition; never cache across stocks."""
        normalized = self._normalize_symbol(symbol)
        ticker = yf.Ticker(normalized, session=self._session)
        return (
            self.get_quote(normalized, _ticker=ticker),
            self.get_financials(normalized, _ticker=ticker),
            self.get_financial_history(normalized, _ticker=ticker),
        )

    @bounded_yahoo_run
    def get_quote(self, symbol: str, *, _ticker: Any = None) -> QuoteResponse:
        normalized_symbol = self._normalize_symbol(symbol)
        ticker = _ticker if _ticker is not None else yf.Ticker(normalized_symbol, session=self._session)

        info = self._get_info(ticker=ticker, symbol=normalized_symbol)
        # Fast-info properties can trigger extra history requests. Fetch only
        # fields absent from the quote we already acquired.
        fast_keys = []
        for keys, existing in (
            (("last_price", "lastPrice"), self._first_number(info.get("currentPrice"), info.get("regularMarketPrice"))),
            (("currency",), self._first_string(info.get("currency"))),
            (("exchange",), self._first_string(info.get("exchange"), info.get("fullExchangeName"))),
            (("market_cap",), self._first_int(info.get("marketCap"))),
            (("previous_close",), self._first_number(info.get("previousClose"), info.get("regularMarketPreviousClose"))),
            (("average_volume",), self._first_int(info.get("averageDailyVolume3Month"), info.get("averageVolume"))),
        ):
            if existing is None:
                fast_keys.extend(keys)
        fast_info = self._get_fast_info(ticker=ticker, keys=fast_keys)

        current_price = self._first_number(
            info.get("currentPrice"),
            info.get("regularMarketPrice"),
            fast_info.get("last_price"),
            fast_info.get("lastPrice"),
        )

        if current_price is None:
            raise SymbolNotFoundError(normalized_symbol)

        return QuoteResponse(
    symbol=normalized_symbol,
    market_timestamp=self._market_timestamp_for_quote(info, current_price),
    company_name=(
        self._first_string(
            info.get("longName"),
            info.get("shortName"),
            info.get("displayName"),
            normalized_symbol,
        )
        or normalized_symbol
    ),
    current_price=current_price,
    currency=self._first_string(
        info.get("currency"),
        fast_info.get("currency"),
    ),
    exchange=self._first_string(
        info.get("exchange"),
        info.get("fullExchangeName"),
        fast_info.get("exchange"),
    ),
    market_cap=self._first_int(
        info.get("marketCap"),
        fast_info.get("market_cap"),
    ),
    previous_close=self._first_number(
        info.get("previousClose"),
        info.get("regularMarketPreviousClose"),
        fast_info.get("previous_close"),
    ),
    average_volume_90d=self._first_int(
        info.get("averageDailyVolume3Month"),
        info.get("averageVolume"),
        fast_info.get("average_volume"),
    ),
      )

    @classmethod
    def _market_timestamp_for_quote(cls, info: Dict[str, Any], current_price: float) -> Optional[str]:
        """Use a provider timestamp only when it belongs to the selected price."""
        regular_price = cls._first_number(info.get("regularMarketPrice"))
        if regular_price is None or not math.isclose(current_price, regular_price, rel_tol=1e-9):
            return None
        timestamp = parse_market_timestamp(info.get("regularMarketTime"))
        return timestamp.isoformat() if timestamp else None

    @bounded_yahoo_run
    def search_symbols(self, query: str, max_results: int = 8) -> SearchResponse:
        clean_query = query.strip()
        if not clean_query:
            raise InvalidMarketDataRequestError("Search query cannot be empty.")
        if max_results < 1:
            raise InvalidMarketDataRequestError("max_results must be greater than zero.")

        try:
            search_result = yf.Search(
                clean_query,
                max_results=max_results,
                news_count=0,
                lists_count=0,
                include_research=False,
                include_cultural_assets=False,
            )
        except Exception as exc:
            if isinstance(exc, EgressLimitError):
                raise
            raise MarketDataUnavailableError("Unable to search Yahoo Finance right now.") from exc

        results: List[SearchResult] = []
        for item in search_result.quotes:
            if not isinstance(item, dict):
                continue

            result_symbol = self._first_string(item.get("symbol"))
            if result_symbol is None:
                continue

            results.append(
                SearchResult(
                    symbol=result_symbol,
                    name=self._first_string(
                        item.get("longname"),
                        item.get("shortname"),
                        item.get("name"),
                        result_symbol,
                    )
                    or result_symbol,
                    exchange=self._first_string(item.get("exchange")),
                    quote_type=self._first_string(item.get("quoteType")),
                    currency=self._first_string(item.get("currency")),
                )
            )

        return SearchResponse(query=clean_query, results=results)

    @bounded_yahoo_run
    def get_historical_prices(
        self,
        symbol: str,
        period: str = "1mo",
        interval: str = "1d",
    ) -> HistoricalResponse:
        normalized_symbol = self._normalize_symbol(symbol)
        normalized_period = self._normalize_period(period)
        normalized_interval = self._normalize_interval(interval)

        ticker = yf.Ticker(normalized_symbol, session=self._session)

        try:
            history = self._with_transient_retries(
                lambda: ticker.history(
                    period=normalized_period,
                    interval=normalized_interval,
                    auto_adjust=False,
                )
            )
        except Exception as exc:
            if isinstance(exc, EgressLimitError):
                raise
            if self._looks_like_missing_symbol_error(exc):
                raise SymbolNotFoundError(normalized_symbol) from exc
            raise MarketDataUnavailableError(
                f"Unable to fetch historical data for '{normalized_symbol}'."
            ) from exc

        if history is None or history.empty:
            # A known symbol can legitimately have no data for a requested
            # period.  This is a dataset gap, not proof that the symbol does
            # not exist, so callers can render their remaining sections.
            return HistoricalResponse(
                symbol=normalized_symbol,
                period=normalized_period,
                interval=normalized_interval,
                prices=[],
                data_status="unavailable",
                unavailable_reason="Price history unavailable for the requested period.",
            )

        prices: List[HistoricalPrice] = []
        for index, row in history.iterrows():
            prices.append(
                HistoricalPrice(
                    date=self._to_date(index),
                    open=self._to_float(row.get("Open")),
                    high=self._to_float(row.get("High")),
                    low=self._to_float(row.get("Low")),
                    close=self._to_float(row.get("Close")),
                    adj_close=self._to_float(row.get("Adj Close")),
                    volume=self._to_int(row.get("Volume")),
                )
            )

        return HistoricalResponse(
            symbol=normalized_symbol,
            period=normalized_period,
            interval=normalized_interval,
            prices=prices,
        )

    @bounded_yahoo_run
    def get_financials(self, symbol: str, *, _ticker: Any = None) -> FinancialsResponse:
        normalized_symbol = self._normalize_symbol(symbol)
        ticker = _ticker if _ticker is not None else yf.Ticker(normalized_symbol, session=self._session)

        info = self._get_info(
    ticker=ticker,
    symbol=normalized_symbol,
)
        if self._is_invalid_symbol_info(info):
            raise SymbolNotFoundError(normalized_symbol)

        fast_keys = []
        if self._first_string(info.get("currency"), info.get("financialCurrency")) is None:
            fast_keys.append("currency")
        if self._first_int(info.get("marketCap")) is None:
            fast_keys.append("market_cap")
        fast_info = self._get_fast_info(ticker=ticker, keys=fast_keys)
        # An empty statement is an expected coverage gap. A fetch exception is
        # an upstream failure and must remain visible as such.
        income_statement = self._get_statement(
            ticker=ticker,
            attribute_name="financials",
            symbol=normalized_symbol,
            raise_on_error=True,
        )
        cash_flow = self._get_statement(
            ticker=ticker,
            attribute_name="cashflow",
            symbol=normalized_symbol,
            raise_on_error=True,
        )
        balance_sheet = self._get_statement(
            ticker=ticker,
            attribute_name="balance_sheet",
            symbol=normalized_symbol,
            raise_on_error=True,
        )

        financials = FinancialsResponse(
            symbol=normalized_symbol,
            company_name=self._first_string(
                info.get("longName"),
                info.get("shortName"),
                info.get("displayName"),
            ),
            sector=self._first_string(
            info.get("sector"),
            info.get("industry"),
            ),
            industry=self._first_string(
            info.get("industry"),
            ),
            country=self._first_string(info.get("country")),
            currency=self._first_string(
                info.get("currency"),
                info.get("financialCurrency"),
                fast_info.get("currency"),
            ),
            market_cap=self._first_int(info.get("marketCap"), fast_info.get("market_cap")),
            enterprise_value=self._first_int(info.get("enterpriseValue")),
            shares_outstanding=self._first_int(
                info.get("sharesOutstanding"),
                info.get("impliedSharesOutstanding"),
            ),
            employees=self._first_int(info.get("fullTimeEmployees")),
            revenue_ttm=self._first_number(
                info.get("totalRevenue"),
                self._get_statement_value(income_statement, *self._REVENUE_ROWS),
            ),
            gross_profit=self._first_number(
                info.get("grossProfits"),
                self._get_statement_value(income_statement, *self._GROSS_PROFIT_ROWS),
            ),
            ebitda=self._first_number(
                info.get("ebitda"),
                self._get_statement_value(income_statement, *self._EBITDA_ROWS),
            ),
            operating_income=self._first_number(
                self._get_statement_value(income_statement, *self._OPERATING_INCOME_ROWS)
            ),
            net_income=self._first_number(
                info.get("netIncomeToCommon"),
                self._get_statement_value(income_statement, *self._NET_INCOME_ROWS),
            ),
            operating_cash_flow=self._first_number(
                info.get("operatingCashflow"),
                self._get_statement_value(cash_flow, *self._OPERATING_CASH_FLOW_ROWS),
            ),
            free_cash_flow=self._first_number(
                info.get("freeCashflow"),
                self._get_statement_value(cash_flow, *self._FREE_CASH_FLOW_ROWS),
            ),
            capital_expenditure=self._first_number(
                info.get("capitalExpenditures"),
                self._get_statement_value(cash_flow, *self._CAPITAL_EXPENDITURE_ROWS),
            ),
            cash=self._first_number(
                info.get("totalCash"),
                self._get_statement_value(balance_sheet, *self._CASH_ROWS),
            ),
            total_debt=self._first_number(
                info.get("totalDebt"),
                self._get_statement_value(balance_sheet, *self._TOTAL_DEBT_ROWS),
            ),
            total_assets=self._first_number(
                self._get_statement_value(balance_sheet, *self._TOTAL_ASSETS_ROWS)
            ),
            total_liabilities=self._first_number(
                self._get_statement_value(balance_sheet, *self._TOTAL_LIABILITIES_ROWS)
            ),
            total_equity=self._first_number(
                self._get_statement_value(balance_sheet, *self._SHAREHOLDERS_EQUITY_ROWS)
            ),
            book_value_per_share=self._first_number(info.get("bookValue")),
            eps=self._first_number(info.get("trailingEps"), info.get("forwardEps")),
            trailing_pe=self._first_number(info.get("trailingPE")),
            forward_pe=self._first_number(info.get("forwardPE")),
            peg_ratio=self._first_number(info.get("pegRatio"), info.get("trailingPegRatio")),
            price_to_book=self._first_number(info.get("priceToBook")),
            return_on_equity=self._first_number(info.get("returnOnEquity")),
            return_on_assets=self._first_number(info.get("returnOnAssets")),
            current_ratio=self._first_number(info.get("currentRatio")),
            quick_ratio=self._first_number(info.get("quickRatio")),
            debt_to_equity=self._first_number(info.get("debtToEquity")),
            profit_margin=self._first_number(info.get("profitMargins")),
            operating_margin=self._first_number(info.get("operatingMargins")),
            dividend_yield=self._first_number(info.get("dividendYield")),
        )

        financial_values = (
            financials.revenue_ttm,
            financials.net_income,
            financials.total_equity,
            financials.total_assets,
            financials.operating_cash_flow,
        )
        if not any(value is not None for value in financial_values):
            return financials.model_copy(
                update={
                    "data_status": "unavailable",
                    "unavailable_reason": "Financial data unavailable for this stock.",
                }
            )

        if any(value is None for value in financial_values):
            return financials.model_copy(
                update={
                    "data_status": "partial",
                    "unavailable_reason": "Some financial data is unavailable for this stock.",
                }
            )

        return financials

    @bounded_yahoo_run
    def get_financial_history(self, symbol: str, *, _ticker: Any = None) -> FinancialHistoryResponse:
        normalized_symbol = self._normalize_symbol(symbol)
        ticker = _ticker if _ticker is not None else yf.Ticker(normalized_symbol, session=self._session)

        info = self._get_info(ticker=ticker, symbol=normalized_symbol)
        if self._is_invalid_symbol_info(info):
            raise SymbolNotFoundError(normalized_symbol)

        fast_keys = ["currency"] if self._first_string(info.get("currency"), info.get("financialCurrency")) is None else []
        fast_info = self._get_fast_info(ticker=ticker, keys=fast_keys)
        income_statement = self._get_statement(
            ticker=ticker,
            attribute_name="financials",
            symbol=normalized_symbol,
            raise_on_error=True,
        )
        cash_flow = self._get_statement(
            ticker=ticker,
            attribute_name="cashflow",
            symbol=normalized_symbol,
            raise_on_error=True,
        )
        balance_sheet = self._get_statement(
            ticker=ticker,
            attribute_name="balance_sheet",
            symbol=normalized_symbol,
            raise_on_error=True,
        )

        annual_items: List[FinancialHistoryAnnualItem] = []
        for year in self._get_statement_years(income_statement, cash_flow, balance_sheet):
            annual_items.append(
                FinancialHistoryAnnualItem(
                    year=year,
                    revenue=self._get_annual_revenue(income_statement, year),
                    gross_profit=self._get_statement_value_by_year(
                        income_statement,
                        year,
                        *self._GROSS_PROFIT_ROWS,
                    ),
                    operating_income=self._get_statement_value_by_year(
                        income_statement,
                        year,
                        *self._OPERATING_INCOME_ROWS,
                    ),
                    net_income=self._get_statement_value_by_year(
                        income_statement,
                        year,
                        *self._NET_INCOME_ROWS,
                    ),
                    operating_cash_flow=self._get_statement_value_by_year(
                        cash_flow,
                        year,
                        *self._OPERATING_CASH_FLOW_ROWS,
                    ),
                    free_cash_flow=self._get_annual_fcf(cash_flow, year),
                    capital_expenditure=self._get_statement_value_by_year(
                        cash_flow,
                        year,
                        *self._CAPITAL_EXPENDITURE_ROWS,
                    ),
                    cash=self._get_statement_value_by_year(
                        balance_sheet,
                        year,
                        *self._CASH_ROWS,
                    ),
                    total_debt=self._get_statement_value_by_year(
                        balance_sheet,
                        year,
                        *self._TOTAL_DEBT_ROWS,
                    ),
                    total_assets=self._get_statement_value_by_year(
                        balance_sheet,
                        year,
                        *self._TOTAL_ASSETS_ROWS,
                    ),
                    total_liabilities=self._get_statement_value_by_year(
                        balance_sheet,
                        year,
                        *self._TOTAL_LIABILITIES_ROWS,
                    ),
                    shareholders_equity=self._get_statement_value_by_year(
                        balance_sheet,
                        year,
                        *self._SHAREHOLDERS_EQUITY_ROWS,
                    ),
                    eps=self._get_annual_eps(income_statement, year),
                )
            )

        history_response = FinancialHistoryResponse(
            symbol=normalized_symbol,
            currency=self._first_string(
                info.get("currency"),
                info.get("financialCurrency"),
                fast_info.get("currency"),
            ),
            annual=annual_items,
        )

        if not annual_items:
            return history_response.model_copy(
                update={
                    "data_status": "unavailable",
                    "unavailable_reason": "Historical financial data unavailable for this stock.",
                }
            )

        return history_response

    def _get_info(self, ticker: Any, symbol: str) -> Dict[str, Any]:
        if self._circuit_breaker.is_open():
            raise MarketDataUnavailableError("Yahoo provider circuit breaker is open.")
        try:
            info = self._with_transient_retries(lambda: ticker.info)
            print("=" * 80)
            print("SYMBOL:", symbol)
            print("SECTOR:", info.get("sector"))
            print("INDUSTRY:", info.get("industry"))
            print("KEYS:", list(info.keys())[:30])
            print("=" * 80)
        except Exception as exc:
            # Preserve EgressLimitError distinctly (do not mask as MarketDataUnavailableError)
            if isinstance(exc, EgressLimitError):
                raise

            self._circuit_breaker.record_failure()

            if self._looks_like_missing_symbol_error(exc):
                raise SymbolNotFoundError(symbol) from exc

            print("=" * 80)
            print(f"ERROR FETCHING SYMBOL: {symbol}")
            print("=" * 80)

            raise MarketDataUnavailableError(
                f"Unable to fetch quote data for '{symbol}'."
            ) from exc

        if not isinstance(info, dict):
            return {}

        self._circuit_breaker.record_success()
        return info

    def _get_statement(
        self,
        ticker: Any,
        attribute_name: str,
        symbol: Optional[str] = None,
        raise_on_error: bool = False,
    ) -> Any:
        try:
            return self._with_transient_retries(
                lambda: getattr(ticker, attribute_name)
            )
        except Exception as exc:
            if isinstance(exc, EgressLimitError):
                raise
            if raise_on_error:
                statement_name = attribute_name.replace("_", " ")
                if symbol is None:
                    raise MarketDataUnavailableError(
                        f"Unable to fetch Yahoo Finance {statement_name}."
                    ) from exc
                raise MarketDataUnavailableError(
                    f"Unable to fetch Yahoo Finance {statement_name} for '{symbol}'."
                ) from exc

            return None

    def _get_statement_value(self, statement: Any, *row_names: str) -> Optional[float]:
        return self._get_statement_value_for_columns(
            statement=statement,
            columns=self._get_statement_columns(statement),
            row_names=row_names,
        )

    def _get_statement_value_by_year(
        self,
        statement: Any,
        year: int,
        *row_names: str,
    ) -> Optional[float]:
        columns = [
            column
            for column in self._get_statement_columns(statement)
            if self._column_to_year(column) == year
        ]
        return self._get_statement_value_for_columns(
            statement=statement,
            columns=columns,
            row_names=row_names,
        )

    def _annual_component_pair(self, statement: Any, year: int,
                               first_rows: Sequence[str], second_rows: Sequence[str]):
        """Only combine reported components from the same fiscal-period column."""
        columns = self._get_statement_columns(statement)
        for column in columns:
            if self._column_to_year(column) != year:
                continue
            # A duplicate date cannot identify a unique reporting period.
            if columns.count(column) != 1:
                continue
            first = self._get_statement_value_for_columns(statement, [column], first_rows)
            second = self._get_statement_value_for_columns(statement, [column], second_rows)
            if first is not None and second is not None:
                yield first, second

    def _get_annual_revenue(self, statement: Any, year: int) -> Optional[float]:
        reported = self._get_statement_value_by_year(statement, year, *self._REVENUE_ROWS)
        if reported is not None:
            return reported
        # Gross profit = revenue minus cost of revenue. Do not use operating
        # revenue or the current TTM figure for a historical fiscal period.
        for gross, cost in self._annual_component_pair(
            statement, year, self._GROSS_PROFIT_ROWS, ("Cost Of Revenue",)
        ):
            revenue = gross + cost
            if cost >= 0 and revenue >= 0 and math.isfinite(revenue):
                return revenue
        return None

    def _get_annual_eps(self, statement: Any, year: int) -> Optional[float]:
        reported = self._get_statement_value_by_year(statement, year, *self._EPS_ROWS)
        if reported is not None:
            return reported
        # Use the corresponding reported common-share earnings and weighted
        # average share count only. Generic net income, current shares and
        # forward EPS are not interchangeable with these fiscal-period inputs.
        pairs = (
            (("Diluted NI Availto Com Stockholders", "Diluted NI Available To Common Stockholders"),
             ("Diluted Average Shares",)),
            (("Basic NI Availto Com Stockholders", "Basic NI Available To Common Stockholders",
              "Net Income Common Stockholders", "Net Income Available To Common Stockholders"),
             ("Basic Average Shares",)),
        )
        for income_rows, share_rows in pairs:
            for income, shares in self._annual_component_pair(statement, year, income_rows, share_rows):
                if shares > 0 and math.isfinite(income / shares):
                    return income / shares
        return None

    def _get_annual_fcf(self, statement: Any, year: int) -> Optional[float]:
        reported = self._get_statement_value_by_year(statement, year, *self._FREE_CASH_FLOW_ROWS)
        if reported is not None:
            return reported
        # Capex on Yahoo cash-flow statements is a signed cash outflow.
        for operating, capex in self._annual_component_pair(
            statement, year, self._OPERATING_CASH_FLOW_ROWS, self._CAPITAL_EXPENDITURE_ROWS
        ):
            if capex <= 0 and math.isfinite(operating + capex):
                return operating + capex
        return None

    def _get_statement_value_for_columns(
        self,
        statement: Any,
        columns: List[Any],
        row_names: Sequence[str],
    ) -> Optional[float]:
        if statement is None or getattr(statement, "empty", True):
            return None

        for row_name in row_names:
            resolved = self._resolve_statement_row(statement, row_name)
            if resolved is None:
                continue

            for column in columns:
                try:
                    raw_value = statement.loc[resolved, column]
                except Exception:
                    continue

                value = self._first_number(*self._series_to_values(raw_value))
                if value is not None:
                    return value

        return None

    def _with_transient_retries(self, operation: Any) -> Any:
        for attempt in range(self._MAX_TRANSIENT_RETRIES + 1):
            try:
                return operation()
            except Exception as exc:
                if (
                    isinstance(exc, EgressLimitError)
                    or attempt >= self._MAX_TRANSIENT_RETRIES
                    or not self._is_transient_provider_error(exc)
                ):
                    raise
                time.sleep(self._RETRY_DELAY_SECONDS * (attempt + 1))

        raise RuntimeError("Retry operation did not return")

    @staticmethod
    def _is_transient_provider_error(exc: Exception) -> bool:
        message = str(exc).lower()
        markers = (
            "timeout",
            "timed out",
            "connection",
            "temporarily unavailable",
            "rate limit",
            "too many requests",
            "429",
            "502",
            "503",
            "504",
            "reset by peer",
            "getaddrinfo failed",
            "temporary failure in name resolution",
            "temporary dns",
            "name or service not known",
            "nodename nor servname",
            "connection reset",
            "connect failed",
            "server disconnected",
            "remote protocol",
            "protocol error",
            "disconnected",
        )
        return any(marker in message for marker in markers)

    def _get_statement_years(self, *statements: Any) -> List[int]:
        years: Set[int] = set()

        for statement in statements:
            for column in self._get_statement_columns(statement):
                year = self._column_to_year(column)
                if year is not None:
                    years.add(year)

        return sorted(years, reverse=True)

    @staticmethod
    def _get_statement_columns(statement: Any) -> List[Any]:
        if statement is None or getattr(statement, "empty", True):
            return []

        try:
            return list(statement.columns)
        except Exception:
            return []

    @staticmethod
    def _resolve_statement_row(statement: Any, row_name: str) -> Optional[str]:
        """Prefer the exact row; accept a unique spelling/spacing variant."""
        def normalized(value: str) -> str:
            return "".join(char for char in value.casefold() if char.isalnum())

        try:
            rows = list(statement.index)
            if rows.count(row_name) == 1:
                return row_name
            if rows.count(row_name) > 1:
                return None
            matches = [
                row for row in rows
                if isinstance(row, str) and normalized(row) == normalized(row_name)
            ]
            return matches[0] if len(matches) == 1 else None
        except Exception:
            return None

    @staticmethod
    def _statement_has_row(statement: Any, row_name: str) -> bool:
        return YahooService._resolve_statement_row(statement, row_name) is not None

    def _get_fast_info(self, ticker: Any, keys: Sequence[str]) -> Dict[str, Any]:
        if not keys:
            return {}
        fast_info: Dict[str, Any] = {}

        try:
            raw_fast_info = ticker.fast_info
        except Exception as exc:
            if isinstance(exc, EgressLimitError):
                raise
            return fast_info

        for key in keys:
            try:
                fast_info[key] = raw_fast_info.get(key)
            except Exception as exc:
                if isinstance(exc, EgressLimitError):
                    raise
                continue

        return fast_info

    def _normalize_symbol(self, symbol: str) -> str:
        normalized_symbol = symbol.strip().upper()
        if not normalized_symbol:
            raise SymbolNotFoundError(symbol)
        return normalized_symbol

    def _is_invalid_symbol_info(self, info: Dict[str, Any]) -> bool:
        if not info:
            return True

        quote_type = self._first_string(info.get("quoteType"))
        if quote_type is not None and quote_type.upper() == "NONE":
            return True

        identity_fields = (
            info.get("longName"),
            info.get("shortName"),
            info.get("displayName"),
            info.get("sector"),
            info.get("industry"),
            info.get("currency"),
            info.get("financialCurrency"),
            info.get("marketCap"),
            info.get("regularMarketPrice"),
            info.get("currentPrice"),
        )
        return all(self._is_missing(value) for value in identity_fields)

    def _normalize_period(self, period: str) -> str:
        normalized_period = period.strip().lower()
        if normalized_period not in self._VALID_PERIODS:
            raise InvalidMarketDataRequestError(
                f"Unsupported period '{period}'. Supported values: {', '.join(sorted(self._VALID_PERIODS))}."
            )
        return normalized_period

    def _normalize_interval(self, interval: str) -> str:
        normalized_interval = interval.strip().lower()
        if normalized_interval not in self._VALID_INTERVALS:
            raise InvalidMarketDataRequestError(
                f"Unsupported interval '{interval}'. Supported values: {', '.join(sorted(self._VALID_INTERVALS))}."
            )
        return normalized_interval

    @classmethod
    def _first_string(cls, *values: Any) -> Optional[str]:
        for value in values:
            if cls._is_missing(value):
                continue
            return str(value).strip()
        return None

    @classmethod
    def _first_number(cls, *values: Any) -> Optional[float]:
        for value in values:
            number = cls._to_float(value)
            if number is not None:
                return number
        return None

    @classmethod
    def _first_int(cls, *values: Any) -> Optional[int]:
        for value in values:
            number = cls._to_int(value)
            if number is not None:
                return number
        return None

    @staticmethod
    def _to_float(value: Any) -> Optional[float]:
        if YahooService._is_missing(value):
            return None

        try:
            number = float(value)
        except (TypeError, ValueError):
            return None

        if not math.isfinite(number):
            return None
        return number

    @staticmethod
    def _to_int(value: Any) -> Optional[int]:
        number = YahooService._to_float(value)
        if number is None:
            return None
        return int(number)

    @staticmethod
    def _to_date(value: Any) -> date:
        if hasattr(value, "date"):
            return value.date()
        return date.fromisoformat(str(value)[:10])

    @staticmethod
    def _column_to_year(value: Any) -> Optional[int]:
        if hasattr(value, "year"):
            try:
                return int(value.year)
            except (TypeError, ValueError):
                return None

        string_value = str(value).strip()
        if len(string_value) < 4:
            return None

        try:
            return int(string_value[:4])
        except ValueError:
            return None

    @staticmethod
    def _series_to_values(value: Any) -> List[Any]:
        if hasattr(value, "dropna"):
            try:
                value = value.dropna()
            except Exception:
                pass

        if hasattr(value, "tolist"):
            try:
                listed_value = value.tolist()
                if isinstance(listed_value, list):
                    return listed_value
                return [listed_value]
            except Exception:
                return [value]

        return [value]

    @staticmethod
    def _is_missing(value: Any) -> bool:
        if value is None:
            return True
        if isinstance(value, str):
            return value.strip() == "" or value.strip().lower() in {"nan", "none", "null"}

        try:
            return bool(math.isnan(value))
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _looks_like_missing_symbol_error(exc: Exception) -> bool:
        message = str(exc).lower()
        missing_symbol_markers = (
            "404",
            "not found",
            "no price data found",
            "possibly delisted",
            "symbol may be delisted",
            "quote not found",
        )
        return any(marker in message for marker in missing_symbol_markers)
