"""Pure scoring inputs shared by ingestion, public scores and cached rankings.

v3 preserves the four weights and v2 growth curve. Missing pillars retain a
zero *contribution* to the fixed-weight total, but are explicitly unavailable
to readers; no weights move to the remaining pillars. Nonpositive valuation
ratios do not measure cheapness. Historical v1/v2 scores are only read.
"""
from copy import deepcopy

from app.services.growth_coverage import FIELDS, valid_growth_input
from app.utils.math_utils import calculate_cagr

MODEL_VERSION = "v3"
EQUITY_BASIS = "exact_fiscal_years"
PILLARS = ("growth_score", "quality_score", "financial_strength_score", "valuation_score")
WEIGHTS = (0.30, 0.30, 0.25, 0.15)


def calibrated_growth_component(cagr):
    if cagr <= 0:
        return 0.0
    if cagr <= 25:
        return cagr * 3.6
    return min(99.99, 100.0 - 250.0 / cagr)


def positive(value, target):
    # Divide first to avoid overflow on unusually large provider values.
    return 0.0 if value <= 0 else min(100.0, value / target * 100)


def inverse(value, ideal, maximum):
    if value <= ideal:
        return 100.0
    if value >= maximum:
        return 0.0
    return (maximum - value) / (maximum - ideal) * 100


def exact_equity_growth(history):
    """Require unique fiscal-year endpoints, independent of row order."""
    if not isinstance(history, dict) or history.get("data_status", "available") != "available":
        return None
    annual = history.get("annual")
    if not isinstance(annual, list):
        return None
    years = {}
    for row in annual:
        if not isinstance(row, dict):
            continue
        year = row.get("year")
        if not isinstance(year, int) or isinstance(year, bool):
            continue
        years[year] = None if year in years else row
    if not years:
        return None
    year = max(years)
    latest, earlier = years.get(year), years.get(year - 3)
    if latest is None or earlier is None:
        return None
    start, end = earlier.get("shareholders_equity"), latest.get("shareholders_equity")
    if not valid_growth_input(start) or not valid_growth_input(end):
        return None
    return calculate_cagr(start, end, 3)


def corrected_cached_metrics(metrics, history=None):
    """Return a copy, never overwrite old financial/score snapshots."""
    if not isinstance(metrics, dict):
        return metrics
    result = deepcopy(metrics)
    strength = result.get("financial_strength")
    if isinstance(strength, dict) and strength.get("equity_growth_basis") != EQUITY_BASIS:
        strength["equity_growth_3y"] = exact_equity_growth(history)
        strength["equity_growth_basis"] = EQUITY_BASIS
    return result


def needs_equity_history(row):
    metrics = row.get("metrics_json")
    strength = metrics.get("financial_strength") if isinstance(metrics, dict) else None
    return isinstance(strength, dict) and strength.get("equity_growth_basis") != EQUITY_BASIS


def score_components(metrics, legacy_version=None):
    """Return unrounded numerical components and per-pillar input counts.

    A legacy mode is used only to check the stored inputs against the old
    version, not to generate or rank new scores. True observed zeroes count
    as inputs; nonpositive valuation ratios are excluded only in v3.
    """
    groups = ("growth", "quality", "financial_strength", "valuation")
    if not isinstance(metrics, dict) or not all(isinstance(metrics.get(k), dict) for k in groups):
        return None
    growth, quality, strength, valuation = (metrics[k] for k in groups)
    gv, qv, fv, vv = [], [], [], []
    for field in FIELDS:
        v = growth.get(field)
        if valid_growth_input(v):
            gv.append(positive(v, 25) if legacy_version == "v1" else calibrated_growth_component(v))
    for field, target in (("average_roe", .25), ("average_profit_margin", 25)):
        v = quality.get(field)
        if valid_growth_input(v):
            qv.append(positive(v, target))
    for field in ("earnings_stability", "revenue_stability"):
        v = quality.get(field)
        if valid_growth_input(v) and (legacy_version or 0 <= v <= 100):
            qv.append(v)
    for field, target in (("cash_to_debt", 3), ("current_ratio", 3), ("equity_growth_3y", 20)):
        v = strength.get(field)
        if valid_growth_input(v):
            fv.append(positive(v, target))
    trend = strength.get("debt_trend")
    if isinstance(trend, str) and trend in ("Decreasing", "Stable", "Increasing"):
        fv.append({"Decreasing": 100, "Stable": 70, "Increasing": 30}[trend])
    for field, ideal, maximum in (("pe", 10, 50), ("peg", 1, 3), ("price_to_book", 2, 10)):
        v = valuation.get(field)
        if valid_growth_input(v) and (legacy_version or v > 0):
            vv.append(inverse(v, ideal, maximum))

    counts = dict(zip(PILLARS, (len(gv), len(qv), len(fv), len(vv))))
    totals = (len(FIELDS), 4, 4, 3)
    coverage = {key: {"count": counts[key], "total": total,
                       "status": "missing" if counts[key] == 0 else
                       "available" if counts[key] == total else "partial"}
                for key, total in zip(PILLARS, totals)}
    values = {key: sum(vals) / len(vals) if vals else 0.0
              for key, vals in zip(PILLARS, (gv, qv, fv, vv))}
    return values, coverage


def total_score(components):
    return round(sum(components[k] * weight for k, weight in zip(PILLARS, WEIGHTS)), 2)
