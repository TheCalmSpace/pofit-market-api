import logging
from datetime import datetime, date, timedelta, timezone
import math
from typing import Any, Dict, List, Optional, Set

from app.services.yahoo_run_scope import bounded_yahoo_run
from app.core.supabase import supabase
from app.repositories.stock_repository import StockRepository
from app.services.historical_price_service import HistoricalPriceService
from app.services.yahoo_egress import create_yahoo_service, EgressLimitError
from app.services.alpha_close_dates import completed_date_cutoff, session_cutoff_timestamp, inception_timestamp, OFFICIAL_ALPHA_INCEPTION
from app.repositories.alpha_history_repository import AlphaHistoryRepository
from app.services.alpha_membership_audit import replay_symbols
from app.services.alpha_verified_reconstruction import expected_sessions, SPECIAL
from app.utils.symbol import resolve_yahoo_symbol

logger = logging.getLogger(__name__)

BENCHMARKS = {"IN": "^NSEI", "US": "^IXIC"}


# Nasdaq corporate action: Catalyst Pharmaceuticals (CPRX) ceased trading
# on July 14, 2026, before POFIT's official inception. Its original holdings
# cannot be repaired by a later ticker reuse or an invented exit price.
# Preserve missing coverage while avoiding futile provider calls.
def _unrecoverable_historical_symbol(market, symbol):
    return market == "US" and symbol == "CPRX"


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
                  "stored": 0, "covered": [], "missing": [], "budget_paused": False,
                  "unrecoverable_original": []}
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
                market, session_cutoff_timestamp(market, date.fromisoformat(previous)),
                since=inception_timestamp(market),
            )
            active = replay_symbols(prior)
            symbols = sorted(symbols | active)
            # The original and reconstructed-inception comparisons need their
            # original-only holdings too, in both markets. Keep the active and
            # just-removed names first, and skip permanent pre-inception exits.
            try:
                official_days = expected_sessions(market, date.fromisoformat(session))
                if official_days:
                    inception = AlphaHistoryRepository().get_events_before(
                        market, session_cutoff_timestamp(market, date.fromisoformat(official_days[0])),
                        since=inception_timestamp(market),
                    )
                    for original_symbol in sorted(replay_symbols(inception) - set(symbols)):
                        if _unrecoverable_historical_symbol(market, original_symbol):
                            report["unrecoverable_original"].append(original_symbol)
                        else:
                            symbols.append(original_symbol)
            except ValueError:
                logger.warning("Original close acquisition is outside the verified calendar")
            if not symbols:
                report["missing"].append("no_holdings")
                return report
            for index, symbol in enumerate(symbols):
                try:
                    if _unrecoverable_historical_symbol(market, symbol):
                        report["missing"].append(symbol)
                        continue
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

    def refresh_market_prices(self, market: str):
        """One scheduled pass: recent closes first, then bounded history."""
        recent = self.refresh_recent_market(market)
        recovery = None
        if not recent["budget_paused"]:
            recovery = self.refresh_historical_market(market)
        return recent, recovery

    @staticmethod
    def _history_period(start: date, cutoff: date):
        """Use the smallest conservative provider window; never request max."""
        days = (cutoff - start).days
        for limit, period in ((25, "1mo"), (80, "3mo"), (170, "6mo"),
                              (350, "1y"), (700, "2y"), (1750, "5y"), (3500, "10y")):
            if days <= limit:
                return period
        return None

    @staticmethod
    def required_history_sessions(market, events, sessions, *, include_original=False):
        """Return close dates needed by historical membership, not today's holdings.

        A holding enters the close-based basket at the first completed session
        close after its event. A removed holding still needs its exit-session
        close for the preceding close-to-close interval. This only plans data
        acquisition; it does not calculate or publish returns. When requested,
        also keep the inception basket's closes after its members exit.
        """
        parsed = []
        for event in events:
            stamp = datetime.fromisoformat(str(event["performed_at"]).replace("Z", "+00:00"))
            if stamp.tzinfo is None or event.get("action") not in ("ADD", "REMOVE") or not event.get("symbol"):
                raise ValueError("Invalid Alpha membership event")
            parsed.append((stamp, int(event.get("id", 0)), event))
        parsed.sort(key=lambda row: (row[0], row[1]))
        active, required, pointer = set(), {}, 0
        original = None
        for day in sorted(set(sessions)):
            close = datetime.fromisoformat(session_cutoff_timestamp(market, date.fromisoformat(day)))
            before = set(active)
            while pointer < len(parsed) and parsed[pointer][0] <= close:
                event = parsed[pointer][2]
                symbol = event["symbol"].upper()
                if event["action"] == "ADD":
                    active.add(symbol)
                else:
                    active.discard(symbol)
                pointer += 1
            if original is None and active:
                original = set(active)
            needed = before | active
            if include_original and original:
                needed |= original
            for symbol in needed:
                required.setdefault(symbol, set()).add(day)
        return required

    @bounded_yahoo_run
    def refresh_historical_market(self, market: str, now=None, max_symbols: int = 6):
        """Resume historical coverage recovery with a capped, rotating batch.

        Existing verified close dates are the progress record. No queue, NAV
        write, membership change, or invented price is needed.
        """
        market = market.upper()
        now = now or datetime.now(timezone.utc)
        cutoff = completed_date_cutoff(market, now)
        start = OFFICIAL_ALPHA_INCEPTION[market]
        benchmark = BENCHMARKS[market]
        report = {"market": market, "benchmark_sessions": 0, "latest_session": None,
                  "covered": [], "missing": {}, "attempted": [], "stored": 0,
                  "budget_paused": False, "reason": None, "missing_benchmark": []}
        period = self._history_period(start, cutoff)
        if not period or cutoff < start:
            report["reason"] = "inception_outside_supported_price_window"
            return report
        if max_symbols < 1 or max_symbols > 6:
            raise ValueError("Alpha historical batch must contain 1 to 6 symbols")
        missing = {}
        try:
            # Checking only the oldest/latest cached dates leaves an internal
            # missing regular session unrecoverable once it ages out of the
            # recent one-month price job. Compare the exact validated calendar.
            try:
                expected = set(expected_sessions(market, cutoff))
            except ValueError:
                report["reason"] = "outside_validated_calendar"
                return report
            required_benchmark = expected - SPECIAL[market]
            known = self.price_service.verified_close_dates([benchmark], start, cutoff)
            sessions = set(known.get(benchmark, set())) & expected
            missing_benchmark = required_benchmark - sessions
            report["missing_benchmark"] = sorted(missing_benchmark)
            if missing_benchmark:
                window = self._history_period(date.fromisoformat(min(missing_benchmark)), cutoff)
                if window:
                    result = self.yahoo.get_historical_prices(benchmark, period=window, interval="1d")
                    missing_bars = [p for p in self._completed_bars(result, cutoff)
                                    if p["date"] in expected - sessions]
                    if missing_bars:
                        stored = self.price_service.store_prices(benchmark, missing_bars, source="yahoo_alpha_daily")
                        if stored != len(missing_bars):
                            report["reason"] = "benchmark_history_write_incomplete"
                            return report
                        report["stored"] += stored
                        sessions |= {p["date"] for p in missing_bars}
                report["missing_benchmark"] = sorted(required_benchmark - sessions)
                if report["missing_benchmark"]:
                    report["reason"] = "benchmark_history_incomplete"
            # Continue recovering constituent coverage for available sessions
            # when a provider still omits one benchmark bar. The exact-date
            # audit alone decides whether a report is publishable.
            if len(sessions) < 2:
                report["reason"] = "benchmark_history_incomplete"
                return report
            report["benchmark_sessions"] = len(sessions)
            report["latest_session"] = max(sessions)
            events = AlphaHistoryRepository().get_events_before(
                market, session_cutoff_timestamp(market, date.fromisoformat(max(sessions))),
                since=inception_timestamp(market),
            )
            required = self.required_history_sessions(market, events, sessions, include_original=True)
            if not required:
                report["reason"] = "no_historical_membership"
                return report

            known = self.price_service.verified_close_dates(sorted(required), start, cutoff)
            report["covered"] = sorted(symbol for symbol, days in required.items()
                                       if days <= known.get(symbol, set()))
            missing = {symbol: days - known.get(symbol, set()) for symbol, days in required.items()
                       if not days <= known.get(symbol, set())}
            # Rotate over the full stable universe rather than the failures.
            # This prevents an unavailable ticker from blocking later symbols.
            symbols = sorted(required)
            # Advance one full batch each UTC day, with a half-batch offset
            # on alternate hours. For a fixed universe this visits every
            # position even when failures never clear.
            utc = now.astimezone(timezone.utc)
            cursor = (utc.date().toordinal() * max_symbols +
                      (utc.hour % 2) * max(1, max_symbols // 2)) % len(symbols)
            rotated = symbols[cursor:] + symbols[:cursor]
            candidates = [symbol for symbol in rotated if symbol in missing
                          and not _unrecoverable_historical_symbol(market, symbol)][:max_symbols]
            for symbol in candidates:
                report["attempted"].append(symbol)
                try:
                    window = self._history_period(date.fromisoformat(min(missing[symbol])), cutoff)
                    if not window:
                        continue
                    # Historical NSE constituents may no longer be active in
                    # the stock catalogue; their recorded market is authoritative.
                    resolved = resolve_yahoo_symbol(symbol, "NSE") if market == "IN" else symbol
                    result = self.yahoo.get_historical_prices(resolved, period=window, interval="1d")
                    prices = [p for p in self._completed_bars(result, cutoff)
                              if p["date"] in missing[symbol]]
                    if prices:
                        stored = self.price_service.store_prices(symbol, prices, source="yahoo_alpha_daily")
                        if stored == len(prices):
                            report["stored"] += stored
                            missing[symbol] -= {p["date"] for p in prices}
                            if not missing[symbol]:
                                report["covered"].append(symbol)
                except EgressLimitError:
                    raise
                except Exception:
                    logger.exception("Historical Alpha acquisition failed for %s", symbol)
        except EgressLimitError:
            report["budget_paused"] = True
        report["missing"] = {symbol: len(days) for symbol, days in missing.items() if days}
        report["covered"] = sorted(set(report["covered"]))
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
