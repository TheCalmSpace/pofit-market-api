from typing import Any, Dict, Optional, List

from app.core.supabase import supabase
from app.services.score_integrity import needs_equity_history
from app.utils.postgrest import (
    SYMBOL_BATCH_SIZE,
    batched,
    normalized_unique_symbols,
)


class StockDataRepository:
    """Repository for cached financial data stored in Supabase."""

    def get(self, symbol: str) -> Optional[Dict[str, Any]]:
        result = (
            supabase.table("stock_data")
            .select(
                "symbol, quote_json, metrics_json, score_json, updated_at, "
                "cache_status, financials_json, financial_history_json, "
                "eligibility_json, explanation_json"
            )
            .eq("symbol", symbol.upper())
            .limit(1)
            .execute()
        )

        if not result.data:
            return None

        return result.data[0]

    def get_research_section(self, symbol: str, section: str) -> Optional[Dict[str, Any]]:
        """Read only the requested cached research section."""
        if section not in {"metrics_json", "financials_json", "financial_history_json"}:
            raise ValueError("Unknown research section")
        result = (
            supabase.table("stock_data")
            .select(f"symbol,{section}")
            .eq("symbol", symbol.upper())
            .limit(1)
            .execute()
        )
        row = result.data[0] if result.data else None
        if section == "metrics_json" and row and needs_equity_history(row):
            # Read the metrics and legacy evidence from the same row snapshot;
            # current-version metrics retain the original minimal one-read path.
            try:
                legacy = (supabase.table("stock_data")
                          .select("symbol,metrics_json,financial_history_json")
                          .eq("symbol", symbol.upper()).limit(1).execute().data or [])
                if legacy:
                    return legacy[0]
            except Exception:
                # Keep valid cached metrics visible even if supplemental
                # historical evidence is temporarily inaccessible.
                pass
        return row

    def get_many(self, symbols: List[str]) -> List[Dict[str, Any]]:
        """Return cached stock_data for multiple symbols.

        Uses an OR filter on `symbol` and returns only the columns
        needed for score sync and data-quality checks.
        """
        if not symbols:
            return []

        symbols_upper = [s.upper() for s in symbols]
        or_filter = ",".join(
            "symbol.eq.{}".format(s) for s in symbols_upper
        )

        result = (
            supabase.table("stock_data")
            .select(
                "symbol, quote_json, metrics_json, score_json, updated_at, "
                "cache_status, financials_json, financial_history_json, "
                "eligibility_json, explanation_json"
            )
            .or_(or_filter)
            .execute()
        )

        return result.data or []

    def get_many_minimal(self, symbols: List[str]) -> List[Dict[str, Any]]:
        """Return minimal cached stock_data for multiple symbols.

        Selects only: symbol, score_json, updated_at
        Used by ScoreSyncService which only needs score data.
        """
        if not symbols:
            return []

        symbols_upper = [s.upper() for s in symbols]
        or_filter = ",".join(
            "symbol.eq.{}".format(s) for s in symbols_upper
        )

        result = (
            supabase.table("stock_data")
            .select("symbol, score_json, updated_at")
            .or_(or_filter)
            .execute()
        )

        return result.data or []

    def save(self, symbol: str, payload: Dict[str, Any]) -> None:
        data = {
            "symbol": symbol.upper(),
            **payload,
        }

        supabase.table("stock_data").upsert(data, returning="minimal").execute()

    def list_all_metrics(self) -> List[Dict[str, Any]]:
        """Return cached metrics for the full stock universe."""
        result = (
            supabase.table("stock_data")
            .select("symbol,metrics_json")
            .execute()
        )

        return result.data or []

    def list_all_valuation_pe(self) -> List[Dict[str, Any]]:
        """Paginate scalar PE inputs only, not every cached metrics object."""
        rows = []
        offset = 0
        while True:
            page = (supabase.table("stock_data")
                    .select("symbol,pe:metrics_json->valuation->pe")
                    .order("symbol").range(offset, offset + 999).execute().data or [])
            rows.extend(page)
            if len(page) < 1000:
                return rows
            offset += 1000

    def exists(self, symbol: str) -> bool:
        result = (
            supabase.table("stock_data")
            .select("symbol")
            .eq("symbol", symbol.upper())
            .limit(1)
            .execute()
        )

        return len(result.data) > 0

    def get_last_updated(self, symbol: str):
        result = (
            supabase.table("stock_data")
            .select("updated_at")
            .eq("symbol", symbol.upper())
            .limit(1)
            .execute()
        )

        if not result.data:
            return None

        return result.data[0]["updated_at"]

    def get_alpha_scores(self, symbols: List[str]) -> List[Dict[str, Any]]:
        """Only the current score and its real computation timestamp."""
        results = []
        for batch in batched(normalized_unique_symbols(symbols), SYMBOL_BATCH_SIZE):
            response = (
                supabase.table("stock_data")
                .select("symbol,score_json,score_calculated_at,metrics_json,financial_history_json")
                .in_("symbol", batch)
                .execute()
            )
            results.extend(response.data or [])
        return results

    def get_many_for_top_picks(
        self,
        symbols: List[str],
    ) -> List[Dict[str, Any]]:
        """Return cached stock_data for multiple symbols for Top Picks.

        Selects only: symbol, eligibility_json, score_json, cache_status, updated_at, score_calculated_at, metrics_json

        Symbols are requested in batches of `SYMBOL_BATCH_SIZE`. A single
        request covering the whole universe builds an `or=(symbol.eq.X,...)`
        filter that travels in the request URL and is rejected by the gateway
        with HTTP 400, so the universe must not be sent in one request.
        """
        if not symbols:
            return []

        symbols_upper = normalized_unique_symbols(symbols)
        if not symbols_upper:
            return []

        results: List[Dict[str, Any]] = []

        for batch in batched(symbols_upper, SYMBOL_BATCH_SIZE):
            or_filter = ",".join(
                "symbol.eq.{}".format(s) for s in batch
            )

            result = (
                supabase.table("stock_data")
                .select("symbol, eligibility_json, score_json, cache_status, updated_at, score_calculated_at, metrics_json")
                .or_(or_filter)
                .execute()
            )

            results.extend(result.data or [])

        # Only legacy rows need a supplemental history read. Newly refreshed
        # scores carry the exact-year basis, so routine traffic declines over time.
        legacy = {row["symbol"]: row for row in results
                  if row.get("symbol") and isinstance(row.get("score_json"), dict)
                  and needs_equity_history(row)}
        for batch in batched(list(legacy), SYMBOL_BATCH_SIZE):
            history = (supabase.table("stock_data")
                       .select("symbol,financial_history_json,score_calculated_at,updated_at").in_("symbol", batch)
                       .execute().data or [])
            for row in history:
                old = legacy.get(row.get("symbol"))
                # A concurrent full refresh must not mix statements from one
                # calculation with the metrics/timestamp of another.
                if old is not None and all(old.get(k) == row.get(k) for k in ("score_calculated_at", "updated_at")):
                    old["financial_history_json"] = row.get("financial_history_json")
            for symbol in batch:
                if "financial_history_json" not in legacy[symbol]:
                    legacy[symbol]["score_history_unverified"] = True
        return results

    def get_quote_data(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Return lightweight quote cache data for a symbol."""
        result = (
            supabase.table("stock_data")
            .select("symbol, quote_json, updated_at")
            .eq("symbol", symbol.upper())
            .limit(1)
            .execute()
        )

        if not result.data:
            return None

        return result.data[0]

    def get_quote_data_many(
        self, symbols: List[str]
    ) -> List[Dict[str, Any]]:
        """Return lightweight quote cache rows for many symbols.

        Selects only: symbol, quote_json, updated_at. Used by
        PerformanceService, which reads prices exclusively from the
        existing ingestion cache and must never make an external call.

        Symbols are requested in batches of `SYMBOL_BATCH_SIZE` for the
        same URL-length reason documented in `get_many_for_top_picks`.
        """
        if not symbols:
            return []

        symbols_upper = normalized_unique_symbols(symbols)
        if not symbols_upper:
            return []

        results: List[Dict[str, Any]] = []

        for batch in batched(symbols_upper, SYMBOL_BATCH_SIZE):
            or_filter = ",".join(
                "symbol.eq.{}".format(s) for s in batch
            )

            result = (
                supabase.table("stock_data")
                .select("symbol, quote_json, updated_at")
                .or_(or_filter)
                .execute()
            )

            results.extend(result.data or [])

        return results

    def get_score_data(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Return lightweight score cache data for a symbol."""
        result = (
            supabase.table("stock_data")
            .select("symbol, quote_json, metrics_json, score_json, updated_at, score_calculated_at, cache_status, financials_json, financial_history_json")
            .eq("symbol", symbol.upper())
            .limit(1)
            .execute()
        )

        if not result.data:
            return None

        return result.data[0]

    def get_for_top_picks(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Return cached stock_data for a single symbol for Top Picks.

        Selects only: symbol, eligibility_json, score_json, cache_status, updated_at, score_calculated_at, metrics_json
        """
        result = (
            supabase.table("stock_data")
            .select("symbol, eligibility_json, score_json, cache_status, updated_at, score_calculated_at, metrics_json, financial_history_json")
            .eq("symbol", symbol.upper())
            .limit(1)
            .execute()
        )

        if not result.data:
            return None

        return result.data[0]
