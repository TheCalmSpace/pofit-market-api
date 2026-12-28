"""Global scoring integrity: the same cached inputs publish the same model."""
from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.models.financial_history import FinancialHistoryResponse
from app.models.financials import FinancialsResponse
from app.models.metrics import MetricsResponse
from app.models.score import ScoreResponse
from app.services.alpha_score_view import with_latest_scores
from app.services.metrics_service import MetricsService
from app.services.published_score import published_score
from app.services.score_integrity import (
    EQUITY_BASIS, MODEL_VERSION, PILLARS, corrected_cached_metrics,
    exact_equity_growth, score_components,
)
from app.services.score_service import ScoreService


def cache_for(symbol, version="v1", history=None, **kwargs):
    raw = MetricsResponse(symbol=symbol, growth={}, quality={},
                          financial_strength={}, valuation={}).model_dump()
    for group, fields in kwargs.items():
        raw[group].update(fields)
    values, coverage = score_components(raw, legacy_version=version)
    source = ScoreService.from_components(raw, values, coverage).model_dump()
    source["model_version"] = version
    return {"symbol": symbol, "score_json": source, "metrics_json": raw,
            "financial_history_json": history,
            "score_calculated_at": "2026-12-24T00:00:00+00:00"}


@pytest.mark.parametrize("symbol", ["RELIANCE.NS", "AAPL"])
@pytest.mark.parametrize("version", ["v1", "v2"])
def test_nonpositive_valuation_is_not_cheap_and_source_preserved(symbol, version):
    cached = cache_for(symbol, version, valuation={"pe": 50, "peg": -2, "price_to_book": -1})
    old = deepcopy(cached)
    assert cached["score_json"]["valuation_score"] == 66.67
    result = published_score(cached)
    assert result["model_version"] == MODEL_VERSION
    assert result["valuation_score"] == 0
    assert result["pillar_input_coverage"]["valuation_score"] == {"count": 1, "total": 3, "status": "partial"}
    assert result["overall_score"] == 0
    assert cached == old


def test_positive_ratio_and_true_zero_vs_missing_pillars():
    cached = cache_for("AAPL", growth={"revenue_cagr_3y": -10},
                       valuation={"pe": 0, "peg": -2, "price_to_book": -1},
                       quality={"average_roe": 0})
    result = published_score(cached)
    assert result["growth_score"] == result["quality_score"] == result["valuation_score"] == 0
    assert result["pillar_input_coverage"]["growth_score"]["status"] == "partial"
    assert result["pillar_input_coverage"]["quality_score"]["status"] == "partial"
    assert result["pillar_input_coverage"]["valuation_score"]["status"] == "missing"
    assert result["pillar_input_coverage"]["financial_strength_score"]["status"] == "missing"
    from app.routers.score import _annotate_growth
    public = _annotate_growth(ScoreResponse(**cached["score_json"]), cached)
    assert public.growth_score == public.quality_score == 0
    assert public.valuation_score is None and public.financial_strength_score is None
    assert public.summary.valuation == "Unavailable"
    assert "valuation_score_inputs" in public.unavailable_metrics
    row = with_latest_scores([{"symbol": "AAPL", "entry_price": 100}], [cached],
                             datetime(2026, 12, 28, tzinfo=timezone.utc))[0]
    assert row["valuation_score"] is None
    assert row["growth_score"] == 0
    assert row["entry_price"] == 100


def history(*rows):
    return {"data_status": "available", "symbol": "ABC", "annual": [
        {"year": year, "shareholders_equity": equity} for year, equity in rows
    ]}


def test_equity_requires_exact_years_and_unique_endpoints():
    assert exact_equity_growth(history((2022, 100), (2025, 133.1))) == 10
    assert exact_equity_growth(history((2025, 133.1), (2024, 120), (2021, 100))) is None
    assert exact_equity_growth(history((2025, 133.1), (2022, 100), (2022, 99))) is None
    assert exact_equity_growth(history((2025, 133.1), (2022, -100))) is None


def test_legacy_and_fresh_producer_agree_on_corrected_equity():
    h = history((2025, 133.1), (2024, 120), (2022, 100), (2021, 70))
    cached = cache_for("RELIANCE.NS", history=h,
                       financial_strength={"current_ratio": 1.5, "equity_growth_3y": 23})
    old = deepcopy(cached)
    corrected = corrected_cached_metrics(cached["metrics_json"], h)
    assert corrected["financial_strength"]["equity_growth_3y"] == 10
    assert corrected["financial_strength"]["equity_growth_basis"] == EQUITY_BASIS
    projected = published_score(cached)
    fresh = ScoreService().build_score(MetricsResponse(**corrected)).model_dump()
    assert all(projected[k] == fresh[k] for k in ("overall_score", *PILLARS))
    assert projected["financial_strength_score"] == 50
    assert cached == old
    assert published_score({"score_json": fresh, "metrics_json": corrected}) == fresh
    missing_history = {**cached, "financial_history_json": None}
    assert published_score(missing_history)["pillar_input_coverage"]["financial_strength_score"]["count"] == 1
    assert published_score({**cached, "score_history_unverified": True}) is None


def test_metrics_producer_sets_verified_basis_even_for_missing_exact_years():
    h = FinancialHistoryResponse(**history((2021, 100), (2025, 133.1), (2024, 120), (2023, 110)))
    financials = FinancialsResponse(symbol="ABC", company_name="ABC")
    result = MetricsService._build_financial_strength(h, financials)
    assert result.equity_growth_3y is None
    assert result.equity_growth_basis == EQUITY_BASIS


def test_legacy_other_pillar_mismatch_is_not_relabelled_as_current():
    cached = cache_for("AAPL", valuation={"pe": 20})
    cached["metrics_json"]["valuation"]["pe"] = 50
    assert published_score(cached) is None


def test_fixed_weights_no_redistribution_for_missing_pillars():
    raw = MetricsResponse(symbol="AAPL", growth={}, quality={"average_roe": .25},
                          financial_strength={}, valuation={})
    score = ScoreService().build_score(raw)
    assert score.model_version == MODEL_VERSION
    assert score.quality_score == 100
    assert score.overall_score == 30
    assert score.summary.growth == "Unavailable"


@patch("app.repositories.stock_data_repository.supabase")
def test_repository_fetches_only_legacy_histories_and_checks_generation(mock_supabase):
    from app.repositories.stock_data_repository import StockDataRepository
    row = cache_for("OLD", financial_strength={"equity_growth_3y": 10})
    current = cache_for("NEW", financial_strength={"equity_growth_basis": EQUITY_BASIS})
    row.pop("financial_history_json")
    h = history((2025, 133.1), (2022, 100))
    query = MagicMock()
    query.or_.return_value.execute.return_value.data = [row, current]
    history_query = MagicMock()
    history_query.in_.return_value.execute.return_value.data = [
        {"symbol": "OLD", "financial_history_json": h,
         "score_calculated_at": row["score_calculated_at"], "updated_at": None}
    ]
    mock_supabase.table.return_value.select.side_effect = [query, history_query]
    result = StockDataRepository().get_many_for_top_picks(["OLD", "NEW"])
    history_query.in_.assert_called_once_with("symbol", ["OLD"])
    assert result[0]["financial_history_json"] == h
    assert "score_history_unverified" not in result[0]

@patch("app.repositories.stock_data_repository.supabase")
def test_legacy_metrics_fetch_same_row_evidence_without_affecting_current_fast_path(mock_supabase):
    from app.repositories.stock_data_repository import StockDataRepository
    old = cache_for("OLD", financial_strength={"equity_growth_3y": 10})
    h = history((2025, 133.1), (2022, 100))
    first = MagicMock()
    first.eq.return_value.limit.return_value.execute.return_value.data = [
        {"symbol": "OLD", "metrics_json": old["metrics_json"]}]
    second = MagicMock()
    second.eq.return_value.limit.return_value.execute.return_value.data = [
        {"symbol": "OLD", "metrics_json": old["metrics_json"], "financial_history_json": h}]
    mock_supabase.table.return_value.select.side_effect = [first, second]
    result = StockDataRepository().get_research_section("OLD", "metrics_json")
    assert result["financial_history_json"] == h
    assert mock_supabase.table.return_value.select.call_count == 2

@patch("app.repositories.stock_data_repository.supabase")
def test_concurrent_newer_history_is_not_combined_with_old_score(mock_supabase):
    from app.repositories.stock_data_repository import StockDataRepository
    row = cache_for("OLD", financial_strength={"equity_growth_3y": 10})
    row.pop("financial_history_json")
    query, evidence = MagicMock(), MagicMock()
    query.or_.return_value.execute.return_value.data = [row]
    evidence.in_.return_value.execute.return_value.data = [
        {"symbol": "OLD", "score_calculated_at": "2026-12-25T00:00:00+00:00",
         "financial_history_json": history((2025, 133.1), (2022, 100))}]
    mock_supabase.table.return_value.select.side_effect = [query, evidence]
    [result] = StockDataRepository().get_many_for_top_picks(["OLD"])
    assert result["score_history_unverified"] is True
    assert published_score(result) is None
