from datetime import date
from unittest import TestCase
from unittest.mock import patch

from app.services.alpha_verified_reconstruction import reconstruct_us_forward, reconstruct, summarize_audit
from app.services import alpha_verified_reporting as reporting


def fixture(removal_at="2026-12-28T15:00:00+00:00"):
    symbols = [f"S{i:02}" for i in range(14)]
    events = []

    def add(symbol, action, stamp):
        events.append({"id": len(events) + 1, "symbol": symbol,
                       "action": action, "performed_at": stamp})

    for symbol in symbols + ["CPRX"]:
        add(symbol, "ADD", "2026-09-13T12:00:00+00:00")
    # An older CPRX removal must not be used to choose the new baseline.
    add("CPRX", "REMOVE", "2026-09-20T12:00:00+00:00")
    add("OLD", "ADD", "2026-09-20T12:00:00+00:00")
    add("OLD", "REMOVE", "2026-10-02T12:00:00+00:00")
    add("CPRX", "ADD", "2026-10-02T12:00:00+00:00")
    add("CPRX", "REMOVE", removal_at)
    add("NEW", "ADD", removal_at)
    final = symbols + ["NEW"]
    days = ["2026-12-28", "2026-12-29", "2026-12-30"]
    prices = {s: dict(zip(days, [100, 110, 121])) for s in final}
    prices["^IXIC"] = dict(zip(days, [100, 105, 110]))
    return events, prices, final


def compute(events, prices, final, end=date(2026, 12, 29)):
    return reconstruct_us_forward(end, events, prices, final_holdings=final)


class TestUSForward(TestCase):
    def test_valid_separate_period_without_prebaseline_prices(self):
        events, prices, final = fixture()
        result = compute(events, prices, final)
        self.assertEqual(result["baseline_date"], "2026-12-28")
        self.assertEqual(result["initial_holdings"], sorted(final))
        self.assertEqual(result["sessions"], 2)
        self.assertAlmostEqual(result["rebalanced"]["latest"]["portfolio_nav"], 110)
        self.assertAlmostEqual(result["rebalanced"]["latest"]["alpha_pp"], 5)
        self.assertEqual(reconstruct("US", date(2026, 12, 29), events, prices)["status"], "blocked")
        self.assertEqual(summarize_audit({"market": "US", "forward": result})["forward"]["baseline_date"],
                         "2026-12-28")
        report = reporting.build_us_forward_report(result)
        self.assertAlmostEqual(report["portfolio_return"], .10)
        self.assertAlmostEqual(report["benchmark_return"], .05)
        self.assertAlmostEqual(report["alpha"], 5)
        self.assertTrue(report["verified_cumulative"])

    def test_no_removal_or_only_old_removal(self):
        events, prices, final = fixture()
        result = compute(events[:-2], prices, final[:-1] + ["CPRX"])
        self.assertEqual(result["reason"], "awaiting_recorded_cprx_removal")

    def test_one_close_never_publishes_zero(self):
        events, prices, final = fixture()
        result = compute(events, prices, final, date(2026, 12, 28))
        self.assertEqual(result["baseline_date"], "2026-12-28")
        self.assertEqual(result["reason"], "insufficient_calendar_sessions")
        self.assertIsNone(reporting.build_us_forward_report(result))

    def test_after_close_removal_anchors_next_session(self):
        events, prices, final = fixture("2026-12-28T22:00:00+00:00")
        result = compute(events, prices, final, date(2026, 12, 30))
        self.assertEqual(result["baseline_date"], "2026-12-29")
        self.assertAlmostEqual(result["rebalanced"]["latest"]["portfolio_nav"], 110)

    def test_missing_baseline_or_later_price_never_moves_anchor(self):
        for day in ("2026-12-28", "2026-12-29"):
            events, prices, final = fixture()
            del prices["S00"][day]
            result = compute(events, prices, final, date(2026, 12, 30))
            self.assertEqual(result["baseline_date"], "2026-12-28")
            self.assertEqual(result["rebalanced"]["status"], "incomplete")
            self.assertIsNone(reporting.build_us_forward_report(result))

    def test_missing_benchmark_does_not_skip_session(self):
        events, prices, final = fixture()
        del prices["^IXIC"]["2026-12-28"]
        result = compute(events, prices, final)
        self.assertEqual(result["baseline_date"], "2026-12-28")
        self.assertEqual(result["reason"], "missing_benchmark_sessions")

    def test_cprx_reintroduction_not_a_new_baseline(self):
        events, prices, final = fixture()
        stamp = "2026-12-29T15:00:00+00:00"
        for symbol, action in (("NEW", "REMOVE"), ("CPRX", "ADD")):
            events.append({"id": len(events)+1, "symbol": symbol, "action": action, "performed_at": stamp})
        self.assertEqual(compute(events, prices, final[:-1]+["CPRX"])["reason"], "cprx_reintroduced")

    def test_invalid_history_and_wrong_member_count_block(self):
        events, prices, final = fixture()
        self.assertEqual(compute(events[:-1], prices, final[:-1])["reason"], "invalid_forward_membership")
        events.append(dict(events[-1], id=100))
        self.assertEqual(compute(events, prices, final)["reason"], "duplicate_add")

    def test_turnover_uses_execution_close_and_not_new_member_earlier_return(self):
        events, prices, final = fixture()
        for symbol, action in (("NEW", "REMOVE"), ("NEXT", "ADD")):
            events.append({"id": len(events)+1, "symbol": symbol, "action": action,
                           "performed_at": "2026-12-29T15:00:00+00:00"})
        prices["NEXT"] = {"2026-12-29": 10, "2026-12-30": 11}
        result = compute(events, prices, final[:-1]+["NEXT"], date(2026, 12, 30))
        self.assertAlmostEqual(result["rebalanced"]["latest"]["portfolio_nav"], 121)
        del prices["NEW"]["2026-12-29"]
        self.assertIsNone(reporting.build_us_forward_report(
            compute(events, prices, final[:-1]+["NEXT"], date(2026, 12, 30))))

    def test_pending_clears_previous_report_and_never_relabels_inception(self):
        events, prices, final = fixture()
        result = compute(events, prices, final)
        with patch.object(reporting, "_reports", {}):
            reporting.record_verified_audit("US", {"market": "US", "forward": result})
            self.assertTrue(reporting.get_verified_report("US", "verified-forward")["verified_cumulative"])
            self.assertIsNone(reporting.get_verified_report("US", "since-inception")["portfolio_return"])
            reporting.record_verified_audit("US", {"market": "US", "status": "blocked"})
            self.assertIsNone(reporting.get_verified_report("US", "verified-forward")["alpha"])


def test_us_forward_endpoint_preserves_inception_and_percentage_units(monkeypatch):
    from app.routers import alpha
    events, prices, final = fixture()
    result = compute(events, prices, final)
    monkeypatch.setenv("POFIT_AUTOMATION_OWNER", "oracle")
    with patch.object(reporting, "_reports", {}), patch.object(alpha, "perf_repo") as legacy:
        reporting.record_verified_audit("US", {"market": "US", "forward": result})
        summary = alpha.performance("US")
        assert summary["status"] == "not_available"
        assert summary["alpha"] is None
        forward = summary["forward_performance"]
        assert forward == alpha.performance("US", "verified-forward")
        assert abs(forward["portfolio_return"] - 10) < 1e-8
        assert abs(forward["alpha"] - 5) < 1e-8
        report = alpha.alpha_performance_report("US", "verified-forward")
        assert abs(report["portfolio_return"] - .1) < 1e-8
        assert report["period_label"]
        legacy.get_latest.assert_not_called()
