"""Cache-only projection from audited v1/v2 inputs to the shared v3 score."""
from app.services.growth_coverage import valid_growth_input
from app.services.score_integrity import (
    MODEL_VERSION, PILLARS, WEIGHTS, calibrated_growth_component,
    corrected_cached_metrics, score_components,
)
from app.services.score_service import ScoreService

PUBLISHED_MODEL_VERSION = MODEL_VERSION
ROUNDING_TOLERANCE = 0.015000001


def _score_number(value):
    return valid_growth_input(value) and 0 <= value <= 100


def published_score(cached):
    """Return one consistent version; never mutate source rows or timestamps."""
    if not isinstance(cached, dict):
        return None
    source = cached.get("score_json")
    if not isinstance(source, dict) or source.get("data_status", "available") != "available":
        return None
    if not all(_score_number(source.get(key)) for key in ("overall_score", *PILLARS)):
        return None
    weighted = sum(source[key] * weight for key, weight in zip(PILLARS, WEIGHTS))
    if abs(source["overall_score"] - weighted) > ROUNDING_TOLERANCE:
        return None
    version = source.get("model_version") or "v1"
    metrics = cached.get("metrics_json")
    if version == MODEL_VERSION:
        # A current producer has already calculated and persisted this version.
        # Lightweight callers without metrics may use the saved result.
        if metrics is not None:
            computed = score_components(metrics)
            if computed is None or any(abs(source[k] - computed[0][k]) > ROUNDING_TOLERANCE for k in PILLARS):
                return None
        return dict(source)
    if version not in ("v1", "v2") or cached.get("score_history_unverified"):
        return None

    legacy = score_components(metrics, legacy_version=version)
    if legacy is None or any(abs(source[k] - legacy[0][k]) > ROUNDING_TOLERANCE for k in PILLARS):
        return None
    corrected = corrected_cached_metrics(metrics, cached.get("financial_history_json"))
    values, coverage = score_components(corrected)
    current = ScoreService.from_components(corrected, values, coverage).model_dump()
    keys = ("overall_score", "grade", "model_version", "summary", "pillar_input_coverage",
            "growth_input_status", "growth_input_count", "growth_confidence", *PILLARS)
    return {**source, **{key: current[key] for key in keys}}
