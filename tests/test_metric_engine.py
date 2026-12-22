import json
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from src.metric_engine import TableScope, calculate_metric, compare_reported
from src.metric_registry import get_metric
from src.query_engine import build_multi_source_connection


@pytest.fixture
def fixture_book(tmp_path):
    path = tmp_path / "synthetic.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE detail(channel, amount, IMP, Click, revenue, CTR);
            INSERT INTO detail VALUES ('A',100,10000,100,250,0.01),
                                      ('B',300,15000,200,550,0.02);
            CREATE TABLE summary(channel, "Reported CPM");
            INSERT INTO summary VALUES ('A',10),('B',21),('All',15);
        """)
    source = {"data_source_id": 42, "name": "synthetic", "cache_path": str(path), "source_type": "workbook",
              "manifest": [{"table_name": "detail", "original_name": "Detail",
                            "columns": [{"sql_name": c, "original_name": "Spend" if c == "amount" else c}
                                        for c in ("channel", "amount", "IMP", "Click", "revenue", "CTR")]},
                           {"table_name": "summary", "original_name": "Summary",
                            "columns": [{"sql_name": c, "original_name": c}
                                        for c in ("channel", "Reported CPM")]}]}
    conn, (info,) = build_multi_source_connection([source])
    with closing(conn):
        yield conn, TableScope.from_source(source, info, "detail"), TableScope.from_source(source, info, "summary")


@pytest.mark.parametrize("name,expected", [("ctr", .012), ("cpm", 16), ("cpc", 4/3), ("roi", 2)])
def test_aggregate(fixture_book, name, expected):
    conn, detail, _ = fixture_book
    result = calculate_metric(conn, get_metric(name), detail)
    assert result.status == "calculated" and result.value == pytest.approx(expected)
    assert result.rows == 2 and result.validation_status == "UNVERIFIABLE"


def test_golden_cpm(fixture_book):
    conn, detail, summary = fixture_book
    def cpm(filters, channel):
        return calculate_metric(conn, get_metric("cpm"), detail, filters=filters,
                                reported_scope=summary, reported_filters={"channel": channel})
    a, b = [cpm({"channel": key}, key) for key in ("A", "B")]
    assert (a.value, a.validation_status) == (10, "MATCH")
    assert (b.value, b.validation_status) == (20, "MISMATCH")
    total = cpm({}, "All")
    assert total.validation_status == "MISMATCH" and total.value == 16
    assert total.comparison.reported == (a.value + b.value) / 2 == 15
    assert total.comparison.absolute_difference == 1 and total.comparison.relative_difference == 1/16
    evidence = json.loads(json.dumps(total.to_dict(), allow_nan=False))
    assert evidence["numerator"] == 400 and evidence["denominator"] == 25000
    assert evidence["source_tables"] == [{"source_id": 42, "table": "detail"}]
    assert evidence["filters"] == {} and evidence["source_columns"]["spend"]["original_column"] == "Spend"
    assert evidence["source_columns"]["spend"]["actual_column"] == "amount"
    assert evidence["reported_source"]["filters"] == {"channel": "All"}


def test_reported_ctr_and_filters(fixture_book):
    conn, detail, _ = fixture_book
    def ctr(channel):
        return calculate_metric(conn, get_metric("ctr"), detail, filters={"channel": channel})
    assert ctr("A").validation_status == "MATCH"
    assert ctr("B").validation_status == "MISMATCH"
    assert ctr("A' OR 1=1 --").status == "unavailable"
    with pytest.raises(ValueError):
        calculate_metric(conn, get_metric("ctr"), detail, filters={"missing": 1})


@pytest.mark.parametrize("rows,status", [
    ([(0, 10)], "calculated"), ([(10, 0)], "undefined"), ([(10, None)], "unavailable"),
    ([(10, 100), (None, 10)], "unavailable"), ([("N/A", 100)], "unavailable"),
    ([], "unavailable"),
])
def test_invalid_operands(rows, status):
    from src.business_semantics import FieldSemantic
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE fact(clicks, impressions)")
        conn.executemany("INSERT INTO fact VALUES (?,?)", rows)
        scope = TableScope(1, "main", "fact", tuple(FieldSemantic(c, c) for c in ("clicks", "impressions")))
        result = calculate_metric(conn, get_metric("ctr"), scope)
    assert result.status == status
    assert result.value == (0 if status == "calculated" else None)


def test_missing_or_ambiguous_operand(fixture_book):
    conn, detail, summary = fixture_book
    assert calculate_metric(conn, get_metric("roi"), summary).status == "unavailable"
    duplicate = replace(detail.columns[0], original_column="SPD")
    scope = replace(detail, columns=(*detail.columns, duplicate))
    result = calculate_metric(conn, get_metric("cpm"), scope)
    assert result.status == "unavailable" and result.source_columns["spend"]["match_method"] == "ambiguous"


def test_tolerance():
    assert compare_reported(0, 0.001, abs_tolerance=.002).status == "MATCH"
    assert compare_reported(100, 101, rel_tolerance=.02).status == "MATCH"
    assert compare_reported(0, 1).relative_difference is None
    assert compare_reported(None, 0).status == "UNVERIFIABLE"
    with pytest.raises(ValueError):
        compare_reported(1, 1, rel_tolerance=-1)


def test_unconfirmed_scale_and_incompatible_confirmed_units(fixture_book):
    conn, detail, _ = fixture_book
    def bind(column):
        if column.actual_column == "amount":
            return replace(column, original_column="spd'000", unit="thousand USD", unit_status="confirmed")
        if column.actual_column == "revenue":
            return replace(column, unit="USD", unit_status="confirmed")
        return column
    bound = replace(detail, columns=tuple(bind(c) for c in detail.columns))
    result = calculate_metric(conn, get_metric("roi"), bound)
    assert result.status == "unavailable" and "conversion required" in result.warnings[-1]
    unconfirmed = replace(detail, columns=tuple(
        replace(c, original_column="spd'000") if c.actual_column == "amount" else c for c in detail.columns))
    assert calculate_metric(conn, get_metric("cpm"), unconfirmed).value is None
