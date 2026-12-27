from datetime import date
from math import isclose

from app.services.alpha_verified_reconstruction import (
    reconstruct, expected_sessions, session_close, BENCHMARKS,
)


def event(eid, symbol, action, timestamp):
    return {"id": eid, "symbol": symbol, "action": action, "performed_at": timestamp}


def test_india_calendar_includes_special_session_and_holidays_through_2027():
    days = expected_sessions("IN", date(2027, 12, 31))
    assert days[0] == "2026-09-15"
    assert "2026-09-14" not in days
    assert "2026-11-08" in days
    assert "2026-11-10" not in days
    assert "2027-01-26" not in days
    assert "2027-10-29" in days
    assert "2027-12-24" in days
    assert session_close("US", "2026-12-24").hour == 13


def test_original_buy_hold_and_rebalanced_drift_no_hindsight():
    day1, day2, day3, day4 = ["2026-09-15", "2026-09-16", "2026-09-17", "2026-09-18"]
    prices = {
        "^NSEI": dict(zip([day1, day2, day3, day4], [100, 101, 102, 103])),
        "A": dict(zip([day1, day2, day3, day4], [100, 200, 300, 400])),
        "B": dict(zip([day1, day2, day3, day4], [100, 100, 100, 100])),
        "C": {day3: 50, day4: 100},
    }
    events = [
        event(1, "A", "ADD", "2026-09-13T00:00:00+00:00"),
        event(2, "B", "ADD", "2026-09-13T00:00:01+00:00"),
        # After second close; changes take effect at third session close.
        event(3, "B", "REMOVE", "2026-09-16T11:00:00+00:00"),
        event(4, "C", "ADD", "2026-09-16T11:00:01+00:00"),
    ]
    r = reconstruct("IN", date(2026, 9, 18), events, prices, final_holdings={"A", "C"})
    assert r["status"] == "audit_only"
    original = r["original"]["rows"]
    rebalanced = r["rebalanced"]["rows"]
    assert [x["portfolio_nav"] for x in original] == [100, 150, 200, 250]
    assert isclose(rebalanced[-1]["portfolio_nav"], 100 * (400 / 300 + 2))
    assert [x["portfolio_nav"] for x in rebalanced[:3]] == [100, 150, 200]
    assert isclose(rebalanced[-1]["benchmark_nav"], 103)
    assert isclose(rebalanced[-1]["alpha_pp"], rebalanced[-1]["portfolio_nav"] - 103)


def test_missing_holding_does_not_redistribute_weight_and_other_basket_can_calculate():
    end = date(2026, 9, 18)
    days = expected_sessions("IN", end)
    prices = {"^NSEI": {d: 100 for d in days}, "OLD": {d: 100 for d in days[:2]},
              "NEW": {d: 100 for d in days[1:]}}
    events = [event(1, "OLD", "ADD", "2026-09-13T00:00:00+00:00"),
              event(2, "OLD", "REMOVE", "2026-09-16T09:00:00+00:00"),
              event(3, "NEW", "ADD", "2026-09-16T09:00:01+00:00")]
    r = reconstruct("IN", end, events, prices)
    assert r["original"]["status"] == "incomplete"
    assert r["original"]["missing_prices"] == {"OLD": days[2:]}
    assert r["rebalanced"]["status"] == "calculated"
    assert r["rebalanced"]["latest"]["portfolio_nav"] == 100
    del prices["OLD"][days[1]]
    assert reconstruct("IN", end, events, prices)["rebalanced"]["status"] == "incomplete"


def special_prices():
    end = date(2026, 11, 9)
    days = [d for d in expected_sessions("IN", end) if d != "2026-11-08"]
    return end, {"^NSEI": {d: 100 for d in days}, "A": {d: 100 for d in days}}


def test_special_session_gap_does_not_invent_daily_nav():
    end, prices = special_prices()
    events = [event(1, "A", "ADD", "2026-09-13T00:00:00+00:00")]
    r = reconstruct("IN", end, events, prices)
    assert r["status"] == "audit_only" and not r["daily_complete"]
    assert r["omitted_special_sessions"] == ["2026-11-08"]
    assert all(x["date"] != "2026-11-08" for x in r["rebalanced"]["rows"])
    events.append(event(2, "B", "ADD", "2026-11-08T08:00:00+00:00"))
    assert reconstruct("IN", end, events, prices)["reason"] == "membership_event_across_special_session_gap"


def test_missing_regular_benchmark_and_membership_mismatch_block():
    end, prices = special_prices()
    events = [event(1, "A", "ADD", "2026-09-13T00:00:00+00:00")]
    assert reconstruct("IN", end, events, prices, final_holdings={"OTHER"})["reason"] == "membership_mismatch"
    del prices["^NSEI"]["2026-09-16"]
    assert reconstruct("IN", end, events, prices)["reason"] == "missing_benchmark_sessions"


def test_calendar_does_not_guess_beyond_verified_range():
    try:
        expected_sessions("US", date(2028, 1, 3))
    except ValueError:
        pass
    else:
        raise AssertionError("Unverified calendar must be rejected")


def test_scheduled_audit_records_coverage_without_publishing_nav():
    from unittest.mock import patch
    from app import scheduler

    result = {"market": "IN", "status": "audit_only", "daily_complete": False,
              "omitted_special_sessions": ["2026-11-08"],
              "original": {"status": "incomplete", "missing_prices": {"A": ["2026-12-24"]}},
              "rebalanced": {"status": "calculated", "missing_prices": {},
                             "latest": {"portfolio_nav": 101}}}
    with patch.object(scheduler, "AlphaPriceService") as acquire, \
            patch.object(scheduler, "audit_cached_market", return_value=result) as audit, \
            patch.object(scheduler, "_alpha_audit_heartbeat", {}) as heartbeat, \
            patch.object(scheduler, "PerformanceService") as legacy:
        acquire.return_value.refresh_market_prices.return_value = ({}, {})
        scheduler._refresh_and_audit_alpha_prices("IN")
        acquire.return_value.refresh_market_prices.assert_called_once_with("IN")
        audit.assert_called_once_with("IN")
        legacy.assert_not_called()
        assert heartbeat["IN"]["original"]["missing_closes"] == 1
        assert heartbeat["IN"]["rebalanced"] == {"status": "calculated", "missing_closes": 0}
        assert "latest" not in heartbeat["IN"]["rebalanced"]
        assert scheduler.automation_status()["alpha_audits"]["IN"]["checked_at"]
