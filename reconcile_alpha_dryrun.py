"""Historical Alpha reconciliation dry-run script."""
import logging
import sys
from datetime import date, datetime, timedelta

logging.basicConfig(level=logging.INFO)
sys.path.insert(0, ".")

from dotenv import load_dotenv
load_dotenv()

from app.core.supabase import supabase
from app.services.alpha_price_service import AlphaPriceService

svc = AlphaPriceService()
symbols = svc.get_required_symbols()
print(f"Required instruments: {len(symbols)}")

# Check price coverage
print("\n=== Price Coverage ===")
for sym in symbols:
    r = supabase.table("historical_prices").select("count", count="exact").eq("symbol", sym).execute()
    print(f"  {sym}: {r.count} prices")

# Get portfolio holdings
print("\n=== India Portfolio ===")
r = supabase.table("alpha_portfolio").select("symbol, entry_date, status").eq("market", "IN").execute()
for row in r.data:
    print(f"  {row['symbol']} entry={row['entry_date']} status={row['status']}")

print("\n=== US Portfolio ===")
r = supabase.table("alpha_portfolio").select("symbol, entry_date, status").eq("market", "US").execute()
for row in r.data:
    print(f"  {row['symbol']} entry={row['entry_date']} status={row['status']}")

# Check latest performance
print("\n=== Latest Performance ===")
r = supabase.table("portfolio_performance").select("market, date, portfolio_nav, benchmark_nav").order("date", desc=True).limit(4).execute()
for row in r.data:
    print(f"  {row['market']} {row['date']}: port={row['portfolio_nav']:.2f} bench={row['benchmark_nav']:.2f}")

print("\nDry-run complete. No data was modified.")
