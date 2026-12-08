"""CLI entry point for score refresh worker."""
import logging
import sys

logging.basicConfig(level=logging.INFO)
sys.path.insert(0, ".")

from dotenv import load_dotenv
load_dotenv()

from app.services.score_refresh_worker import ScoreRefreshWorker

if __name__ == "__main__":
    worker = ScoreRefreshWorker()
    report = worker.run_batch()
    print(f"Processed: {report['processed']}, Success: {report['success']}, Failed: {report['failed']}")
    if report.get("errors"):
        for e in report["errors"]:
            print(f"  ERROR: {e}")
    sys.exit(0 if report["failed"] == 0 else 1)
