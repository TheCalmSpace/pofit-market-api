"""Queue fairness is deterministic, bounded and does not rely on a schema change."""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from app.services.score_refresh_worker import ScoreRefreshWorker, _fair_due_rows


NOW = datetime(2026, 12, 27, tzinfo=timezone.utc)


def job(symbol, **kw):
    return {"symbol": symbol, "status": "pending", "attempts": 0, **kw}


def select(rows, country, alpha=(), attempted=(), limit=10):
    return [r["symbol"] for r in _fair_due_rows(
        rows, country, alpha, NOW, set(attempted), limit)]


def test_large_india_backlog_cannot_starve_us():
    rows = [job(f"IN{i:04}", created_at="2026-12-08T00:00:00+00:00") for i in range(3000)]
    rows += [job("US1", created_at="2026-12-23T00:00:00+00:00"),
             job("US2", created_at="2026-12-23T00:00:00+00:00")]
    country = {r["symbol"]: "IN" if r["symbol"].startswith("IN") else "US" for r in rows}
    assert select(rows, country, limit=4) == ["IN0000", "US1", "IN0001", "US2"]


def test_least_recently_attempted_market_goes_first():
    rows = [job("OLDIN", status="completed", last_attempt_at=NOW.isoformat()),
            job("IN1"), job("US1")]
    country = {"OLDIN": "IN", "IN1": "IN", "US1": "US"}
    assert select(rows, country, limit=2) == ["US1", "IN1"]


def test_alpha_priority_and_general_fairness_and_due_filters():
    rows = [job("A"), job("B"), job("US1"), job("IN1"),
            job("LOCKED", status="processing"), job("FUTURE",
                next_retry_at=(NOW + timedelta(hours=1)).isoformat()),
            job("INACTIVE"), job("ALREADY")]
    countries = {r["symbol"]: "US" if r["symbol"].startswith("US") or r["symbol"]=="B" else "IN"
                 for r in rows if r["symbol"] != "INACTIVE"}
    assert select(rows, countries, alpha=["A","B"], attempted=["ALREADY"], limit=4) == [
        "A", "IN1", "B", "US1"]


def test_prepared_worker_does_not_fetch_queue_again_and_skips_attempted():
    with patch("app.services.score_refresh_worker._queue_table_exists", return_value=True), \
         patch("app.services.score_refresh_worker.MarketDataService"), \
         patch("app.services.score_refresh_worker.supabase") as db:
        worker = ScoreRefreshWorker()
        worker._queue_rows = {s: job(s) for s in ("IN1","IN2","US1")}
        worker._active_countries = {"IN1":"IN","IN2":"IN","US1":"US"}
        assert worker.get_pending_symbols(2) == ["IN1","US1"]
        worker._attempted_in_run.update(["IN1","US1"])
        assert worker.get_pending_symbols(2) == ["IN2"]
        db.table.assert_not_called()


def test_recent_listing_priority_does_not_change_market_fairness():
    from app.services.score_refresh_worker import _new_listing_priority
    assert _new_listing_priority({"created_at": NOW.isoformat()}, NOW) == 1
    assert _new_listing_priority({"created_at": (NOW - timedelta(days=8)).isoformat()}, NOW) == 5
    assert _new_listing_priority({"created_at": (NOW + timedelta(days=1)).isoformat()}, NOW) == 5
    assert _new_listing_priority({}, NOW) == 5
    rows = [job("INDIAOLD", priority=5), job("INDIANEW", priority=1),
            job("USOLD", priority=5), job("USNEW", priority=1)]
    country = {"INDIAOLD": "IN", "INDIANEW": "IN", "USOLD": "US", "USNEW": "US"}
    assert select(rows, country, limit=4) == ["INDIANEW", "USNEW", "INDIAOLD", "USOLD"]
