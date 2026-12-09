import logging
import sys

logging.basicConfig(level=logging.INFO)
sys.path.insert(0, ".")

from dotenv import load_dotenv
load_dotenv()

from app.core.supabase import supabase
from app.services.market_data_service import MarketDataService
from app.services.yahoo_egress import EgressLimitError

if __name__ == "__main__":
    service = MarketDataService()
    # Get all stocks with cached data
    r = supabase.table("stock_data").select("symbol").execute()
    symbols = [row["symbol"] for row in (r.data or [])]
    print(f"Eligible stocks: {len(symbols)}")

    success = 0
    failed = 0
    skipped = 0
    for sym in symbols:
        try:
            service.refresh_quote(sym)
            success += 1
            print(f"  {sym}: refreshed")
        except EgressLimitError as e:
            print(f"  Budget exhausted: {e}")
            break
        except Exception as e:
            failed += 1
            print(f"  {sym}: error - {str(e)[:100]}")

    print(f"\nTotal: {len(symbols)}, Success: {success}, Failed: {failed}, Skipped (budget): {len(symbols) - success - failed}")
    sys.exit(0)
