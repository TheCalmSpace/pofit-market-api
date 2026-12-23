import logging
import sys

logging.basicConfig(level=logging.INFO)
sys.path.insert(0, ".")

from dotenv import load_dotenv
load_dotenv()

from app.services.alpha_price_service import AlphaPriceService

if __name__ == "__main__":
    svc = AlphaPriceService()
    print("Required instruments:", svc.get_required_symbols())
    print("Price coverage before:")
    coverage = svc.get_price_coverage()
    for sym, info in coverage.items():
        print(f"  {sym}: {info['cached_count']} cached")
    print("---")
    report = svc.ingest_all()
    print(f"Total: {report['total_instruments']}, Success: {report['success']}, Failed: {report['failed']}, Stored: {report['total_prices_stored']}")
    for r in report["results"]:
        print(f"  {r['symbol']}: {r['status']} ({r.get('stored', 0)} prices)")
    sys.exit(0 if report["failed"] == 0 and not report["budget_paused"] and not report["not_attempted"] else 1)
