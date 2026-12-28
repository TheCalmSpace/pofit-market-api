"""Convert normalized metrics into the current versioned POFIT score."""
from app.models.metrics import MetricsResponse
from app.models.score import ScoreResponse, ScoreSummary
from app.services.growth_coverage import growth_coverage
from app.services.score_integrity import MODEL_VERSION, score_components, total_score


class ScoreService:
    MODEL_VERSION = MODEL_VERSION

    def build_score(self, metrics: MetricsResponse) -> ScoreResponse:
        raw = metrics.model_dump()
        values, coverage = score_components(raw)
        return self.from_components(raw, values, coverage)

    @classmethod
    def from_components(cls, metrics, values, coverage):
        overall = total_score(values)
        label = lambda key: ("Unavailable" if coverage[key]["status"] == "missing" else
                            cls._valuation_label(values[key]) if key == "valuation_score" else
                            cls._label(values[key]))
        return ScoreResponse(
            symbol=metrics.get("symbol") or "",
            model_version=cls.MODEL_VERSION,
            overall_score=overall,
            grade=cls._grade(overall),
            **{key: round(value, 2) for key, value in values.items()},
            **growth_coverage(metrics),
            pillar_input_coverage=coverage,
            summary=ScoreSummary(
                growth=label("growth_score"),
                quality=label("quality_score"),
                financial_strength=label("financial_strength_score"),
                valuation=label("valuation_score"),
            ),
        )

    @staticmethod
    def _grade(score: float) -> str:
        if score >= 90:
            return "A+"

        if score >= 80:
            return "A"

        if score >= 70:
            return "B"

        if score >= 60:
            return "C"

        if score >= 50:
            return "D"

        return "F"
    @staticmethod
    def _label(score: float) -> str:
        if score >= 90:
            return "Exceptional"

        if score >= 80:
            return "Strong"

        if score >= 70:
            return "Good"

        if score >= 60:
            return "Average"

        return "Weak"

    @staticmethod
    def _valuation_label(score: float) -> str:
        if score >= 90:
            return "Very Cheap"

        if score >= 80:
            return "Cheap"

        if score >= 60:
            return "Fair"

        if score >= 40:
            return "Expensive"

        return "Very Expensive"
