"""Publish only approved, independently reconstructed Alpha price returns.

The scheduler owns acquisition and audit. This read-only in-process snapshot
keeps public requests fast and never exposes legacy portfolio_performance NAVs.
US inception remains invalid; a separate US forward period may start after CPRX exits.
"""
from copy import deepcopy
from datetime import datetime, timezone
from math import isfinite

from app.services.alpha_verified_reconstruction import BENCHMARKS, session_close

_reports = {}


def build_verified_report(market, result):
    if market != "IN" or result.get("market") != market or result.get("status") != "audit_only":
        return None
    if result.get("price_basis") != "unadjusted_close_price_return":
        return None
    if not result.get("start") or not result.get("end") or result.get("sessions", 0) < 2:
        return None
    if any(result.get(name, {}).get("status") != "calculated" for name in ("original", "rebalanced")):
        return None
    original = result["original"]["latest"]
    rebalanced = result["rebalanced"]["latest"]
    if any(b.get("date") != result["end"] for b in (original, rebalanced)):
        return None
    numbers = [original["portfolio_nav"], original["benchmark_nav"],
               rebalanced["portfolio_nav"], rebalanced["benchmark_nav"]]
    if not all(isfinite(num) and num > 0 for num in numbers) or numbers[1] != numbers[3]:
        return None
    omitted = result.get("omitted_special_sessions", [])
    if bool(omitted) == bool(result.get("daily_complete")):
        return None
    warning = ("Cumulative price returns are verified across the available closes. "
               "No daily NAV was invented for the missing special session(s): "
               + ", ".join(omitted) + ".") if omitted else None
    return {
        "market": market, "period": "since-inception", "status": "available",
        "benchmark": BENCHMARKS[market],
        "portfolio_return": rebalanced["portfolio_nav"] / 100 - 1,
        "benchmark_return": rebalanced["benchmark_nav"] / 100 - 1,
        "excess_return": (rebalanced["portfolio_nav"] - rebalanced["benchmark_nav"]) / 100,
        "alpha": rebalanced["portfolio_nav"] - rebalanced["benchmark_nav"],
        "portfolio_nav": rebalanced["portfolio_nav"],
        "benchmark_nav": rebalanced["benchmark_nav"],
        "original_portfolio_return": original["portfolio_nav"] / 100 - 1,
        "original_alpha": original["portfolio_nav"] - original["benchmark_nav"],
        "original_portfolio_nav": original["portfolio_nav"],
        "original_holdings_count": original["holdings_count"],
        "holdings_count": rebalanced["holdings_count"],
        "as_of": session_close(market, result["end"]).isoformat(),
        "date_start": result["start"], "date_end": result["end"],
        "daily_complete": result["daily_complete"],
        "omitted_special_sessions": list(omitted),
        "price_basis": result["price_basis"], "coverage_warning": warning,
        "reason": warning, "verified_cumulative": True,
    }


FORWARD_PERIOD = "verified-forward"
FORWARD_LABEL = "Since verified CPRX-exit close (not since inception)"


def build_us_forward_report(result):
    """A separate forward series; never backfill or relabel inception."""
    if (result.get("market") != "US" or result.get("period") != FORWARD_PERIOD
            or result.get("status") != "audit_only" or result.get("daily_complete") is not True
            or result.get("omitted_special_sessions") or result.get("sessions", 0) < 2
            or result.get("price_basis") != "unadjusted_close_price_return"
            or not result.get("baseline_date") or result.get("start") != result["baseline_date"]
            or not result.get("end") or result["end"] <= result["start"]
            or result.get("removal_event_id") is None):
        return None
    basket = result.get("rebalanced", {})
    if basket.get("status") != "calculated":
        return None
    latest = basket.get("latest", {})
    if latest.get("date") != result["end"] or latest.get("holdings_count") != 15:
        return None
    nav, benchmark = latest.get("portfolio_nav"), latest.get("benchmark_nav")
    if not all(isinstance(v, (int, float)) and isfinite(v) and v > 0 for v in (nav, benchmark)):
        return None
    return {
        "market": "US", "period": FORWARD_PERIOD, "period_label": FORWARD_LABEL,
        "status": "available", "benchmark": BENCHMARKS["US"],
        "portfolio_return": nav / 100 - 1, "benchmark_return": benchmark / 100 - 1,
        "excess_return": (nav - benchmark) / 100, "alpha": nav - benchmark,
        "portfolio_nav": nav, "benchmark_nav": benchmark, "holdings_count": 15,
        "as_of": session_close("US", result["end"]).isoformat(),
        "date_start": result["start"], "date_end": result["end"],
        "baseline_date": result["baseline_date"], "removal_event_id": result["removal_event_id"],
        "daily_complete": True, "omitted_special_sessions": [],
        "price_basis": result["price_basis"], "verified_cumulative": True,
        "reason": FORWARD_LABEL,
    }


def _pending_forward(result):
    reasons = {
        "awaiting_recorded_cprx_removal": "Waiting for the recorded CPRX removal in a completed trading session.",
        "awaiting_first_completed_close": "Waiting for the first completed trading-session close after CPRX removal.",
        "insufficient_calendar_sessions": "Waiting for a second completed trading-session close after the fixed baseline.",
        "missing_benchmark_sessions": "Waiting for missing NASDAQ Composite closes in the fixed forward period.",
        "cprx_reintroduced": "CPRX was reintroduced; forward performance is not valid.",
        "invalid_forward_membership": "The forward portfolio does not have 15 eligible holdings at each close.",
    }
    reason = reasons.get(result.get("reason"),
                         "Waiting for complete verified constituent and benchmark closes for the fixed forward period.")
    return {
        "market": "US", "period": FORWARD_PERIOD, "period_label": FORWARD_LABEL,
        "status": "not_available", "benchmark": BENCHMARKS["US"],
        "portfolio_return": None, "benchmark_return": None, "excess_return": None, "alpha": None,
        "as_of": datetime.now(timezone.utc).isoformat(), "holdings_count": 0,
        "reason": reason, "verified_cumulative": False,
        "baseline_date": result.get("baseline_date"), "removal_event_id": result.get("removal_event_id"),
    }


RECONSTRUCTED_PERIOD = "reconstructed-inception"
RECONSTRUCTED_LABEL = "Hypothetical original US basket excluding CPRX (not actual Alpha)"


def build_reconstructed_report(result):
    """Publish the independently verified counterfactual only under its own label."""
    if (result.get("market") != "US" or result.get("period") != RECONSTRUCTED_PERIOD
            or result.get("status") != "calculated" or result.get("hypothetical") is not True
            or result.get("excluded_symbols") != ["CPRX"] or result.get("daily_complete") is not True
            or result.get("price_basis") != "unadjusted_close_price_return"
            or result.get("sessions", 0) < 2 or not result.get("start") or not result.get("end")
            or result.get("holdings_count", 0) < 1
            or result.get("initial_holdings_count") != result["holdings_count"] + 1):
        return None
    nav, benchmark = result.get("portfolio_nav"), result.get("benchmark_nav")
    if not all(isinstance(v, (int, float)) and isfinite(v) and v > 0 for v in (nav, benchmark)):
        return None
    return {
        "market": "US", "period": RECONSTRUCTED_PERIOD, "period_label": RECONSTRUCTED_LABEL,
        "status": "available", "benchmark": BENCHMARKS["US"], "hypothetical": True,
        "excluded_symbols": ["CPRX"], "portfolio_return": nav / 100 - 1,
        "benchmark_return": benchmark / 100 - 1, "alpha": nav - benchmark,
        "excess_return": (nav - benchmark) / 100, "portfolio_nav": nav,
        "benchmark_nav": benchmark, "holdings_count": result["holdings_count"],
        "as_of": session_close("US", result["end"]).isoformat(), "date_start": result["start"],
        "date_end": result["end"], "daily_complete": True, "omitted_special_sessions": [],
        "price_basis": result["price_basis"], "verified_cumulative": False,
        "reason": "Counterfactual buy-and-hold of original valid constituents, equally weighted at inception. "
                  "CPRX was excluded because it ceased trading before inception; no replacement was backdated.",
        "coverage_warning": RECONSTRUCTED_LABEL,
    }


def record_verified_audit(market, result):
    # Fail closed for a non-verified audit, rather than republish old/inaccurate NAV.
    _reports.pop(market, None)
    if market == "US":
        forward = result.get("forward", {}) if result.get("market") == "US" else {}
        _reports["US:verified-forward"] = build_us_forward_report(forward) or _pending_forward(forward)
        _reports.pop("US:reconstructed-inception", None)
        hypothetical = build_reconstructed_report(result.get("reconstructed_inception", {}))
        if hypothetical:
            _reports["US:reconstructed-inception"] = hypothetical
        return
    report = build_verified_report(market, result)
    if report:
        _reports[market] = report


def get_verified_report(market, period):
    if market == "US" and period == FORWARD_PERIOD:
        return deepcopy(_reports.get("US:verified-forward") or _pending_forward({}))
    if market == "US" and period == RECONSTRUCTED_PERIOD:
        return deepcopy(_reports.get("US:reconstructed-inception") or {
            "market": "US", "period": RECONSTRUCTED_PERIOD, "period_label": RECONSTRUCTED_LABEL,
            "status": "not_available", "benchmark": BENCHMARKS["US"], "hypothetical": True,
            "excluded_symbols": ["CPRX"], "portfolio_return": None, "benchmark_return": None,
            "alpha": None, "excess_return": None, "as_of": datetime.now(timezone.utc).isoformat(),
            "holdings_count": 0, "reason": "Awaiting complete verified original-basket closes.",
            "verified_cumulative": False,
        })
    if market == "IN" and period == "since-inception" and market in _reports:
        return deepcopy(_reports[market])
    reason = ("US inception performance is incomplete: the recorded CPRX holding "
              "ceased trading before inception. No verified historical return is available."
              if market == "US" else
              "Verified cumulative India performance is awaiting complete cached-close validation."
              if period == "since-inception" else
              "Only the verified since-inception cumulative India return is published.")
    return {
        "market": market, "period": period, "status": "not_available",
        "benchmark": BENCHMARKS.get(market), "portfolio_return": None,
        "benchmark_return": None, "excess_return": None, "alpha": None,
        "as_of": datetime.now(timezone.utc).isoformat(), "holdings_count": 0,
        "reason": reason, "verified_cumulative": False,
    }
