"""Describe growth input availability without changing the v1 score formula."""
import math

FIELDS = ("revenue_cagr_3y", "eps_cagr_3y", "free_cash_flow_cagr_3y")


def growth_coverage(metrics):
    growth = metrics.get("growth") if isinstance(metrics, dict) else None
    if not isinstance(growth, dict):
        return {"growth_input_status": "unverified", "growth_input_count": None,
                "growth_confidence": "unverified"}
    valid = sum(isinstance(growth.get(f), (int, float))
                and not isinstance(growth[f], bool) and math.isfinite(growth[f])
                for f in FIELDS)
    return {"growth_input_status": "available" if valid == len(FIELDS) else "partial" if valid else "missing",
            "growth_input_count": valid,
            "growth_confidence": ("unavailable", "low", "moderate", "high")[valid]}
