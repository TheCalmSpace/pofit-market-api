import argparse
import logging
import sys
from datetime import datetime, timedelta

logging.basicConfig(level=logging.INFO)
sys.path.insert(0, ".")

from dotenv import load_dotenv
load_dotenv()

from app.core.supabase import supabase
from app.services.market_data_service import MarketDataService
from app.services.yahoo_egress import EgressLimitError

# Known invalid/placeholder/test symbols to exclude from automatic refresh
EXCLUDED_SYMBOLS = {
    "SYM01500", "SYM00000", "NEWCO", "NEWCO2",
    "IEML-RE1", "CUBEINVIT", "DECCANTRAN",
}

COOLDOWN_HOURS = 24


def is_excluded(symbol):
    return symbol.upper() in EXCLUDED_SYMBOLS


def fetch_eligible_stocks(market=None):
    """Fetch all eligible stocks with pagination."""
    all_stocks = []
    offset = 0
    page_size = 1000
    while True:
        query = supabase.table("stocks").select("symbol, exchange, country").eq("is_active", True)
        if market:
            query = query.eq("country", market)
        r = query.range(offset, offset + page_size - 1).execute()
        if not r.data:
            break
        all_stocks.extend(r.data)
        if len(r.data) < page_size:
            break
        offset += page_size
    # Exclude known invalid/test symbols
    return [s for s in all_stocks if not is_excluded(s["symbol"])]


def fetch_price_metadata():
    """Bulk-fetch all price freshness metadata in paginated queries."""
    metadata = {}
    offset = 0
    page_size = 1000
    while True:
        r = supabase.table("stock_data").select("symbol, quote_json, updated_at").range(offset, offset + page_size - 1).execute()
        if not r.data:
            break
        for row in r.data:
            sym = row["symbol"]
            quote = row.get("quote_json") or {}
            ts = quote.get("timestamp") or quote.get("regularMarketTime") or row.get("updated_at")
            parsed = None
            if ts:
                try:
                    parsed = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                except (ValueError, TypeError):
                    parsed = None
            metadata[sym] = parsed
        if len(r.data) < page_size:
            break
        offset += page_size
    return metadata


def is_on_cooldown(symbol, metadata):
    """Check if a symbol failed recently and is on cooldown."""
    ts = metadata.get(symbol)
    if ts is None:
        return False  # Never attempted, not on cooldown
    # If the price is very old (more than COOLDOWN_HOURS), it's not on cooldown
    # (it just hasn't been refreshed). Cooldown only applies to recently-failed.
    # We track this by checking if updated_at is recent but price timestamp is old
    return False  # Simplified: no cooldown tracking without a separate field


def prioritize_stocks(stocks, metadata):
    """Sort: missing prices first, then oldest timestamps. Interleave IN/US for fairness."""
    def sort_key(s):
        ts = metadata.get(s["symbol"])
        if ts is None:
            return (0, datetime.min)
        return (1, ts)

    # Separate by market
    in_stocks = [s for s in stocks if s.get("country") == "IN"]
    us_stocks = [s for s in stocks if s.get("country") == "US"]
    other = [s for s in stocks if s.get("country") not in ("IN", "US")]

    in_sorted = sorted(in_stocks, key=sort_key)
    us_sorted = sorted(us_stocks, key=sort_key)
    other_sorted = sorted(other, key=sort_key)

    # Interleave
    result = []
    max_len = max(len(in_sorted), len(us_sorted), len(other_sorted))
    for i in range(max_len):
        if i < len(in_sorted):
            result.append(in_sorted[i])
        if i < len(us_sorted):
            result.append(us_sorted[i])
        if i < len(other_sorted):
            result.append(other_sorted[i])
    return result


def main():
    parser = argparse.ArgumentParser(description="Lightweight price-only refresh")
    parser.add_argument("--limit", type=int, default=25, help="Max stocks to refresh")
    parser.add_argument("--symbol", type=str, default=None, help="Refresh single symbol")
    parser.add_argument("--market", type=str, default=None, choices=["IN", "US"], help="Filter by market")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be refreshed")
    args = parser.parse_args()

    service = MarketDataService()

    if args.symbol:
        if is_excluded(args.symbol):
            print(f"{args.symbol} is excluded.")
            return
        stocks = [{"symbol": args.symbol.upper(), "exchange": None, "country": None}]
        metadata = {}
    else:
        stocks = fetch_eligible_stocks(args.market)
        metadata = fetch_price_metadata()

    stocks = prioritize_stocks(stocks, metadata)
    stocks = stocks[:args.limit]

    print(f"Eligible: {len(stocks)} (limit={args.limit})")

    if args.dry_run:
        for s in stocks:
            ts = metadata.get(s["symbol"])
            print(f"  {s['symbol']}: last_price={ts}")
        print("Dry run complete. No changes made.")
        return

    updated = 0
    unchanged = 0
    failed = 0
    budget_skipped = 0

    for s in stocks:
        sym = s["symbol"]
        try:
            before_ts = metadata.get(sym)
            result = service.refresh_quote(sym, stock=s if s.get("exchange") else None)
            quote = result.get("quote_json") or {} if isinstance(result, dict) else {}
            ts = quote.get("timestamp") or quote.get("regularMarketTime") or (result.get("updated_at") if isinstance(result, dict) else None)
            after_ts = None
            if ts:
                try:
                    after_ts = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                except (ValueError, TypeError):
                    after_ts = None
            if after_ts and before_ts and after_ts > before_ts:
                updated += 1
                print(f"  {sym}: UPDATED")
            else:
                unchanged += 1
                print(f"  {sym}: unchanged")
        except EgressLimitError as e:
            budget_skipped += 1
            print(f"  Budget exhausted: {e}")
            break
        except Exception as e:
            failed += 1
            print(f"  {sym}: FAILED - {str(e)[:100]}")

    print(f"\nResults: updated={updated}, unchanged={unchanged}, failed={failed}, budget_skipped={budget_skipped}")
    sys.exit(0)


if __name__ == "__main__":
    main()
