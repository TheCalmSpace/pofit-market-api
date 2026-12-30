import logging
from datetime import date, datetime, timedelta, timezone
from calendar import monthrange
from typing import Any, Dict, List, Optional

from app.core.supabase import supabase

logger = logging.getLogger(__name__)


class HistoricalPriceService:
    """Cache-first historical price service."""

    @staticmethod
    def _start_date(period: str, today: date):
        # Yahoo 1d/5d are trading-session windows, and "max" has no known
        # starting boundary. Do not pretend a date-window cache covers those.
        if period == "ytd":
            return today.replace(month=1, day=1)
        months = {"1mo": 1, "3mo": 3, "6mo": 6, "1y": 12,
                  "2y": 24, "5y": 60, "10y": 120}.get(period)
        if months is None:
            return None
        year, month = divmod(today.year * 12 + today.month - 1 - months, 12)
        return date(year, month + 1, min(today.day, monthrange(year, month + 1)[1]))

    def get_cached_prices(self, symbol: str, period: str = "1mo") -> Optional[List[Dict[str, Any]]]:
        """Read explicitly daily-sourced bars for the requested date window."""
        today = datetime.now(timezone.utc).date()
        start = self._start_date(period, today)
        if start is None:
            return None
        try:
            result = []
            offset = 0
            while True:
                r = (
                    supabase.table("historical_prices")
                    .select("trade_date, open, high, low, close, adj_close, volume")
                    .eq("symbol", symbol.upper())
                    .in_("source", ["yahoo_daily", "yahoo_alpha_daily"])
                    .gte("trade_date", start.isoformat())
                    .lte("trade_date", today.isoformat())
                    .order("trade_date")
                    .range(offset, offset + 999)
                    .execute()
                )
                rows = r.data or []
                result.extend({**{k: v for k, v in row.items() if k != "trade_date"},
                               "date": row["trade_date"]} for row in rows)
                if len(rows) < 1000:
                    return result or None
                offset += 1000
        except Exception as e:
            logger.warning("Failed to read historical prices for %s: %s", symbol, e)
        return None

    @classmethod
    def covers_requested_period(cls, prices, period, today=None) -> bool:
        """Conservative coverage test, not a guarantee of exchange-calendar completeness."""
        today = today or datetime.now(timezone.utc).date()
        start = cls._start_date(period, today)
        if not prices or start is None:
            return False
        try:
            dates = sorted({date.fromisoformat(str(p["date"])) for p in prices})
        except (TypeError, ValueError, KeyError):
            return False
        # Require recent data through the previous weekday. On a holiday the
        # provider may be queried again; never label old data as current.
        previous = today - timedelta(days=1)
        while previous.weekday() >= 5:
            previous -= timedelta(days=1)
        return (start <= dates[0] <= start + timedelta(days=4)
                and previous <= dates[-1] <= today
                and len(dates) >= max(1, (today - start).days // 2))

    def get_verified_session_closes(self, symbol: str, session: str) -> Dict[str, float]:
        """Exact completed-session Alpha close plus its prior verified bar, if present."""
        try:
            rows = (supabase.table("historical_prices").select("trade_date,close")
                    .eq("symbol", symbol.upper()).eq("source", "yahoo_alpha_daily")
                    .lte("trade_date", session).order("trade_date", desc=True)
                    .limit(2).execute().data or [])
            closes = {}
            for row in rows:
                close = float(row["close"])
                if 0 < close < float("inf"):
                    closes[str(row["trade_date"])] = close
            return closes if session in closes else {}
        except Exception as exc:
            logger.warning("Failed to read verified entry closes for %s: %s", symbol, exc)
            return {}

    def has_verified_daily_bars(self, symbol: str, sessions: List[str]) -> bool:
        """Only bars persisted by the completed-session Alpha pipeline qualify."""
        if not sessions:
            return False
        result = (supabase.table("historical_prices").select("trade_date,close")
                  .eq("symbol", symbol.upper()).eq("source", "yahoo_alpha_daily")
                  .in_("trade_date", sessions).execute())
        valid = set()
        for row in result.data or []:
            try:
                close = float(row.get("close"))
                if 0 < close < float("inf"):
                    valid.add(str(row["trade_date"]))
            except (TypeError, ValueError):
                continue
        return set(sessions) <= valid

    def verified_close_dates(self, symbols: List[str], start: date, end: date) -> Dict[str, set]:
        """Paginated minimal read of only completed-session Alpha close dates."""
        result = {symbol.upper(): set() for symbol in symbols}
        names = sorted(result)
        for index in range(0, len(names), 20):
            offset = 0
            while True:
                rows = (
                    supabase.table("historical_prices").select("symbol,trade_date,close")
                    .in_("symbol", names[index:index + 20]).eq("source", "yahoo_alpha_daily")
                    .gte("trade_date", start.isoformat()).lte("trade_date", end.isoformat())
                    .order("symbol").order("trade_date").range(offset, offset + 999)
                    .execute().data or []
                )
                for row in rows:
                    try:
                        close = float(row["close"])
                        if 0 < close < float("inf") and row["symbol"] in result:
                            result[row["symbol"]].add(str(row["trade_date"]))
                    except (KeyError, TypeError, ValueError):
                        continue
                if len(rows) < 1000:
                    break
                offset += 1000
        return result

    def store_prices(self, symbol: str, prices: List[Dict[str, Any]], source: str = "yahoo") -> int:
        """Store historical prices in Supabase. Returns count stored."""
        if not prices:
            return 0
        rows = []
        for p in prices:
            try:
                close = float(p.get("close"))
                if not 0 < close < float("inf"):
                    continue
            except (TypeError, ValueError):
                continue
            rows.append({
                "symbol": symbol.upper(),
                "trade_date": p.get("date"),
                "open": p.get("open"),
                "high": p.get("high"),
                "low": p.get("low"),
                "close": p.get("close"),
                "adj_close": p.get("adj_close"),
                "volume": p.get("volume"),
                "source": source,
                "retrieved_at": datetime.now(timezone.utc).isoformat(),
            })
        if not rows:
            return 0
        try:
            if source != "yahoo_alpha_daily":
                # Legacy/manual history downloads must not downgrade a verified
                # Alpha close either. Paginate the protection read for long histories.
                protected = self.verified_close_dates(
                    [symbol], date.fromisoformat(min(r["trade_date"] for r in rows)),
                    date.fromisoformat(max(r["trade_date"] for r in rows)),
                ).get(symbol.upper(), set())
                rows = [r for r in rows if r["trade_date"] not in protected]
                if not rows:
                    return 0
            for offset in range(0, len(rows), 200):
                supabase.table("historical_prices").upsert(
                    rows[offset:offset + 200], on_conflict="symbol,trade_date").execute()
            return len(rows)
        except Exception as e:
            logger.warning("Failed to store historical prices for %s: %s", symbol, e)
            return 0
