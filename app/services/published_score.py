"""Versioned, cache-only POFIT v2 publication.

The stored v1 score is the auditable source. Only its growth calibration
changes; no provider calls, timestamp changes, or database writes are needed.
A mismatched legacy score must never enter a v2 ranking.
"""
from app.services.growth_coverage import FIELDS, valid_growth_input
from app.services.score_service import ScoreService

PUBLISHED_MODEL_VERSION = "v2"
PILLARS = ("growth_score", "quality_score", "financial_strength_score", "valuation_score")
WEIGHTS = (0.30, 0.30, 0.25, 0.15)
# Stored components and totals have already been rounded to two places.
ROUNDING_TOLERANCE = 0.015000001


def _score_number(value):
    return valid_growth_input(value) and 0 <= value <= 100


def calibrated_growth_component(cagr):
    """Monotonic, bounded curve: 25% CAGR -> 90, 50% -> 95."""
    if cagr <= 0:
        return 0.0
    if cagr <= 25:
        return cagr * 3.6
    # A very large outlier must not round back to a perfect 100.
    return min(99.99, 100.0 - 250.0 / cagr)


def published_score(cached):
    """Return a validated v2 score copy, or None if conversion is unverified."""
    if not isinstance(cached, dict):
        return None
    source = cached.get("score_json")
    if not isinstance(source, dict):
        return None
    if source.get("data_status", "available") != "available":
        return None
    if not all(_score_number(source.get(key)) for key in ("overall_score", *PILLARS)):
        return None
    weighted_source = sum(source[key] * weight for key, weight in zip(PILLARS, WEIGHTS))
    if abs(source["overall_score"] - weighted_source) > ROUNDING_TOLERANCE:
        return None
    version = source.get("model_version")
    if version == PUBLISHED_MODEL_VERSION:
        return dict(source)
    if version not in (None, "v1"):
        return None

    metrics = cached.get("metrics_json")
    growth = metrics.get("growth") if isinstance(metrics, dict) else None
    if not isinstance(growth, dict):
        return None
    inputs = [growth[key] for key in FIELDS if valid_growth_input(growth.get(key))]
    v1_growth = sum(min(100.0, max(0.0, v * 4.0)) for v in inputs) / len(inputs) if inputs else 0.0
    if abs(source["growth_score"] - v1_growth) > ROUNDING_TOLERANCE:
        return None

    v2_growth = sum(calibrated_growth_component(v) for v in inputs) / len(inputs) if inputs else 0.0
    result = dict(source)
    result["growth_score"] = round(v2_growth, 2)
    result["overall_score"] = round(
        v2_growth * WEIGHTS[0]
        + sum(source[key] * weight for key, weight in zip(PILLARS[1:], WEIGHTS[1:])), 2
    )
    result["grade"] = ScoreService._grade(result["overall_score"])
    result["model_version"] = PUBLISHED_MODEL_VERSION
    if isinstance(source.get("summary"), dict):
        result["summary"] = {**source["summary"], "growth": ScoreService._label(v2_growth)}
    return result
