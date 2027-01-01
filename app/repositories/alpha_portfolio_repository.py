from typing import Any, Dict, List, Optional

from app.core.supabase import supabase


class AlphaPortfolioRepository:
    TABLE = "alpha_portfolio"

    def get_all(self, market: str) -> List[Dict[str, Any]]:
        result = (
            supabase.table(self.TABLE)
            .select("*")
            .eq("market", market)
            .execute()
        )

        return result.data or []

    def reconcile_verified(self, market, expected_symbols, pick_symbols, min_quote_date):
        """Single transaction: compare membership, validate picks, write events and holdings."""
        response = supabase.rpc("reconcile_alpha_portfolio_verified", {
            "p_market": market,
            "p_expected_symbols": expected_symbols,
            "p_pick_symbols": pick_symbols,
            "p_min_quote_date": min_quote_date,
        }).execute()
        if response.data != 15:
            raise RuntimeError("Atomic Alpha rebalance did not return 15 holdings")
        return response.data

    def reconcile_ranked_fallback(self, market, expected, ranked, selected, reference, cutoff, generation):
        """One transaction; never fall back to individual row writes."""
        result = supabase.rpc("reconcile_alpha_portfolio_ranked_fallback", {
            "p_market": market,
            "p_expected_symbols": expected,
            "p_ranked_symbols": ranked,
            "p_selected_symbols": selected,
            "p_reference_date": reference,
            "p_reference_cutoff": cutoff,
            "p_generated_at": generation,
        }).execute().data
        if result != 15:
            raise RuntimeError("Atomic ranked Alpha fallback did not retain 15 holdings")
        return result

    def recover_inactive(self, market, reference_date):
        """Atomic vacancy-only recovery; no direct portfolio/history writes."""
        response = supabase.rpc("recover_inactive_alpha_holdings", {
            "p_market": market, "p_reference_date": reference_date, "p_apply": True,
        }).execute()
        result = response.data
        if not isinstance(result, dict) or result.get("status") not in {"healthy", "replaced", "blocked"}:
            raise RuntimeError("Unexpected Alpha vacancy recovery response")
        if result["status"] in {"healthy", "replaced"} and result.get("holdings") != 15:
            raise RuntimeError("Alpha vacancy recovery did not retain 15 holdings")
        return result

    def replace_all(self, market: str, rows: List[Dict[str, Any]]) -> None:
        (
            supabase.table(self.TABLE)
            .delete()
            .eq("market", market)
            .execute()
        )

        if rows:
            supabase.table(self.TABLE).insert(rows).execute()

    def insert_one(self, stock: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        result = supabase.table(self.TABLE).insert(stock).execute()

        if not result.data:
            return None

        return result.data[0]

    def insert(self, stock: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        result = supabase.table(self.TABLE).insert(stock).execute()

        if not result.data:
            return None

        return result.data[0]

    def delete(self, symbol: str, market: Optional[str] = None) -> None:
        req = supabase.table(self.TABLE).delete().eq("symbol", symbol.upper())

        if market:
            req = req.eq("market", market)

        req.execute()

    def update(self, stock: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        symbol = stock.get("symbol")

        if not symbol:
            return None

        req = supabase.table(self.TABLE).update(stock).eq("symbol", symbol.upper())

        market = stock.get("market")
        if market:
            req = req.eq("market", market)

        result = req.execute()

        if not result.data:
            return None

        return result.data[0]
