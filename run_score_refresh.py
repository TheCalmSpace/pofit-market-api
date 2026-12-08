import logging
import sys

logging.basicConfig(level=logging.INFO)
sys.path.insert(0, ".")

from dotenv import load_dotenv
load_dotenv()

from app.services.score_refresh_worker import ScoreRefreshWorker

if __name__ == "__main__":
    worker = ScoreRefreshWorker()
    report = worker.run_multiple_batches()
    print(f"Batches: {report['batches']}, Processed: {report['total_processed']}, Success: {report['total_success']}, Failed: {report['total_failed']}, Runtime: {report['runtime_seconds']}s")
    sys.exit(0 if report['total_failed'] == 0 else 1)
