import pytest

from src.metric_registry import get_metric


@pytest.mark.parametrize("name,formula", [
    ("点击率", "SUM(clicks) / SUM(impressions)"),
    (" ＣＰＭ ", "SUM(spend) / SUM(impressions) * 1000"),
    ("cpc", "SUM(spend) / SUM(clicks)"),
    ("ROI", "SUM(revenue) / SUM(spend)"),
])
def test_definitions(name, formula):
    metric = get_metric(name)
    assert metric.formula_description == formula
    assert metric.unit and metric.validation_rules and metric.aggregation_rule == "ratio_of_sums"


def test_unregistered_metric():
    with pytest.raises(KeyError):
        get_metric("CPUV")
