from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import MagicMock, patch

from app.services.data_quality import DataQualityAssessor
from app.services.alpha_score_view import SCORE_FIELDS, with_latest_scores


class TestScoreCoverage(TestCase):
    def test_legacy_timestamp_is_not_inferred_from_row_update(self):
        cache = {"score_json": {"overall_score": 68, "model_version": "v1"},
                 "updated_at": datetime.now(timezone.utc).isoformat(),
                 "quote_json": {"current_price": 100}}
        report = DataQualityAssessor.assess_score(cache)
        self.assertEqual(report["status"], "stale")
        self.assertEqual(report["score"], 68)
        self.assertIsNone(report["data_as_of"])
        cache["score_calculated_at"] = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self.assertIsNone(DataQualityAssessor.verified_score_timestamp(cache))

    def test_alpha_view_separates_missing_growth_from_measured_zero(self):
        now = datetime(2026, 12, 27, tzinfo=timezone.utc)
        score = dict.fromkeys(SCORE_FIELDS, 65)
        score["growth_score"] = 0
        row = {"symbol": "ABC", "score_json": score, "score_calculated_at": now.isoformat(),
               "metrics_json": {"growth": {}}}
        holding = {"symbol": "ABC", "entry_price": 100}
        missing = with_latest_scores([holding], [row], now)[0]
        self.assertIsNone(missing["growth_score"])
        self.assertEqual(missing["overall_score"], 65)
        self.assertEqual(missing["growth_input_status"], "missing")
        row["metrics_json"]["growth"]["revenue_cagr_3y"] = 0
        measured = with_latest_scores([holding], [row], now)[0]
        self.assertEqual(measured["growth_score"], 0)
        self.assertEqual(measured["growth_input_status"], "partial")
        self.assertEqual(row["score_json"]["growth_score"], 0)


def test_new_quote_does_not_hide_old_score():
    from app.routers import score
    from app.services.data_quality_gate import DataQualityReport
    now = datetime.now(timezone.utc)
    cache = {"score_json": {"symbol": "ABC", "overall_score": 66, "growth_score": 0},
             "updated_at": now.isoformat(), "quote_json": {"current_price": 100},
             "metrics_json": {"growth": {}}, "score_calculated_at": None}
    gate = DataQualityReport(symbol="ABC", quote_status="fresh", score_status="stale",
                             price_validation_status="VALID", financial_status="VALID",
                             overall_status="REVIEW_REQUIRED", is_scoring_allowed=False)
    with patch.object(score, "stock_data_repo") as repo, patch.object(score, "market_service") as service, \
            patch.object(score.DataQualityGate, "assess", return_value=gate):
        repo.get_score_data.return_value = cache
        result = score.get_score("ABC")
        assert result.overall_score == 66 and result.data_quality_status == "stale"
        assert result.growth_score is None and result.calculated_at is None and result.data_as_of is None
        cache["score_calculated_at"] = (now - timedelta(days=10)).isoformat()
        result = score.get_score("ABC")
        assert result.calculated_at == cache["score_calculated_at"]
        gate.financial_status = "INVALID"
        assert score.get_score("ABC").data_status == "insufficient_data"
        gate.financial_status = "VALID"
        gate.price_validation_status = "INVALID"
        assert score.get_score("ABC").data_status == "insufficient_data"
        service.get_stock.assert_not_called()


def test_deferred_budget_job_keeps_market_queue_position():
    from app.services import score_refresh_worker as mod
    with patch.object(mod, "_queue_table_exists", return_value=True), \
            patch.object(mod, "MarketDataService"), patch.object(mod, "supabase") as db:
        worker = mod.ScoreRefreshWorker()
        old = "2026-09-01T00:00:00+00:00"
        worker._queue_rows = {s: {"symbol": s, "status": "pending", "attempts": 2,
                                  "last_attempt_at": old, "priority": 5} for s in ("A", "B", "C", "D")}
        worker._active_countries = {"A": "IN", "B": "US", "C": "IN", "D": "US"}
        worker.get_pending_symbols = MagicMock(return_value=["A", "B"])
        worker._claim_job = MagicMock(return_value=True)
        worker.market_service.refresh_stock.side_effect = [
            {"score_json": {"overall_score": 60}, "score_calculated_at": "actual"},
            mod.RunEgressLimitError("operation limit"),
        ]
        report = worker.run_batch()
        assert report["success"] == 1 and report["processed"] == 1 and report["run_limit_reached"]
        update = db.table.return_value.update.call_args.args[0]
        assert update["status"] == "pending" and update["attempts"] == 2
        assert update["last_attempt_at"] == old
        assert worker._queue_rows["B"]["last_attempt_at"] == old
        assert worker._queue_rows["A"]["last_attempt_at"] != old
        selected = worker._get_pending_from_queue(2)
        assert selected == ["D", "C"]
