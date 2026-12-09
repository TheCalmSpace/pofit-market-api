import argparse
import logging
import sys
from datetime import datetime

logging.basicConfig(level=logging.INFO)
sys.path.insert(0, ".")

from dotenv import load_dotenv
load_dotenv()

from app.core.supabase import supabase
from app.services.market_data_service import MarketDataService
from app.services.yahoo_egress import EgressLimitError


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
    return all_stocks


def get_price_timestamp(symbol):
    """Get the latest price timestamp for a symbol."""
    r = supabase.table("stock_data").select("quote_json, updated_at").eq("symbol", symbol).limit(1).execute()
    if not r.data:
        return None
    row = r.data[0]
    quote = row.get("quote_json") or {}
    # Try to get actual price timestamp from quote
    ts = quote.get("timestamp") or quote.get("regularMarketTime") or row.get("updated_at")
    if ts:
        try:
            return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return None
    return None


def prioritize_stocks(stocks):
    """Sort: missing prices first, then oldest timestamps."""
    def sort_key(s):
        ts = get_price_timestamp(s["symbol"])
        if ts is None:
            return (0, datetime.min)  # missing first
        return (1, ts)
    return sorted(stocks, key=sort_key)


def main():
    parser = argparse.ArgumentParser(description="Lightweight price-only refresh")
    parser.add_argument("--limit", type=int, default=25, help="Max stocks to refresh")
    parser.add_argument("--symbol", type=str, default=None, help="Refresh single symbol")
    parser.add_argument("--market", type=str, default=None, choices=["IN", "US"], help="Filter by market")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be refreshed")
    args = parser.parse_args()

    service = MarketDataService()

    if args.symbol:
        stocks = [{"symbol": args.symbol.upper(), "exchange": None, "country": None}]
    else:
        stocks = fetch_eligible_stocks(args.market)

    stocks = prioritize_stocks(stocks)
    stocks = stocks[:args.limit]

    print(f"Eligible: {len(stocks)} (limit={args.limit})")

    if args.dry_run:
        for s in stocks:
            ts = get_price_timestamp(s["symbol"])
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
            before_ts = get_price_timestamp(sym)
            result = service.refresh_quote(sym, stock=s if s.get("exchange") else None)
            after_ts = get_price_timestamp(sym)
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
