"""The dashboard contract is tested for both markets, not one at a time."""
from datetime import date
from math import isclose
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import alpha
from app.services import alpha_verified_reporting as reporting
from app.services.alpha_verified_reconstruction import (
    expected_sessions, independent_us_benchmark, reconstruct,
    reconstruct_us_forward, reconstruct_us_inception_without_cprx,
)


def fixture(market, end):
    days = [d for d in expected_sessions(market, end) if d != "2026-11-08"]
    symbols = [f"{market}{i}" for i in range(14)]
    initial = symbols + (["CPRX"] if market == "US" else ["INLAST"])
    events = [{"id": i, "symbol": s, "action": "ADD", "performed_at": "2026-09-13T12:00:00Z"}
              for i, s in enumerate(initial, 1)]
    if market == "US" and end >= date(2026, 12, 28):
        events += [
            {"id": 16, "symbol": "CPRX", "action": "REMOVE", "performed_at": "2026-12-27T12:00:00Z"},
            {"id": 17, "symbol": "USNEW", "action": "ADD", "performed_at": "2026-12-27T12:00:00Z"},
        ]
    index = "^IXIC" if market == "US" else "^NSEI"
    stock_path = {d: 100 if d < "2026-11-30" else 110 if d < "2026-12-30" else 121 for d in days}
    index_path = {d: 100 if d < "2026-11-30" else 105 if d < "2026-12-30" else 110.25 for d in days}
    prices = {index: index_path, **{s: dict(stock_path) for s in initial if s != "CPRX"}}
    if market == "US":
        prices["USNEW"] = {d: v for d, v in stock_path.items() if d >= "2026-12-28"}
    result = reconstruct(market, end, events, prices)
    if market == "US":
        result["benchmark_audit"] = independent_us_benchmark(days, index_path)
        result["forward"] = reconstruct_us_forward(end, events, prices)
        result["reconstructed_inception"] = reconstruct_us_inception_without_cprx(result, events, prices)
    return result


def test_dashboard_bundle_both_markets_actual_and_reconstructed_are_distinct():
    app = FastAPI()
    app.include_router(alpha.router)
    with patch.object(reporting, "_reports", {}), patch.object(alpha, "coordinated_automation", return_value=True):
        for market in ("IN", "US"):
            reporting.record_verified_audit(market, fixture(market, date(2026, 12, 30)))
        with TestClient(app) as client:
            india = {r["period"]: r for r in client.get("/alpha/performance-periods?market=IN").json()}
            usa = {r["period"]: r for r in client.get("/alpha/performance-periods?market=US").json()}
            for market, rows, index in [("IN", india, "^NSEI"), ("US", usa, "^IXIC")]:
                assert rows["1m"]["market"] == market and rows["1m"]["benchmark"] == index
                assert rows["1m"]["date_start"] == "2026-11-30"
                assert rows["1m"]["date_end"] == "2026-12-30"
                assert isclose(rows["1m"]["benchmark_return"], .05)
                assert rows["6m"]["status"] == rows["1y"]["status"] == "not_available"
            assert india["1m"]["status"] == india["since-inception"]["status"] == "available"
            assert isclose(india["1m"]["portfolio_return"], .10)
            assert isclose(india["1m"]["excess_return"], .05)
            assert india["1m"]["verified_cumulative"] is True
            assert "reconstructed-1m" not in india
            assert usa["1m"]["status"] == usa["since-inception"]["status"] == "not_available"
            assert usa["1m"]["benchmark_only"] and usa["since-inception"]["benchmark_only"]
            assert usa["1m"]["portfolio_return"] is None and usa["since-inception"]["alpha"] is None
            for period in ("reconstructed-1m", "reconstructed-inception"):
                row = usa[period]
                assert row["status"] == "available" and row["hypothetical"] is True
                assert row["verified_cumulative"] is False and row["excluded_symbols"] == ["CPRX"]
                assert row["period_label"] and "hypothetical" in row["coverage_warning"]
                assert row["reconstruction_method"] == "recorded_rebalances_excluding_cprx"
            assert usa["reconstructed-1m"]["date_start"] == "2026-11-30"
            assert isclose(usa["reconstructed-1m"]["portfolio_return"], .10)
            assert isclose(usa["reconstructed-1m"]["benchmark_return"], .05)
            assert isclose(usa["reconstructed-1m"]["excess_return"], .05)
            assert usa["verified-forward"]["date_start"] == "2026-12-28"
            assert usa["verified-forward"]["verified_cumulative"] is True
            # Summary endpoint uses percentages; report/bundle uses fractions.
            summary = client.get("/alpha/performance?market=US&period=reconstructed-1m").json()
            assert summary["hypothetical"] and isclose(summary["portfolio_return"], 10)
            assert isclose(summary["alpha"], 5)
            assert client.get("/alpha/performance-report?market=US&period=reconstructed-1m").json() == usa["reconstructed-1m"]


def test_reconstruction_does_not_shorten_month_or_hide_independent_benchmark():
    with patch.object(reporting, "_reports", {}):
        short = fixture("US", date(2026, 9, 30))
        reporting.record_verified_audit("US", short)
        assert reporting.get_verified_report("US", "reconstructed-inception")["status"] == "available"
        assert reporting.get_verified_report("US", "reconstructed-1m")["status"] == "not_available"
        full = fixture("US", date(2026, 12, 30))
        full["reconstructed_inception"] = {"status": "blocked"}
        reporting.record_verified_audit("US", full)
        assert reporting.get_verified_report("US", "reconstructed-1m")["status"] == "not_available"
        benchmark = reporting.get_verified_report("US", "1m")
        assert benchmark["benchmark_only"] and isclose(benchmark["benchmark_return"], .05)
        assert benchmark["portfolio_return"] is None


def test_actual_full_month_takes_priority_after_forward_history_accumulates():
    with patch.object(reporting, "_reports", {}):
        reporting.record_verified_audit("US", fixture("US", date(2027, 2, 1)))
        actual = reporting.get_verified_report("US", "1m")
        assert actual["status"] == "available"
        assert actual["verified_cumulative"] is True and not actual.get("hypothetical")
        assert actual["date_start"] == "2026-12-31"
        assert reporting.get_verified_report("US", "reconstructed-1m")["hypothetical"]
