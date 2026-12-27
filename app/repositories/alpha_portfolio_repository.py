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
