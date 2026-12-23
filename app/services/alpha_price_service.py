import logging
from datetime import datetime, date, timedelta, timezone
import math
from typing import Any, Dict, List, Optional, Set

from app.services.yahoo_run_scope import bounded_yahoo_run
from app.core.supabase import supabase
from app.repositories.stock_repository import StockRepository
from app.services.historical_price_service import HistoricalPriceService
from app.services.yahoo_egress import create_yahoo_service, EgressLimitError
from app.services.alpha_close_dates import completed_date_cutoff, session_cutoff_timestamp
from app.repositories.alpha_history_repository import AlphaHistoryRepository
from app.utils.symbol import resolve_yahoo_symbol

logger = logging.getLogger(__name__)

BENCHMARKS = {"IN": "^NSEI", "US": "^IXIC"}


class AlphaPriceService:
    """Dedicated price ingestion for Alpha portfolio constituents and benchmarks."""

    def __init__(self) -> None:
        self.yahoo = create_yahoo_service()
        self.stock_repo = StockRepository()
        self.price_service = HistoricalPriceService()

    def get_required_symbols(self) -> List[str]:
        """Get all unique Alpha constituents + benchmarks."""
        r = supabase.table("alpha_portfolio").select("market, symbol").execute()
        symbols = set()
        for row in (r.data or []):
            symbols.add(row["symbol"].upper())
        for bench in BENCHMARKS.values():
            symbols.add(bench)
        return sorted(symbols)

    def get_price_coverage(self) -> Dict[str, Any]:
        """Check price coverage for all Alpha instruments."""
        symbols = self.get_required_symbols()
        coverage = {}
        for sym in symbols:
            prices = self.price_service.get_cached_prices(sym)
            coverage[sym] = {
                "cached_count": len(prices) if prices else 0,
                "has_data": bool(prices),
            }
        return coverage

    def ingest_prices(self, symbol: str, period: str = "5y") -> Dict[str, Any]:
        """Retrieve and store historical prices for a single symbol."""
        try:
            resolved = self._resolve_symbol(symbol)
            result = self.yahoo.get_historical_prices(symbol=resolved, period=period, interval="1d")
            if result and hasattr(result, "prices") and result.prices:
                price_dicts = [
                    {
                        "date": p.date.isoformat() if hasattr(p.date, "isoformat") else str(p.date),
                        "open": p.open,
                        "high": p.high,
                        "low": p.low,
                        "close": p.close,
                        "adj_close": p.adj_close,
                        "volume": p.volume,
                    }
                    for p in result.prices
                ]
                stored = self.price_service.store_prices(symbol, price_dicts)
                return {"symbol": symbol, "stored": stored, "status": "success"}
            return {"symbol": symbol, "stored": 0, "status": "no_data"}
        except EgressLimitError:
            raise
        except Exception as e:
            logger.warning("Failed to ingest prices for %s: %s", symbol, e)
            return {"symbol": symbol, "stored": 0, "status": "error", "error": str(e)[:200]}

    @staticmethod
    def _completed_bars(result, cutoff):
        bars = []
        for p in result.prices or []:
            try:
                day = date.fromisoformat(str(p.date))
                close = float(p.close)
            except (TypeError, ValueError):
                continue
            if day > cutoff or not math.isfinite(close) or close <= 0:
                continue
            bars.append({
                "date": day.isoformat(), "open": p.open, "high": p.high,
                "low": p.low, "close": close, "adj_close": p.adj_close,
                "volume": p.volume,
            })
        return sorted(bars, key=lambda p: p["date"])

    @bounded_yahoo_run
    def refresh_recent_market(self, market: str, now=None):
        """Store only completed, provider-dated daily bars; never write NAV."""
        market = market.upper()
        cutoff = completed_date_cutoff(market, now or datetime.now(timezone.utc))
        benchmark = BENCHMARKS[market]
        report = {"market": market, "session": None, "previous_session": None,
                  "stored": 0, "covered": [], "missing": [], "budget_paused": False}
        try:
            result = self.yahoo.get_historical_prices(benchmark, period="1mo", interval="1d")
            bars = self._completed_bars(result, cutoff)
            if len(bars) < 2:
                report["missing"].append(benchmark)
                return report
            session, previous = bars[-1]["date"], bars[-2]["date"]
            report["session"], report["previous_session"] = session, previous
            # A provider outage must not turn an old benchmark into a new
            # successful session. Weekends/holidays can legitimately lag.
            if cutoff - date.fromisoformat(session) > timedelta(days=4):
                report["missing"].append(benchmark)
                return report
            stored = self.price_service.store_prices(benchmark, bars, source="yahoo_alpha_daily")
            if stored != len(bars):
                report["missing"].append(benchmark)
                return report
            report["stored"] += stored
            report["covered"].append(benchmark)
            rows = supabase.table("alpha_portfolio").select("symbol").eq("market", market).execute().data or []
            symbols = {r["symbol"].upper() for r in rows if r.get("symbol")}
            # Include previously active holdings even when removed in today's
            # rebalance. This is acquisition coverage, not a return calculation.
            prior = AlphaHistoryRepository().get_events_before(
                market, session_cutoff_timestamp(market, date.fromisoformat(previous))
            )
            active = set()
            for event in prior:
                symbol = (event.get("symbol") or "").upper()
                if not symbol:
                    continue
                if event.get("action") == "ADD":
                    active.add(symbol)
                elif event.get("action") == "REMOVE":
                    active.discard(symbol)
            symbols = sorted(symbols | active)
            if not symbols:
                report["missing"].append("no_holdings")
                return report
            for index, symbol in enumerate(symbols):
                try:
                    # Resume a partially completed session without downloading
                    # already persisted, explicitly sourced daily bars again.
                    if self.price_service.has_verified_daily_bars(symbol, [previous, session]):
                        report["covered"].append(symbol)
                        continue
                    result = self.yahoo.get_historical_prices(
                        self._resolve_symbol(symbol), period="1mo", interval="1d"
                    )
                    prices = self._completed_bars(result, cutoff)
                    dates = {p["date"] for p in prices}
                    if not {previous, session} <= dates:
                        report["missing"].append(symbol)
                        continue
                    stored = self.price_service.store_prices(symbol, prices, source="yahoo_alpha_daily")
                    if stored != len(prices):
                        report["missing"].append(symbol)
                        continue
                    report["stored"] += stored
                    report["covered"].append(symbol)
                except EgressLimitError:
                    report["missing"].extend(symbols[index:])
                    raise
                except Exception:
                    logger.exception("Daily close acquisition failed for %s", symbol)
                    report["missing"].append(symbol)
        except EgressLimitError:
            report["budget_paused"] = True
        return report

    def _resolve_symbol(self, symbol: str) -> str:
        if symbol in BENCHMARKS.values():
            return symbol
        try:
            stock = self.stock_repo.get_by_symbol_for_top_picks(symbol)
            exchange = stock.get("exchange") if stock else None
            return resolve_yahoo_symbol(symbol, exchange)
        except Exception:
            return symbol

    @bounded_yahoo_run
    def ingest_all(self) -> Dict[str, Any]:
        """Ingest prices for all Alpha instruments. Returns summary."""
        symbols = self.get_required_symbols()
        results = []
        for sym in symbols:
            try:
                r = self.ingest_prices(sym)
                results.append(r)
            except EgressLimitError as exc:
                results.append({"symbol": sym, "stored": 0, "status": "budget_paused"})
                logger.info("Alpha ingestion paused: %s", exc)
                break
        success = sum(1 for r in results if r["status"] == "success")
        total_stored = sum(r["stored"] for r in results)
        return {
            "total_instruments": len(symbols),
            "success": success,
            "failed": sum(1 for r in results if r["status"] != "success" and r["status"] != "budget_paused"),
            "budget_paused": any(r["status"] == "budget_paused" for r in results),
            "not_attempted": len(symbols) - len(results),
            "total_prices_stored": total_stored,
            "results": results,
        }
