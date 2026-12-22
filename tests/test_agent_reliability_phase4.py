import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import agent, chat_db
from src.query_confirmation import route_query_task
from test_workbook_ui import app


@pytest.fixture
def sources(tmp_path):
    database = tmp_path / "synthetic.db"
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.executescript("""
            CREATE TABLE voucher(posted_on TEXT, dept_code TEXT, reimbursement INTEGER, ceiling INTEGER);
            INSERT INTO voucher VALUES ('2024-04-02','Z9',19,71), ('2025/4/2','Z9',31,81),
              ('2025年4月3日','Z8',0,NULL);
            CREATE TABLE cost_centers(dept_code TEXT, dept_name TEXT);
            INSERT INTO cost_centers VALUES ('Z8','配送二组'), ('Z9','城配'), ('Z10','城配');
            CREATE TABLE invoice(booking_date TEXT, outlay INTEGER, income INTEGER, attribution_days INTEGER);
            INSERT INTO invoice VALUES ('2025-04-01',10,30,14), ('2025-04-06',5,60,28),
              ('2025-04-06',0,4,14), ('2025-04-06',0,17,21), ('2025-04-06',1,NULL,30);
        """)
    return [dict(data_source_id=10, file_hash="synthetic-scope", file_path=str(database), name="synthetic",
                 source_type="workbook", manifest=[dict(table_name=table, original_name=table)
                                                  for table in ("voucher", "invoice")])]


def sql_model(monkeypatch, *sql):
    def response(statement):
        content = json.dumps({"can_answer": True, "sql": statement, "chart": None})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
    request = Mock(side_effect=[response(statement) for statement in sql])
    monkeypatch.setattr(agent, "_call_llm", request)
    return request


def query(question, sources):
    return agent.analyze_multi_source_with_chart(question, sources, retain_rows=True)


def resume(reply, sources, payload):
    return route_query_task(1, reply, "query", sources, [{"chart_payload": payload}], [])


def test_confirm_year_then_reuse_without_guessing_or_cross_source(sources, monkeypatch):
    wrong = "SELECT SUM(reimbursement) FROM source_1.voucher WHERE business_month(posted_on)='2024-04'"
    right = wrong.replace("2024-04", "2025-04")
    request = sql_model(monkeypatch, wrong, right, right)
    question = "四月的报销合计是多少？"
    _, sql, _, pending = query(question, sources)
    assert sql is None and pending["task_pending"]["missing"] == ["year"]
    request.assert_not_called()
    _, sql, _, rejection = resume("2025年", sources, pending)
    assert sql is None and rejection["result_status"]["reason"] == "SCOPE_REJECTED"
    answer, sql, _, accepted = resume("2025年", sources, pending)
    assert sql == right and accepted["query_table"]["rows"] == [[31]]
    assert "2025-04" in answer and accepted["task_closed"]
    completed = [{"sql": sql, "chart_payload": accepted}]
    repeated = route_query_task(1, question, "query", sources, completed, [])
    assert repeated[3]["query_table"]["rows"] == [[31]]
    sources[0]["file_hash"] = "new-revision"
    assert route_query_task(1, question, "query", sources, completed, []) is None
    assert "授权数据源已变化" in resume("2025年", sources, pending)[0]
    assert request.call_count == 3


def test_department_codes_must_be_authorized_and_exact(sources, monkeypatch):
    bad = """SELECT SUM(reimbursement) AS cost FROM source_1.voucher
             WHERE dept_code='Z9' AND business_month(posted_on)='2025-04'"""
    good = bad.replace("'Z9'", "'Z8'")
    request = sql_model(monkeypatch, bad, good)
    _, _, _, payload = query("2025年4月配送部门的成本是多少？", sources)
    assert payload["task_pending"]["entity_options"] == ["Z8", "Z9"]
    request.assert_not_called()
    _, _, _, payload_wrong_code = resume("部门编码为Z10", sources, payload)
    assert payload_wrong_code["task_pending"]["missing"] == ["entity"]
    request.assert_not_called()
    _, sql, _, rejected = resume("部门编码为Z8", sources, payload)
    assert sql is None and rejected["result_status"]["reason"] == "SCOPE_REJECTED"
    answer, sql, _, result = resume("部门编码为Z8", sources, payload)
    assert sql == good and result["query_table"]["rows"] == [[0]]
    assert "`cost` = `0`" in answer


def test_department_same_name_two_codes_remains_ambiguous(sources, monkeypatch):
    sources[0]["manifest"].append(dict(table_name="cost_centers", original_name="cost_centers"))
    request = sql_model(monkeypatch)
    _, _, _, result = query("2025年4月城配部门的成本是多少？", sources)
    assert result["task_pending"]["missing"] == ["entity"]
    assert {"Z9", "Z10"} <= set(result["task_pending"]["entity_options"])
    request.assert_not_called()


def test_ambiguous_attribution_window_requires_reply_and_checks_formula(sources, monkeypatch):
    valid = """SELECT SUM(income) AS attributed_revenue, SUM(outlay) AS ad_spend,
        1.0 * SUM(income)/NULLIF(SUM(outlay),0) AS return_ratio FROM source_1.invoice
        WHERE business_month(booking_date)='2025-04' AND attribution_days=14"""
    request = sql_model(monkeypatch, valid.replace("days=14", "days=28"),
                        valid.replace("1.0 * SUM(income)", "1.0 * (SUM(income)-SUM(outlay))"), valid)
    _, _, _, payload = query("2025年4月的投产比是多少？", sources)
    assert payload["task_pending"]["missing"] == ["ratio", "window"]
    assert payload["task_pending"]["window_options"] == [14, 21, 28, 30]
    request.assert_not_called()
    reply = "采用ROAS，按14天归因，保留零成本记录。"
    _, sql, _, result = resume(reply, sources, payload)
    assert sql is None and result["query_diagnostic"]["stage"] == "业务范围校验失败"
    answer, sql, _, result = resume(reply, sources, payload)
    assert sql and result["query_diagnostic"]["stage"] == "公式校验失败"
    assert "`return_ratio` = 无可用值" in answer
    assert result["query_table"]["rows"] == [[34, 10, None]]
    answer, actual_sql, _, result = resume(reply, sources, payload)
    assert actual_sql == result["derived_lineage"]["sql"] and "_scope_count_1" in actual_sql
    assert result["query_table"]["rows"] == [[34, 10, 3.4]]
    assert "ROAS = 归因收入 ÷ 花费" in answer and "14 天" in answer
    assert "保留零成本记录" in request.call_args.args[0][-1]["content"]


@pytest.mark.parametrize("days, expected", [(21, (17, 0, None)), (30, (None, 1, None))])
def test_missing_values_and_zero_denominator_show_as_unavailable(sources, monkeypatch, days, expected):
    sql_model(monkeypatch, f"""SELECT SUM(income) AS attributed_revenue, SUM(outlay) AS ad_spend,
        1.0 * SUM(income)/NULLIF(SUM(outlay),0) AS return_ratio FROM source_1.invoice
        WHERE business_month(booking_date)='2025-04' AND attribution_days={days}""")
    answer, _, _, result = query(f"2025年4月按{days}天归因计算ROAS", sources)
    assert result["query_table"]["rows"] == [list(expected)]
    assert "`return_ratio` = 无可用值" in answer


def test_cost_and_budget_keep_column_value_associations_without_second_model(sources, monkeypatch):
    request = sql_model(monkeypatch, """SELECT reimbursement AS cost, ceiling AS budget
        FROM source_1.voucher ORDER BY reimbursement DESC""")
    answer, _, _, result = query("列出成本和预算", sources)
    assert "`cost` = `31` · `budget` = `81`" in answer
    assert "`cost` = `0` · `budget` = 无可用值" in answer
    assert result["query_table"]["rows"] == [[31, 81], [19, 71], [0, None]]
    request.assert_called_once()


def test_ambiguous_year_does_not_accept_non_calendar_column(sources, monkeypatch):
    request = sql_model(monkeypatch, """SELECT SUM(reimbursement) FROM source_1.voucher
        WHERE business_month(ceiling)='2025-04'""")
    _, _, _, payload = query("报销统计应该用2024年还是2025年4月？", sources)
    assert payload["task_pending"]["missing"] == ["year"]
    request.assert_not_called()
    _, sql, _, rejected = resume("2025年", sources, payload)
    assert sql is None and rejected["result_status"]["reason"] == "SCOPE_REJECTED"


def test_confirmation_and_final_facts_persist_through_normal_chat(app, sources, monkeypatch):
    cid = app.session_state["active_conversation_id"]
    sid = chat_db.add_data_source("Synthetic", sources[0]["file_path"], source_type="sqlite")
    chat_db.link_conversation_data_source(cid, sid)
    statement = """SELECT SUM(reimbursement) AS cost, SUM(ceiling) AS budget FROM source_1.voucher
        WHERE business_month(posted_on)='2025-04'"""
    request = sql_model(monkeypatch, statement)
    app.chat_input[0].set_value("四月的成本和预算是多少？").run()
    question = chat_db.get_messages(cid)[-1]
    assert "请确认年份" in question["content"] and question["sql"] is None
    request.assert_not_called()
    app.run()
    app.chat_input[0].set_value("2025年").run()
    answer = chat_db.get_messages(cid)[-1]
    assert "`cost` = `31` · `budget` = `81`" in answer["content"]
    assert answer["sql"] == statement and answer["chart_payload"]["query_table"]["rows"] == [[31, 81]]
    assert not app.exception and any(expander.label == "查看SQL" for expander in app.expander)
    request.assert_called_once()
