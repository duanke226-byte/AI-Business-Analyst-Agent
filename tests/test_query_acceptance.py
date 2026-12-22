from contextlib import closing
import sqlite3
from unittest.mock import Mock

import pytest

from src import agent, chat_db
from src.month_comparison import compare_month
from src.query_engine import build_multi_source_connection
from src.query_presentation import inferred_chart
from test_query_reliability import mock_plan, source
from test_workbook_ui import app


def test_metadata_repeat_and_query_snapshot(app, source, monkeypatch):
    cid = app.session_state["active_conversation_id"]
    sid = chat_db.add_data_source("合成", source["file_path"], source_type="sqlite")
    chat_db.link_conversation_data_source(cid, sid)
    forbidden = Mock(side_effect=AssertionError("Metadata must not call LLM"))
    monkeypatch.setattr(agent, "_call_llm", forbidden)
    app.run()
    for question in ("介绍一下当前数据源的基本情况", "当前数据源中包含什么？"):
        for _ in range(2):
            app.chat_input[0].set_value(question).run()
            last = chat_db.get_messages(cid)[-1]
            assert last["sql"] is None and last["chart_payload"]["source_metadata"]
    forbidden.assert_not_called()
    sql = "SELECT Channel, Spend FROM source_1.entries WHERE seq <= 3 ORDER BY Spend DESC"
    request = mock_plan(monkeypatch, sql)
    app.chat_input[0].set_value("比较这三个渠道的花费").run()
    last = chat_db.get_messages(cid)[-1]
    assert last["sql"] == sql and last["chart_payload"]["spec"]["type"] == "bar"
    snapshots = last["chart_payload"]["query_snapshot"]["rows"]
    # Changing the fixture after the first response distinguishes replay from a fresh SELECT.
    with closing(sqlite3.connect(source["file_path"])) as db, db:
        db.execute("UPDATE entries SET Spend=0")
    for followup in ("生成表格", "展示完整结果"):
        app.chat_input[0].set_value(followup).run()
        assert chat_db.get_messages(cid)[-1]["chart_payload"]["query_table"]["rows"] == snapshots
    app.chat_input[0].set_value("画图").run()
    assert not app.exception and chat_db.get_messages(cid)[-1]["chart_payload"]["data"] == snapshots
    assert request.call_count == 1
    request = mock_plan(monkeypatch, "SELECT count(*) AS 记录数 FROM source_1.entries")
    app.chat_input[0].set_value("统计当前记录数").run()
    assert app.metric[-1].value == "5" and request.call_count == 1


@pytest.mark.parametrize(("labels", "values", "question", "kind"), [
    (["月份", "spend"], [["2026-01", 12], ["2026-02", 24]], "月度趋势", "line"),
    (["channel", "占比"], [["A", .3], ["B", .7]], "渠道占比", "pie"),
    (["channel", "spend"], [["B", 20], ["A", 10]], "花费排名", "bar"),
])
def test_automatic_chart_types(labels, values, question, kind):
    assert inferred_chart(labels, values, question)["spec"]["type"] == kind


def test_confirmed_profile_roundtrip_and_isolation(tmp_path, source, monkeypatch):
    from src.init_chat_db import init_db
    db = tmp_path / "profiles.db"
    init_db(db)
    first = chat_db.create_conversation("first", db)
    second = chat_db.create_conversation("second", db)
    sid = chat_db.add_data_source("Synthetic", source["file_path"], source_type="sqlite", db_path=db)
    for cid in (first, second):
        chat_db.link_conversation_data_source(cid, sid, db)
    profile = {
        "amounts": {"spend": {"column": "Spend", "original_unit": "千美元", "currency": "USD", "multiplier": 1000}},
        "aliases": {"Channel": {"North Media": ["N. Media"]}},
    }
    chat_db.save_business_profile(first, sid, "entries", profile, db)
    approved, = chat_db.get_conversation_data_sources(first, db)
    unapproved, = chat_db.get_conversation_data_sources(second, db)
    assert "business_profiles" not in unapproved
    conn, _ = build_multi_source_connection([approved], value_semantics=True)
    with closing(conn):
        assert conn.execute("SELECT business_category('N. Media','source_1','entries','Channel')").fetchone()[0] == "north media"
    request = mock_plan(monkeypatch, "SELECT sum(Spend) FROM source_1.entries")
    agent.analyze_multi_source_with_chart("查询花费", [approved])
    prompt = request.call_args_list[0].args[0][0]["content"]
    assert "原始单位 千美元" in prompt and "1000 至 USD" in prompt
    profile["amounts"]["spend"].update(original_unit="美元", multiplier=1)
    chat_db.save_business_profile(first, sid, "entries", profile, db)
    assert chat_db.get_conversation_data_sources(first, db)[0]["business_profiles"]["entries"] == profile


def test_month_fields_expose_different_matching_rows_and_totals(source, monkeypatch):
    with closing(sqlite3.connect(source["file_path"])) as db, db:
        db.execute("ALTER TABLE entries ADD COLUMN CY INTEGER")
        db.execute("ALTER TABLE entries ADD COLUMN MM TEXT")
        db.execute("ALTER TABLE entries ADD COLUMN 月份 TEXT")
        db.execute("UPDATE entries SET CY=2026, MM=CASE WHEN seq<=2 THEN '3月' ELSE '04' END")
        db.execute("UPDATE entries SET 月份=CASE seq WHEN 1 THEN '2026/3' WHEN 2 THEN '2026-04' WHEN 3 THEN '2026年3月' WHEN 4 THEN '03' ELSE NULL END")
    result = compare_month([source], "source_1", "entries", "CY", "MM", "月份", "Spend", "2026-03")
    assert result == {"scope_rows": 5, "matched": [2, 2], "exclusive": [1, 1], "unparsed": [0, 2],
                      "totals": [80.0, 100.0], "numeric_rows": [2, 2], "difference": -20.0}
    filtered = compare_month([source], "source_1", "entries", "CY", "MM", "月份", "Spend",
                             "2026-03", "Channel", "North Media")
    assert filtered["scope_rows"] == 1 and filtered["matched"] == [0, 1]
    request = mock_plan(monkeypatch, "SELECT sum(Spend) FROM source_1.entries WHERE business_month(CY,MM)='2026-03'")
    answer, sql, _, _ = agent.analyze_multi_source_with_chart("2026年3月的花费", [source])
    assert "两种月份口径" in answer and sql is None and request.call_count == 1
