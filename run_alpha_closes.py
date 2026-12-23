"""Inspect the daily Alpha acquisition plan or explicitly refresh completed bars."""
import argparse
import json
from dotenv import load_dotenv
load_dotenv()

from app.services.alpha_price_service import AlphaPriceService
from app.services.alpha_close_dates import completed_date_cutoff
from datetime import datetime, timezone


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--market", choices=["IN", "US"], required=True)
    parser.add_argument("--refresh", action="store_true", help="Acquire and store completed daily bars")
    args = parser.parse_args()
    if not args.refresh:
        print(json.dumps({"market": args.market,
                          "completed_date_cutoff": str(completed_date_cutoff(args.market, datetime.now(timezone.utc))),
                          "writes": False, "yahoo_requests": 0}))
        return
    report = AlphaPriceService().refresh_recent_market(args.market)
    print(json.dumps(report, indent=2))
    if report["missing"] or report["budget_paused"] or not report["session"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
