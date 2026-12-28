"""Read-time score enrichment. Portfolio membership and entry facts stay unchanged."""
from datetime import datetime, timedelta, timezone
import math

from app.utils.market_timestamp import parse_market_timestamp
from app.services.growth_coverage import growth_coverage
from app.services.published_score import published_score

SCORE_FIELDS = (
    "overall_score", "growth_score", "quality_score",
    "financial_strength_score", "valuation_score",
)


def with_latest_scores(holdings, cached_rows, now=None):
    now = now or datetime.now(timezone.utc)
    cached = {r["symbol"].upper(): r for r in cached_rows if r.get("symbol")}
    result = []
    for holding in holdings:
        row = dict(holding)
        latest = cached.get(str(row.get("symbol", "")).upper(), {})
        score = published_score(latest) or latest.get("score_json")
        timestamp = parse_market_timestamp(latest.get("score_calculated_at"))
        # The producer writes naive UTC ISO strings. Legacy score timestamps
        # may therefore have no offset, but quote timestamps must not use this fallback.
        if timestamp is None and isinstance(latest.get("score_calculated_at"), str):
            try:
                timestamp = datetime.fromisoformat(latest["score_calculated_at"])
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
            except ValueError:
                timestamp = None
        valid = isinstance(score, dict) and all(
            isinstance(score.get(field), (int, float))
            and not isinstance(score[field], bool)
            and math.isfinite(score[field])
            and 0 <= score[field] <= 100
            for field in SCORE_FIELDS
        )
        if valid and timestamp is not None and timestamp <= now:
            row.update({field: score[field] for field in SCORE_FIELDS})
            row["score_model_version"] = score.get("model_version")
            row.update(growth_coverage(latest.get("metrics_json")))
            row["pillar_input_coverage"] = score.get("pillar_input_coverage", {})
            for field in SCORE_FIELDS[1:]:
                if (row["pillar_input_coverage"].get(field, {}).get("status") == "missing"
                        or (field == "growth_score" and row["growth_input_status"] == "missing")):
                    row[field] = None
            row["score_calculated_at"] = timestamp.isoformat()
            row["score_status"] = "stale" if now - timestamp > timedelta(days=7) else "fresh"
        else:
            # Do not silently replace previously published scores with nulls.
            row.update(growth_coverage(None))
            row["score_calculated_at"] = None
            row["score_status"] = "unverified"
        result.append(row)
    return result

