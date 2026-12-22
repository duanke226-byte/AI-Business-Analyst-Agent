import pytest

from src.business_semantics import FieldSemantic, match_field, normalize_dimension_value


@pytest.mark.parametrize("concept,label,method", [
    ("spend", "spend", "exact"), ("spend", "Spend", "normalized"),
    ("spend", "SPEND", "normalized"), ("spend", "Spending", "alias"),
    ("spend", "Cost", "alias"), ("spend", "花费", "alias"), ("spend", "消耗", "alias"),
    ("impressions", "IMP", "alias"), ("impressions", "Impression", "alias"),
    ("impressions", "impressions", "exact"), ("impressions", "曝光", "alias"),
    ("clicks", "Click", "alias"), ("clicks", "CLICK", "alias"), ("clicks", "点击", "alias"),
    ("media_type", "Media Type", "normalized"), ("media_type", "MEDIA_TYPE", "normalized"),
    ("media_type", "media type", "normalized"), ("media_type", "媒体类型", "alias"),
    ("media_type", " Ｍｅｄｉａ—  Type ", "normalized"),
])
def test_field_match(concept, label, method):
    result = match_field(concept, [FieldSemantic("physical_1", label)])
    assert (result.match_method, result.actual_column, result.original_column) == (
        method, "physical_1", label)
    assert result.confidence == "high"


@pytest.mark.parametrize("labels", [("Spend", "Cost", "SPD"), ("spd", "spd’000"), ("花费", "消耗")])
def test_ambiguity(labels):
    result = match_field("spend", [FieldSemantic(name, name) for name in labels])
    assert result.match_method == "ambiguous" and result.actual_column is None
    assert tuple(c.original_column for c in result.candidates) == labels


def test_units_and_missing_fields():
    assert match_field("brand", []).match_method == "not_found"
    unknown = FieldSemantic("scaled", "spd'000")
    assert unknown.unit is None and match_field("spend", [unknown]).warnings
    confirmed = FieldSemantic("scaled", "spd'000", "thousand USD", "confirmed")
    assert not match_field("spend", [confirmed]).warnings
    with pytest.raises(ValueError):
        FieldSemantic("scaled", "spd'000", None, "confirmed")


def test_dimension_values():
    assert {normalize_dimension_value(s) for s in [" Nars", "NARS ", "nars", "ＮＡＲＳ"]} == {"nars"}
    assert normalize_dimension_value("娜斯") != "nars"
    assert normalize_dimension_value("娜斯", aliases={"娜斯": "nars"}) == "nars"
