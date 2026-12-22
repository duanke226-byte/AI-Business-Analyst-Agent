import json
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from golden_workbook import golden_workbook
from src import chat_db
from src.analysis_scope import AnalysisScope
from src.audit_engine import run_audit
from src.business_semantics import FieldSemantic
from src.init_chat_db import init_db
from src.metric_engine import TableScope
from src.query_engine import build_multi_source_connection, quote_identifier
from src.semantic_confirmation import confirm, infer_thousands, propose


@pytest.fixture
def audit(tmp_path):
    path = tmp_path / "golden.db"
    book = golden_workbook()
    with closing(sqlite3.connect(path)) as db:
        for sheet in book:
            rows = iter(sheet.values)
            header = next(rows)
            table = quote_identifier(sheet.title)
            db.execute(f"CREATE TABLE {table} (" + ", ".join(map(quote_identifier, header)) + ")")
            db.executemany(f"INSERT INTO {table} VALUES (" + ",".join("?" for _ in header) + ")", rows)
        db.commit()
    source = {"data_source_id": 1, "cache_path": str(path)}
    conn, (info,) = build_multi_source_connection([source])
    with closing(conn):
        tables = {(1, t): TableScope.from_source(source, info, t) for t in info["tables"]}
        detail = tables[1, "Raw_Data"]
        scope = AnalysisScope(1, ("Raw_Data",), "cpm", 1, "Summary", "Reported CPM",
                              "overall", "overall", "Channel", comparison_filters={"Channel": "Total"},
                              comparable=True, reported_unit="USD")
        spend = confirm(detail, propose(detail, "spend"), "Spend", "USD", 1)
        yield conn, tables, scope, [spend, propose(detail, "impressions")]


def test_decisions(audit):
    conn, tables, _, bound = audit
    assert [c.status for c in bound] == ["USER_CONFIRMED", "AUTO_CONFIRMED"]
    raw = tables[1, "Raw_Data"]
    assert propose(raw, "spend").status == "NEEDS_CONFIRMATION"
    exact = replace(raw, columns=(FieldSemantic("clicks", "clicks"),))
    assert propose(exact, "clicks").status == "AUTO_CONFIRMED"
    inferred = replace(raw, columns=(FieldSemantic("x", "cost", "USD", "inferred"),))
    assert propose(inferred, "spend").status == "NEEDS_CONFIRMATION"
    exceptions = tables[1, "Exceptions"]
    assert propose(exceptions, "spend").candidates == ("SPD", "spd'000")
    assert infer_thousands(conn, exceptions, "SPD", "spd'000")["unit_status"] == "inferred"


@pytest.mark.parametrize("changes,code", [
    ({"grain": "campaign"}, "GRAIN_MISMATCH"),
    ({"comparison_table": "unknown"}, "UNAUTHORIZED_TABLE"),
    ({"dimension_filters": {"Bogus": 1}}, "MISSING_REQUIRED_FIELD"),
    ({"comparable": False}, "SCOPE_UNCONFIRMED"),
    ({"date_field": "Date", "start_date": "2026-02-01", "end_date": "2026-01-01"}, "DATE_RANGE_MISMATCH"),
    ({"date_field": "Date", "start_date": "2026-01-01", "end_date": "2026-01-01"}, "DATE_RANGE_MISMATCH"),
    ({"dimension_filters": {"Channel": "X"}, "comparison_filters": {}}, "EMPTY_SCOPE"),
    ({"comparison_filters": {}}, "GRAIN_MISMATCH"),
    ({"reported_unit": "CNY"}, "UNIT_MISMATCH"),
])
def test_scope_guard(audit, changes, code):
    conn, tables, scope, bound = audit
    result = run_audit(conn, tables, replace(scope, **changes), bound).audit_result
    assert (result.status, result.explanation_code) == ("UNVERIFIABLE", code)


@pytest.mark.parametrize("group,status,code", [
    ("A", "MATCH", "MATCH_WITHIN_TOLERANCE"), ("B", "MISMATCH", "UNKNOWN"),
    ("Total", "MISMATCH", "WEIGHTED_VS_SIMPLE_AVERAGE"),
])
def test_golden(audit, group, status, code):
    conn, tables, scope, bound = audit
    scope = replace(scope, dimension_filters={} if group == "Total" else {"Channel": group},
                    comparison_filters={"Channel": group}, date_field="Date", comparison_date_field="Date",
                    start_date="2026-01-01", end_date="2026-01-01", comparison_start="2026-01-01",
                    comparison_end="2026-01-01")
    record = run_audit(conn, tables, scope, bound)
    result = record.audit_result
    assert result.status == status and result.explanation_code == code
    if group == "Total":
        assert (result.calculated_value, result.reported_value, result.absolute_difference,
                result.relative_difference) == (16, 15, 1, .0625)
        assert result.source_provenance["simple_average"] == 15
        assert json.loads(json.dumps(record.to_dict()))["metric_result"]["numerator"] == 400
        assert run_audit(conn, tables, scope, bound, abs_tolerance=1).audit_result.status == "MATCH"


@pytest.mark.parametrize("value,code", [("zero", "ZERO_DENOMINATOR"), ("missing", "NULL_DATA_PRESENT")])
def test_exception_sheet(audit, value, code):
    conn, tables, scope, _ = audit
    table = tables[1, "Exceptions"]
    scope = replace(scope, tables=("Exceptions",), dimension_filters={"Channel": value},
                    comparison_filters={})
    spend = confirm(table, propose(table, "spend"), "spd'000", "USD", 1000)
    result = run_audit(conn, tables, scope, [spend, propose(table, "impressions")]).audit_result
    assert result.status == "UNVERIFIABLE" and result.explanation_code == code


def test_duplicate_rows(audit):
    conn, tables, scope, bound = audit
    # A separate synthetic connection with an intentionally duplicated fact.
    with closing(sqlite3.connect(":memory:")) as duplicate:
        duplicate.execute("ATTACH ':memory:' AS source_1")
        duplicate.execute("CREATE TABLE source_1.Raw_Data(Channel, Spend, IMP, Click, Date)")
        duplicate.executemany("INSERT INTO source_1.Raw_Data VALUES (?,?,?,?,?)", [("A",1,2,1,None)]*2)
        assert run_audit(duplicate, tables, scope, bound).audit_result.explanation_code == "DUPLICATE_ROWS"


def test_restore_and_isolate(audit, tmp_path):
    record = run_audit(*audit)
    db = tmp_path / "history.db"
    init_db(db)
    init_db(db)
    cid, other = [chat_db.create_conversation(name, db) for name in ("A", "B")]
    sid = chat_db.add_data_source("book", "synthetic", db_path=db)
    chat_db.link_conversation_data_source(cid, sid, db)
    chat_db.save_audit_record(cid, record, db)
    restored, = chat_db.list_audit_records(cid, db)
    assert restored == json.loads(json.dumps(record.to_dict()))
    assert chat_db.list_audit_records(other, db) == []
    with pytest.raises(ValueError):
        chat_db.save_audit_record(other, record, db)
    chat_db.delete_conversation(cid, db)
    assert not chat_db.list_audit_records(cid, db)
