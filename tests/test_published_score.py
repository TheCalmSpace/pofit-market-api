"""The same current-version view must work for old and newly calculated source scores."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from app.services.published_score import calibrated_growth_component, published_score
from app.services.score_service import ScoreService
from app.services.score_integrity import MODEL_VERSION, score_components
from app.models.metrics import MetricsResponse
from app.services.alpha_score_view import with_latest_scores


def source_cache(cagr=50, model_version="v1"):
    metrics = MetricsResponse(
        symbol="ABC", growth={"revenue_cagr_3y": cagr},
        quality={"average_roe": .20}, financial_strength={"current_ratio": 2},
        valuation={"pe": 20},
    )
    raw = metrics.model_dump()
    values, coverage = score_components(raw, legacy_version=model_version or "v1")
    score = ScoreService.from_components(raw, values, coverage).model_dump()
    score["model_version"] = model_version
    return {"symbol": "ABC", "score_json": score, "metrics_json": metrics.model_dump(),
            "score_calculated_at": "2026-12-24T00:00:00+00:00"}


def test_curve_is_monotonic_finite_and_differentiates_high_growth():
    values = [calibrated_growth_component(x) for x in [-20, 0, 5, 10, 20, 25, 50, 100, 1e100]]
    assert values == sorted(values)
    assert values[0:2] == [0, 0]
    assert values[2:8] == [18, 36, 72, 90, 95, 97.5]
    assert values[-1] == 99.99


def test_projection_preserves_source_components_timestamps_and_grade():
    cached = source_cache()
    before = deepcopy(cached)
    current = published_score(cached)
    assert current["model_version"] == MODEL_VERSION
    assert current["growth_score"] == 95
    assert abs(current["overall_score"] - (before["score_json"]["overall_score"] - 1.5)) <= .01
    assert current["grade"] == ScoreService._grade(current["overall_score"])
    assert current["quality_score"] == before["score_json"]["quality_score"]
    assert current["financial_strength_score"] == before["score_json"]["financial_strength_score"]
    assert current["valuation_score"] == before["score_json"]["valuation_score"]
    assert cached == before
    assert published_score({"score_json": current}) == current


def test_legacy_unversioned_rows_convert_only_when_reconciled():
    cached = source_cache(model_version=None)
    assert published_score(cached)["model_version"] == MODEL_VERSION
    cached["metrics_json"]["growth"]["revenue_cagr_3y"] = 5
    assert published_score(cached) is None


def test_missing_growth_not_reconstructed_and_true_zero_unchanged():
    missing = source_cache(cagr=None)
    assert published_score(missing)["growth_score"] == 0
    assert published_score(missing)["growth_input_count"] == 0
    zero = source_cache(cagr=0)
    assert published_score(zero)["growth_score"] == 0
    assert published_score(zero)["growth_input_count"] == 1
    for broken in (None, {}, {"growth": None}):
        missing["metrics_json"] = broken
        assert published_score(missing) is None


def test_unverified_nonfinite_or_mismatched_scores_never_rank_as_current():
    for field, value in (("overall_score", 99), ("quality_score", float("inf")),
                         ("growth_score", True), ("model_version", "unknown")):
        cached = source_cache()
        cached["score_json"][field] = value
        assert published_score(cached) is None


def test_alpha_uses_same_projection_without_mutating_entry_data():
    cached = source_cache()
    holdings = [{"symbol": "ABC", "entry_price": 100, "overall_score": 70}]
    before = deepcopy(holdings)
    alpha = with_latest_scores(holdings, [cached], datetime(2026, 12, 27, tzinfo=timezone.utc))[0]
    assert alpha["score_model_version"] == MODEL_VERSION
    assert alpha["overall_score"] == published_score(cached)["overall_score"]
    assert alpha["growth_score"] == 95
    assert alpha["entry_price"] == 100
    assert alpha["score_calculated_at"] == cached["score_calculated_at"]
    assert holdings == before


def test_research_view_uses_same_version_and_does_not_freshen_source():
    from app.models.score import ScoreResponse
    from app.routers.score import _annotate_growth
    cached = source_cache()
    cached["score_calculated_at"] = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    response = ScoreResponse(**{**cached["score_json"], "calculated_at": cached["score_calculated_at"],
                                "data_quality_status": "stale"})
    result = _annotate_growth(response, cached)
    assert result.model_version == MODEL_VERSION
    assert result.overall_score == published_score(cached)["overall_score"]
    assert result.growth_score == 95
    assert result.data_quality_status == "stale"
    assert result.calculated_at == cached["score_calculated_at"]

    missing = source_cache(cagr=None)
    result = _annotate_growth(ScoreResponse(**missing["score_json"]), missing)
    assert result.model_version == MODEL_VERSION
    assert result.growth_score is None
    assert result.growth_input_count == 0
    assert result.summary.growth == "Unavailable"
