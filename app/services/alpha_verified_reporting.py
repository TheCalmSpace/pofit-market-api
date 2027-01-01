"""Publish only approved, independently reconstructed Alpha price returns.

The scheduler owns acquisition and audit. This read-only in-process snapshot
keeps public requests fast and never exposes legacy portfolio_performance NAVs.
US inception remains invalid; a separate US forward period may start after CPRX exits.
"""
from copy import deepcopy
from calendar import monthrange
from datetime import date, datetime, timezone
from math import isclose, isfinite

from app.services.alpha_verified_reconstruction import BENCHMARKS, session_close

_reports = {}


ROLLING_MONTHS = {"1m": 1, "3m": 3, "6m": 6, "1y": 12}


def _lookback_date(end, months):
    last_date = date.fromisoformat(end)
    year, month = divmod(last_date.year * 12 + last_date.month - 1 - months, 12)
    month += 1
    return date(year, month, min(last_date.day, monthrange(year, month)[1])).isoformat()


def _window(result, period, basket):
    """Use real, aligned closing NAVs; never shorten an advertised period."""
    rows = result.get(basket, {}).get("rows", [])
    if result.get(basket, {}).get("status") != "calculated" or len(rows) < 2:
        return None
    if rows[0].get("date") != result.get("start") or rows[-1].get("date") != result.get("end"):
        return None
    if period in ("since-inception", "verified-forward"):
        first = rows[0]
    else:
        months = ROLLING_MONTHS.get(period)
        if months is None:
            return None
        target = _lookback_date(result["end"], months)
        if target < result["start"]:
            return None
        # Use the last completed close on or before the calendar lookback.
        first = next((row for row in reversed(rows) if row["date"] <= target), None)
    last = rows[-1]
    if first is None or first["date"] >= last["date"]:
        return None
    values = [row.get(k) for row in (first, last) for k in ("portfolio_nav", "benchmark_nav")]
    if not all(isinstance(v, (int, float)) and isfinite(v) and v > 0 for v in values):
        return None
    return {"start": first["date"], "end": last["date"],
            "portfolio_nav": 100 * last["portfolio_nav"] / first["portfolio_nav"],
            "benchmark_nav": 100 * last["benchmark_nav"] / first["benchmark_nav"],
            "holdings_count": last["holdings_count"]}


def _coverage_warning(result, start, original_available=True):
    omitted = [day for day in result.get("omitted_special_sessions", []) if start < day <= result["end"]]
    warnings = []
    if omitted:
        warnings.append("Cumulative price returns are verified across the available closes. "
                        "No daily NAV was invented for the missing special session(s): "
                        + ", ".join(omitted) + ".")
    if result.get("awaiting_through"):
        warnings.append(f"Verified through {result['end']}; closing-price coverage through "
                        f"{result['awaiting_through']} is incomplete.")
    if not original_available:
        warnings.append("Original portfolio comparison is unavailable for this period because its "
                        "closing-price coverage is incomplete. The rebalanced comparison is independently verified.")
    return omitted, " ".join(warnings) or None


def build_verified_report(market, result, period="since-inception"):
    if market != "IN" or result.get("market") != market or result.get("status") != "audit_only":
        return None
    if result.get("price_basis") != "unadjusted_close_price_return":
        return None
    if not result.get("start") or not result.get("end") or result.get("sessions", 0) < 2:
        return None
    if bool(result.get("omitted_special_sessions", [])) == bool(result.get("daily_complete")):
        return None
    rebalanced = _window(result, period, "rebalanced")
    if rebalanced is None:
        return None
    original = _window(result, period, "original")
    if original and (original["start"] != rebalanced["start"] or
                     not isclose(original["benchmark_nav"], rebalanced["benchmark_nav"], abs_tol=1e-9)):
        original = None
    omitted, warning = _coverage_warning(result, rebalanced["start"], original is not None)
    nav, benchmark = rebalanced["portfolio_nav"], rebalanced["benchmark_nav"]
    return {
        "market": market, "period": period, "status": "available",
        "benchmark": BENCHMARKS[market],
        "portfolio_return": nav / 100 - 1,
        "benchmark_return": benchmark / 100 - 1,
        "excess_return": (nav - benchmark) / 100,
        "alpha": nav - benchmark,
        "portfolio_nav": nav,
        "benchmark_nav": benchmark,
        "original_portfolio_return": original["portfolio_nav"] / 100 - 1 if original else None,
        "original_alpha": original["portfolio_nav"] - original["benchmark_nav"] if original else None,
        "original_portfolio_nav": original["portfolio_nav"] if original else None,
        "original_holdings_count": original["holdings_count"] if original else None,
        "holdings_count": rebalanced["holdings_count"],
        "as_of": session_close(market, result["end"]).isoformat(),
        "date_start": rebalanced["start"], "date_end": result["end"],
        "daily_complete": not omitted,
        "omitted_special_sessions": omitted,
        "price_basis": result["price_basis"], "coverage_warning": warning,
        "reason": warning, "verified_cumulative": True,
    }

FORWARD_PERIOD = "verified-forward"
FORWARD_LABEL = "Since verified CPRX-exit close (not since inception)"


def build_us_forward_report(result, period=FORWARD_PERIOD):
    """A separate forward series; never backfill or relabel inception."""
    if (result.get("market") != "US" or result.get("period") != FORWARD_PERIOD
            or result.get("status") != "audit_only" or result.get("daily_complete") is not True
            or result.get("omitted_special_sessions") or result.get("sessions", 0) < 2
            or result.get("price_basis") != "unadjusted_close_price_return"
            or not result.get("baseline_date") or result.get("start") != result["baseline_date"]
            or not result.get("end") or result["end"] <= result["start"]
            or result.get("removal_event_id") is None):
        return None
    window = _window(result, period, "rebalanced")
    if window is None or window["holdings_count"] != 15:
        return None
    nav, benchmark = window["portfolio_nav"], window["benchmark_nav"]
    _, warning = _coverage_warning(result, window["start"])
    label = FORWARD_LABEL if period == FORWARD_PERIOD else "Verified forward trailing return (not since inception)"
    return {
        "market": "US", "period": period, "period_label": label,
        "status": "available", "benchmark": BENCHMARKS["US"],
        "portfolio_return": nav / 100 - 1, "benchmark_return": benchmark / 100 - 1,
        "excess_return": (nav - benchmark) / 100, "alpha": nav - benchmark,
        "portfolio_nav": nav, "benchmark_nav": benchmark, "holdings_count": 15,
        "as_of": session_close("US", result["end"]).isoformat(),
        "date_start": window["start"], "date_end": result["end"],
        "baseline_date": result["baseline_date"], "removal_event_id": result["removal_event_id"],
        "daily_complete": True, "omitted_special_sessions": [],
        "price_basis": result["price_basis"], "verified_cumulative": True,
        "reason": label + (". " + warning if warning else ""), "coverage_warning": warning,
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
RECONSTRUCTED_MONTH = "reconstructed-1m"
RECONSTRUCTED_LABEL = "Reconstructed US Alpha since inception (CPRX excluded; recorded rebalances)"
RECONSTRUCTED_MONTH_LABEL = "Reconstructed US Alpha — 1 month (CPRX excluded; recorded rebalances)"


def build_reconstructed_report(result, period=RECONSTRUCTED_PERIOD):
    """Publish the independently verified counterfactual only under its own label."""
    if period not in (RECONSTRUCTED_PERIOD, RECONSTRUCTED_MONTH):
        return None
    if (result.get("market") != "US" or result.get("period") != RECONSTRUCTED_PERIOD
            or result.get("status") != "calculated" or result.get("hypothetical") is not True
            or result.get("excluded_symbols") != ["CPRX"] or result.get("daily_complete") is not True
            or result.get("price_basis") != "unadjusted_close_price_return"
            or result.get("sessions", 0) < 2 or not result.get("start") or not result.get("end")
            or result.get("holdings_count", 0) < 1
            or result.get("reconstruction_method") != "recorded_rebalances_excluding_cprx"
            or result.get("initial_valid_holdings_count", 0) < 1
            or result.get("initial_holdings_count") != result["initial_valid_holdings_count"] + 1):
        return None
    if period == RECONSTRUCTED_MONTH:
        window = _window(result, "1m", "rebalanced")
        if window is None:
            return None
        original_window = _window(result, "1m", "original")
        if original_window and (original_window["start"] != window["start"]
                or not isclose(original_window["benchmark_nav"], window["benchmark_nav"], abs_tol=1e-9)):
            original_window = None
        nav, benchmark = window["portfolio_nav"], window["benchmark_nav"]
        original = original_window["portfolio_nav"] if original_window else None
        date_start = window["start"]
    else:
        nav, benchmark = result.get("portfolio_nav"), result.get("benchmark_nav")
        original = result.get("original_portfolio_nav")
        date_start = result["start"]
    if not all(isinstance(v, (int, float)) and isfinite(v) and v > 0 for v in (nav, benchmark)):
        return None
    original = original if isinstance(original, (int, float)) and isfinite(original) and original > 0 else None
    label = RECONSTRUCTED_MONTH_LABEL if period == RECONSTRUCTED_MONTH else RECONSTRUCTED_LABEL
    warning = label + (" — hypothetical historical performance, not an actual inception return."
                       if period == RECONSTRUCTED_PERIOD else
                       " — hypothetical historical performance, not an actual portfolio return.")
    if result.get("awaiting_through"):
        warning += f" Verified closes through {result['end']}; awaiting {result['awaiting_through']}."
    return {
        "market": "US", "period": period, "period_label": label,
        "status": "available", "benchmark": BENCHMARKS["US"], "hypothetical": True,
        "excluded_symbols": ["CPRX"], "portfolio_return": nav / 100 - 1,
        "benchmark_return": benchmark / 100 - 1, "alpha": nav - benchmark,
        "excess_return": (nav - benchmark) / 100, "portfolio_nav": nav,
        "benchmark_nav": benchmark, "holdings_count": result["holdings_count"],
        "reconstruction_method": result["reconstruction_method"],
        "initial_valid_holdings_count": result["initial_valid_holdings_count"],
        "original_portfolio_nav": original,
        "original_portfolio_return": original / 100 - 1 if original is not None else None,
        "original_alpha": original - benchmark if original is not None else None,
        "original_holdings_count": result["initial_valid_holdings_count"] if original is not None else None,
        "as_of": session_close("US", result["end"]).isoformat(), "date_start": date_start,
        "date_end": result["end"], "daily_complete": True, "omitted_special_sessions": [],
        "price_basis": result["price_basis"], "verified_cumulative": False,
        "reason": "Reconstructed equal-weight-at-rebalance portfolio using recorded membership changes and "
                  "verified closes. CPRX alone was excluded; later entrants were never backdated. "
                  "The separate verified-forward report remains actual post-repair performance.",
        "coverage_warning": warning,
    }


def build_us_inception_benchmark_report(result, period="since-inception"):
    """Publish the verified index independently of the unavailable portfolio."""
    result = result.get("benchmark_audit", result)
    if not isinstance(result, dict):
        return None
    if (result.get("market") != "US" or result.get("status") != "audit_only"
            or result.get("benchmark") != BENCHMARKS["US"]
            or result.get("price_basis") != "unadjusted_close_price_return"
            or result.get("daily_complete") is not True
            or result.get("omitted_special_sessions") or result.get("sessions", 0) < 2
            or not result.get("start") or not result.get("end")
            or result["end"] <= result["start"]):
        return None
    nav = result.get("benchmark_nav")
    if not isinstance(nav, (int, float)) or not isfinite(nav) or nav <= 0:
        return None
    start = result["start"]
    if period == "1m":
        target = _lookback_date(result["end"], 1)
        rows = result.get("benchmark_rows", [])
        if target < start or not rows or rows[-1]["date"] != result["end"]:
            return None
        anchor = next((row for row in reversed(rows) if row["date"] <= target), None)
        if anchor is None or anchor["date"] >= result["end"]:
            return None
        first = anchor["benchmark_nav"]
        if not isinstance(first, (int, float)) or not isfinite(first) or first <= 0:
            return None
        nav, start = 100 * nav / first, anchor["date"]
    elif period != "since-inception":
        return None
    warning = (f"Index coverage is verified through {result['end']}; "
               f"awaiting complete closes through {result['awaiting_through']}."
               if result.get("awaiting_through") else None)
    return {
        "market": "US", "period": period, "status": "not_available",
        "benchmark": BENCHMARKS["US"], "benchmark_status": "available",
        "coverage_warning": warning,
        "benchmark_only": True, "benchmark_nav": nav,
        "benchmark_return": nav / 100 - 1,
        "portfolio_return": None, "portfolio_nav": None, "alpha": None,
        "excess_return": None, "holdings_count": 0, "verified_cumulative": False,
        "as_of": session_close("US", result["end"]).isoformat(),
        "date_start": start, "date_end": result["end"],
        "price_basis": result["price_basis"],
        "reason": ("Original US portfolio is incomplete: CPRX ceased trading before inception. "
                   if period == "since-inception" else
                   "A full month of verified forward US portfolio history is not yet available. ")
                  + ("The NASDAQ Composite return is independently verified; no historical Alpha is claimed."
                     if period == "since-inception" else
                     "The NASDAQ Composite return is independently verified; no actual Alpha is claimed."),
    }


def record_verified_audit(market, result):
    # Build replacements completely before swapping the public cache. Only
    # independently validated NAVs (or an explicitly dated verified prefix) publish.
    if market == "US":
        forward = result.get("forward", {}) if result.get("market") == "US" else {}
        verified = forward.get("latest_verified", forward)
        reports = {FORWARD_PERIOD: build_us_forward_report(verified) or _pending_forward(forward)}
        benchmark_only = build_us_inception_benchmark_report(result)
        if benchmark_only:
            reports["since-inception"] = benchmark_only
        for period in ROLLING_MONTHS:
            report = build_us_forward_report(verified, period)
            if report:
                reports[period] = report
        if "1m" not in reports:
            monthly_index = build_us_inception_benchmark_report(result, "1m")
            if monthly_index:
                reports["1m"] = monthly_index
        for period in (RECONSTRUCTED_PERIOD, RECONSTRUCTED_MONTH):
            hypothetical = build_reconstructed_report(result.get("reconstructed_inception", {}), period)
            if hypothetical:
                reports[period] = hypothetical
        _reports["US"] = reports
        return
    verified = result.get("latest_verified", result)
    _reports[market] = {period: report
                        for period in ("since-inception", *ROLLING_MONTHS)
                        if (report := build_verified_report(market, verified, period)) is not None}


def get_verified_reports(market, periods):
    snapshot = _reports.get(market, {})
    return [get_verified_report(market, period, snapshot=snapshot) for period in periods]


def get_verified_report(market, period, *, snapshot=None):
    report = (_reports.get(market, {}) if snapshot is None else snapshot).get(period)
    if report is not None:
        return deepcopy(report)
    if market == "US" and period == FORWARD_PERIOD:
        return _pending_forward({})
    if market == "US" and period in (RECONSTRUCTED_PERIOD, RECONSTRUCTED_MONTH):
        return {
            "market": "US", "period": period,
            "period_label": RECONSTRUCTED_MONTH_LABEL if period == RECONSTRUCTED_MONTH else RECONSTRUCTED_LABEL,
            "status": "not_available", "benchmark": BENCHMARKS["US"], "hypothetical": True,
            "excluded_symbols": ["CPRX"], "portfolio_return": None, "benchmark_return": None,
            "alpha": None, "excess_return": None, "as_of": datetime.now(timezone.utc).isoformat(),
            "holdings_count": 0, "reason": "Awaiting verified closes for the reconstructed historical membership.",
            "verified_cumulative": False,
        }
    reason = ("US inception performance is incomplete: the recorded CPRX holding "
              "ceased trading before inception. No verified historical return is available."
              if market == "US" and period == "since-inception" else
              "Verified cumulative India performance is awaiting complete cached-close validation."
              if market == "IN" and period == "since-inception" else
              "Not enough verified trading history for the full requested period."
              if period in ROLLING_MONTHS else
              "The requested period is outside verified portfolio history.")
    return {
        "market": market, "period": period, "status": "not_available",
        "benchmark": BENCHMARKS.get(market), "portfolio_return": None,
        "benchmark_return": None, "excess_return": None, "alpha": None,
        "as_of": datetime.now(timezone.utc).isoformat(), "holdings_count": 0,
        "reason": reason, "verified_cumulative": False,
    }
