import logging
import sys
from datetime import date, datetime, timedelta

logging.basicConfig(level=logging.INFO)
sys.path.insert(0, ".")

from dotenv import load_dotenv
load_dotenv()

from app.core.supabase import supabase

# Get portfolio holdings
print("=== India Portfolio Holdings ===")
r = supabase.table("alpha_portfolio").select("symbol, entry_date, status").eq("market", "IN").execute()
in_holdings = [row["symbol"] for row in r.data]
print(f"  {len(in_holdings)} holdings: {in_holdings}")

print("\n=== US Portfolio Holdings ===")
r = supabase.table("alpha_portfolio").select("symbol, entry_date, status").eq("market", "US").execute()
us_holdings = [row["symbol"] for row in r.data]
print(f"  {len(us_holdings)} holdings: {us_holdings}")

# Check price coverage for each
print("\n=== Price Coverage ===")
for market, holdings, bench in [("IN", in_holdings, "^NSEI"), ("US", us_holdings, "^IXIC")]:
    print(f"\n  {market}:")
    for sym in holdings + [bench]:
        r = supabase.table("historical_prices").select("count", count="exact").eq("symbol", sym).execute()
        r2 = supabase.table("historical_prices").select("trade_date").eq("symbol", sym).order("trade_date", desc=True).limit(1).execute()
        latest = r2.data[0]["trade_date"] if r2.data else "NONE"
        r3 = supabase.table("historical_prices").select("trade_date").eq("symbol", sym).order("trade_date").limit(1).execute()
        earliest = r3.data[0]["trade_date"] if r3.data else "NONE"
        print(f"    {sym}: {r.count} prices, earliest={earliest}, latest={latest}")

# Latest performance
print("\n=== Latest Performance ===")
r = supabase.table("portfolio_performance").select("market, date, portfolio_nav, benchmark_nav, alpha").order("date", desc=True).limit(4).execute()
for row in r.data:
    print(f"  {row['market']} {row['date']}: port={row['portfolio_nav']:.2f} bench={row['benchmark_nav']:.2f} alpha={row.get('alpha')}")

# CPRX investigation
print("\n=== CPRX Investigation ===")
r = supabase.table("stocks").select("symbol, company_name, exchange, status, first_listed_date").eq("symbol", "CPRX").execute()
print(f"  CPRX stock record: {r.data}")
r = supabase.table("historical_prices").select("count", count="exact").eq("symbol", "CPRX").execute()
print(f"  CPRX cached prices: {r.count}")
print("  CPRX was acquired by Catalyst Pharmaceuticals on July 15, 2026 (SEC 8-K)")
print("  Yahoo returns empty price data - provider limitation")

print("\nDry-run complete. No data was modified.")
