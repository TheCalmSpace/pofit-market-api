"""Publish only approved, independently reconstructed cumulative India returns.

The scheduler owns acquisition and audit. This read-only in-process snapshot
keeps public requests fast and never exposes legacy portfolio_performance NAVs.
US inception is invalid; it must not become a valid result by removing CPRX.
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


def record_verified_audit(market, result):
    # Fail closed for a non-verified audit, rather than republish old/inaccurate NAV.
    _reports.pop(market, None)
    report = build_verified_report(market, result)
    if report:
        _reports[market] = report


def get_verified_report(market, period):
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
