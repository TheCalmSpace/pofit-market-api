import argparse
import logging
import sys

logging.basicConfig(level=logging.INFO)
sys.path.insert(0, ".")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the bounded POFIT score refresh worker.")
    parser.parse_args()

    from dotenv import load_dotenv
    load_dotenv()
    from app.services.score_refresh_worker import ScoreRefreshWorker

    worker = ScoreRefreshWorker()
    report = worker.run_multiple_batches()
    print(f"Batches: {report['batches']}, Processed: {report['total_processed']}, Success: {report['total_success']}, Failed: {report['total_failed']}, Runtime: {report['runtime_seconds']}s")
    print(f"Budget paused: {report['budget_exhausted']}")
    # A bounded pause is normal progress; a batch with only genuine failures
    # remains visibly unsuccessful in Actions.
    sys.exit(0 if report['total_failed'] == 0 or report['total_success'] > 0 or report['budget_exhausted'] else 1)
