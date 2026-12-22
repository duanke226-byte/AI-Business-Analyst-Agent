import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import agent, chat_db, query_semantics
from src.chat_intent import history_sql, route_question
from src.exceptions import QueryExecutionError, QueryRejectedError
from src.query_engine import build_multi_source_connection, source_overview
from src.query_reliability import run_query
from src.query_semantics import business_date
from test_workbook_ui import app


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "media.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
          CREATE TABLE entries(Channel TEXT, 日期 TEXT, Spend REAL, Sales REAL, Revenue REAL, seq INTEGER);
          CREATE TABLE private(data TEXT);
        """)
        db.executemany("INSERT INTO entries VALUES (?,?,?,?,?,?)", [
            ("  North   Media ", "2026/3/2", 30, 10, 40, 1),
            ("NORTH MEDIA", "2026年3月2日", 50, 20, 60, 2),
            ("North Media", "2026-03-03 09:30:00", 70, 40, 90, 3),
            ("North", "03/02/2026", 90, 50, 100, 4),
            ("N. Media", "20260302", 20, 35, 50, 5),
        ])
    return {"file_path": str(path), "name": "合成", "source_type": "workbook", "file_hash": "synthetic",
            "manifest": [{"table_name": "entries", "original_name": "Sheet A", "row_count": 5}]}


def mock_plan(monkeypatch, sql):
    def response(content):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
    call = Mock(side_effect=[response(json.dumps({"can_answer": True, "sql": sql})), response("结果摘要")])
    monkeypatch.setattr(agent, "_call_llm", call)
    return call


def test_authorized_overview_and_read_only(source):
    rows = source_overview([source])
    assert len(rows) == 1 and rows[0][:5] == ("合成", "source_1.entries", "Sheet A", 6, 5)
    assert "Spend (REAL)" in rows[0][5]
    conn, schema = build_multi_source_connection([source], value_semantics=True)
    with closing(conn):
        for sql in ("DELETE FROM source_1.entries", "SELECT * FROM source_1.private",
                    "SELECT load_extension('anything')", "SELECT 1; SELECT 2"):
            with pytest.raises(QueryRejectedError):
                run_query(conn, sql, [source], schema)


def test_empty_repair_keeps_filters_and_original_values(source):
    sql = ("SELECT Channel, seq FROM source_1.entries WHERE Channel = 'north media' "
           "AND date(日期) = '2026-03-02' AND seq <= 2 ORDER BY seq")
    conn, schema = build_multi_source_connection([source], value_semantics=True)
    with closing(conn):
        executed, rows, _, _, repaired = run_query(conn, sql, [source], schema)
        assert repaired and "seq <= 2" in executed and "business_date" in executed
        assert rows == [("  North   Media ", 1), ("NORTH MEDIA", 2)]
        assert run_query(conn, sql, [source], schema, exact_values=True)[1] == []
        assert run_query(conn, sql.replace("seq <= 2", "seq < 1"), [source], schema)[1] == []
        partly_exact = "SELECT seq FROM source_1.entries WHERE Channel = 'North Media' ORDER BY seq"
        assert run_query(conn, partly_exact, [source], schema)[1] == [(1,), (2,), (3,)]
        bare_date = "SELECT seq FROM source_1.entries WHERE 日期 = '2026-03-02' ORDER BY seq"
        assert run_query(conn, bare_date, [source], schema)[1] == [(1,), (2,), (5,)]
        assert run_query(conn, "SELECT 日期 FROM source_1.entries", [source], schema)[1][0] == ("2026/3/2",)
    assert business_date("03/02/2026") is None
    assert business_date("13/02/2026") == "2026-02-13"
    assert business_date("2026-02-30") is None


def test_only_confirmed_scoped_aliases_are_applied(source, tmp_path, monkeypatch):
    config = tmp_path / "aliases.json"
    record = {"file_hash": "synthetic", "table": "entries", "column": "Channel",
              "canonical": "North Media", "variants": ["N. Media"]}
    monkeypatch.setattr(query_semantics, "ALIAS_CONFIG", config)
    sql = ("SELECT seq FROM source_1.entries WHERE business_category(Channel,'source_1','entries','Channel') "
           "= business_category('North Media','source_1','entries','Channel') ORDER BY seq")
    for entries, expected in [([], [(1,), (2,), (3,)]), ([record], [(1,), (2,), (3,), (5,)]),
                              ([record, dict(record, canonical="Other")], [(1,), (2,), (3,)])]:
        config.write_text(json.dumps(entries), encoding="utf-8")
        conn, schema = build_multi_source_connection([source], value_semantics=True)
        with closing(conn):
            assert run_query(conn, sql, [source], schema)[1] == expected


def test_verified_column_repair_and_monetary_concepts(source, monkeypatch):
    request = mock_plan(monkeypatch, "SELECT sum(spending) FROM source_1.entries WHERE seq = 1")
    _, sql, _, _ = agent.analyze_multi_source_with_chart("seq=1 的花费", [source])
    assert sql == 'SELECT sum("Spend") FROM source_1.entries WHERE seq = 1' and request.call_count == 2
    request = mock_plan(monkeypatch, "SELECT sum(Revenue) FROM source_1.entries")
    answer, sql, _, _ = agent.analyze_multi_source_with_chart("计算销售额", [source])
    assert "口径不同" in answer and sql is None and request.call_count == 1


def test_repair_budget_and_security_diagnostic(source):
    conn, schema = build_multi_source_connection([source], value_semantics=True)
    with closing(conn):
        diagnostic = {}
        sql = "SELECT spending, unknown FROM source_1.entries WHERE seq = 1"
        with pytest.raises(QueryExecutionError) as failed:
            run_query(conn, sql, [source], schema, diagnostics=diagnostic)
        assert diagnostic == {"retries": 1}
        assert failed.value.diagnostic["stage"] == "SQL 执行失败"
        assert "unknown" not in repr(failed.value.diagnostic)
        guarded = Mock(return_value=False)
        with pytest.raises(QueryExecutionError):
            run_query(conn, sql, [source], schema, diagnostics=diagnostic, validate=guarded)
        assert diagnostic == {"retries": 0}
        guarded.assert_called_once_with('SELECT "Spend", unknown FROM source_1.entries WHERE seq = 1')
        with pytest.raises(QueryRejectedError) as blocked:
            run_query(conn, "SELECT * FROM source_1.private", [source], schema, diagnostics=diagnostic)
        assert blocked.value.diagnostic["stage"] == "安全校验拒绝" and diagnostic == {"retries": 0}
        assert run_query(conn, "SELECT seq FROM source_1.entries WHERE seq < 0",
                         [source], schema, diagnostics=diagnostic)[1] == []
        assert diagnostic == {"retries": 0}


def test_ordinary_entry_keeps_query_failure_out_of_executed_history(app, source, monkeypatch):
    cid = app.session_state["active_conversation_id"]
    sid = chat_db.add_data_source("Synthetic", source["file_path"], source_type="sqlite")
    chat_db.link_conversation_data_source(cid, sid)
    app.run()
    request = mock_plan(monkeypatch, "SELECT spending, unknown FROM source_1.entries WHERE seq = 1")
    app.chat_input[0].set_value("显示第一个匹配样本").run()
    result = chat_db.get_messages(cid)[-1]
    assert not app.exception and not result["sql"] and request.call_count == 1
    payload = result["chart_payload"]
    assert payload["query_diagnostic"]["stage"] == "SQL 执行失败"
    assert payload["result_status"]["execution"] == "FAILED"
    assert payload["result_status"]["matches"] == "UNKNOWN"
    assert payload["query_diagnostic"]["retries"] == 1
    assert payload["failed_query"]["sql"] == 'SELECT "Spend", unknown FROM source_1.entries WHERE seq = 1'
    assert "unknown" not in result["content"]


@pytest.mark.parametrize(("projection", "predicate", "matches", "reason"), [
    ("Spend", "seq < 0", "EMPTY", "NO_MATCHING_RECORDS"),
    ("SUM(Spend)", "seq < 0", "MATCHED", "NO_USABLE_VALUE"),
    ("SUM(Spend - Spend)", "seq = 1", "MATCHED", None),
    ("COUNT(*)", "seq < 0", "MATCHED", None),
])
def test_nl2sql_status_distinguishes_empty_null_and_zero(source, monkeypatch, projection, predicate, matches, reason):
    mock_plan(monkeypatch, f"SELECT {projection} FROM source_1.entries WHERE {predicate}")
    _, _, _, payload = agent.analyze_multi_source_with_chart(
        "查询数值", [{**source, "data_source_id": 1}], retain_rows=True,
    )
    outcome = payload["result_status"]
    assert outcome["execution"] == "SUCCEEDED"
    assert outcome["matches"] == matches and outcome["match_basis"] == "RETURNED_ROWS"
    assert outcome["metrics"][0]["available"] is (reason is None)
    assert outcome["metrics"][0]["reason"] == reason
    if reason is None:
        assert payload["query_snapshot"]["rows"] == [[0]]


def test_complete_result_uses_actual_rows_and_discloses_cap(source, monkeypatch):
    with closing(sqlite3.connect(source["file_path"])) as db, db:
        db.executemany("INSERT INTO entries(seq) VALUES (?)", ((i,) for i in range(6, 1003)))
    request = mock_plan(monkeypatch, "SELECT seq FROM source_1.entries ORDER BY seq LIMIT 5")
    answer, sql, truncated, payload = agent.analyze_multi_source_with_chart("请列出全部结果", [source])
    assert "1,000" in answer and "LIMIT" not in sql and truncated and request.call_count == 1
    assert payload["query_table"]["rows"] == [[i] for i in range(1, 1001)]
    request = mock_plan(monkeypatch, "SELECT seq FROM source_1.entries WHERE seq <= 2 LIMIT 1")
    _, _, truncated, payload = agent.analyze_multi_source_with_chart("展示完整明细", [source])
    assert not truncated and payload["query_table"]["rows"] == [[1], [2]]


@pytest.mark.parametrize(("question", "intent"), [
    ("有哪些表和字段？", "overview"), ("解释上一轮SQL", "history_sql"),
    ("生成业务分析报告", "report"), ("核对媒体结案表", "audit"), ("查询花费", "query"),
])
def test_intent_routes(question, intent):
    assert route_question(question) == intent


def test_history_planner_sql_keeps_parameters():
    sql = "SELECT x FROM t WHERE y = ?"
    run = {"step_execution_records": [{"sql_queries": [{"sql": sql, "parameters": ["A"]}]}]}
    answer, payload = history_sql([], [run], True)
    assert "条件筛选" in answer and payload["history_sql"] == [{"sql": sql, "parameters": ["A"]}]
    assert history_sql([], [{"step_execution_records": [{}]}], True)[1] is None


def test_overview_and_history_are_local_and_session_scoped(app, source, monkeypatch):
    cid = app.session_state["active_conversation_id"]
    sid = chat_db.add_data_source("合成", source["file_path"], source_type="sqlite")
    chat_db.link_conversation_data_source(cid, sid)
    saved_sql = "SELECT seq FROM source_1.entries WHERE seq = 4"
    chat_db.save_message(cid, "assistant", "已查询", saved_sql)
    request = Mock(side_effect=AssertionError("No model request expected"))
    monkeypatch.setattr(agent, "_call_llm", request)
    app.run()
    app.chat_input[0].set_value("显示数据源概况").run()
    assert not app.exception and app.table
    app.chat_input[0].set_value("解释上一轮SQL").run()
    assert [block.value for block in app.code] == [saved_sql, saved_sql]
    other = chat_db.create_conversation("另一会话")
    app.session_state["active_conversation_id"] = other
    app.run()
    app.chat_input[0].set_value("解释上一轮SQL").run()
    assert not app.exception and not app.code
    request.assert_not_called()
