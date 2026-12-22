"""Stage 1 advertising metric contracts. CTR and ROI are returned as ratios."""
from dataclasses import dataclass

from src.business_semantics import normalize_column


@dataclass(frozen=True)
class MetricDefinition:
    metric_id: str
    display_name: str
    aliases: tuple[str, ...]
    required_concepts: tuple[str, str]
    scale: int
    unit: str
    aggregation_rule: str = "ratio_of_sums"
    validation_rules: tuple[str, ...] = ("complete_numeric_pairs", "nonzero_denominator")
    shared_input_scope: bool = True

    @property
    def formula_description(self):
        numerator, denominator = self.required_concepts
        formula = f"SUM({numerator}) / SUM({denominator})"
        return formula if self.scale == 1 else f"{formula} * {self.scale}"


METRICS = {item.metric_id: item for item in (
    MetricDefinition("ctr", "CTR", ("点击率",), ("clicks", "impressions"), 1, "ratio"),
    MetricDefinition("cpm", "CPM", ("千次曝光成本",), ("spend", "impressions"), 1000, "spend unit / 1000 impressions"),
    MetricDefinition("cpc", "CPC", ("单次点击成本",), ("spend", "clicks"), 1, "spend unit / click"),
    MetricDefinition("roi", "ROI", ("投资回报率",), ("revenue", "spend"), 1, "revenue / spend"),
)}


def get_metric(name):
    key = normalize_column(name)
    if key in METRICS:
        return METRICS[key]
    matches = [metric for metric in METRICS.values()
               if key in {normalize_column(label) for label in (metric.display_name, *metric.aliases)}]
    if len(matches) != 1:
        raise KeyError(name)
    return matches[0]
