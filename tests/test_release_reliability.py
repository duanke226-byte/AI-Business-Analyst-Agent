from contextlib import closing
from unittest.mock import Mock

import pytest

from src import agent, business_agent_ui, chat_db
from src.agent_planner import deepseek_request
from src.exceptions import QueryExecutionError, QueryRejectedError
from src.query_engine import build_multi_source_connection
from src.query_reliability import run_query
from test_agent_reliability_phase4 import query, resume, sources, sql_model
from test_bounded_agent import Fake
from test_workbook_ui import app


def test_grouped_return_without_requested_total_stays_partial(sources, monkeypatch):
    statement = """SELECT booking_date, SUM(income) AS attributed_revenue, SUM(outlay) AS ad_spend,
        1.0 * SUM(income)/NULLIF(SUM(outlay),0) AS return_ratio FROM source_1.invoice
        WHERE business_month(booking_date)='2025-04' AND attribution_days=14 GROUP BY booking_date"""
    model = sql_model(monkeypatch, statement, statement)
    answer, sql, _, payload = query("求2025年4月按14天归因的整体ROAS", sources)
    assert sql == payload["derived_lineage"]["sql"] and "缺少已核验的整体" in answer
    assert payload["query_diagnostic"]["stage"] == "部分完成"
    assert payload["result_status"]["metrics"][-1]["available"] is False
    assert len(payload["query_table"]["rows"]) == 2
    _, _, _, grouped = query("2025年4月按14天归因，按记录日期分组求ROAS", sources)
    assert grouped["query_diagnostic"]["stage"] == "部分完成"
    assert grouped["query_table"]["rows"][1][-1] is None  # A zero denominator remains unavailable.
    assert all(metric["metric"] != "overall_return_ratio" for metric in grouped["result_status"]["metrics"])
    assert model.call_count == 2


def test_fx_and_year_first_prompt_then_resume_without_mixing_amounts(sources, monkeypatch):
    model = sql_model(monkeypatch)
    answer, sql, _, payload = query("四月报销合计折算为欧元", sources)
    assert sql is None and all(term in answer for term in ("年份", "汇率", "折算时点"))
    answer, sql, _, payload = resume("2025年", sources, payload)
    assert sql is None and payload["task_pending"]["period"] == "2025-04"
    assert payload["task_pending"]["missing"] == ["fx_rate", "fx_timing"]
    _, sql, _, stopped = resume("汇率为1.25，使用记账日", sources, payload)
    assert sql is None and stopped["business_scope"]["period"] == "2025-04"
    assert stopped["result_status"]["reason"] == "FX_EVIDENCE_UNVERIFIED"
    model.assert_not_called()


def test_verified_compound_sort_repair_preserves_order_and_limits(sources):
    original = ("WITH amounts AS (SELECT dept_code, reimbursement FROM source_1.voucher) "
                "SELECT dept_code, reimbursement FROM amounts UNION ALL SELECT 'All', SUM(reimbursement) FROM amounts "
                "ORDER BY CASE WHEN dept_code='All' THEN 1 ELSE 0 END, dept_code, reimbursement DESC LIMIT 4")
    conn, schema = build_multi_source_connection(sources, value_semantics=True)
    with closing(conn):
        meta = {}
        repaired, rows, columns, _, changed = run_query(conn, original, sources, schema, diagnostics=meta)
        assert changed and repaired.startswith("SELECT * FROM (") and meta["retries"] == 1
        assert rows == [("Z8", 0), ("Z9", 31), ("Z9", 19), ("All", 50)]
        assert columns == ["dept_code", "reimbursement"]
        with pytest.raises(QueryExecutionError):
            run_query(conn, original, sources, schema, validate=lambda _: False)
        with pytest.raises((QueryRejectedError, QueryExecutionError)):
            run_query(conn, original.replace("source_1.voucher", "source_1.cost_centers"), sources, schema)
        distinct = original.replace("UNION ALL", "UNION")
        assert run_query(conn, distinct, sources, schema)[1] == rows


def test_simple_planner_handoff_uses_actual_authorized_chat(app, sources, monkeypatch):
    cid = app.session_state["active_conversation_id"]
    sid = chat_db.add_data_source("Synthetic", sources[0]["file_path"], source_type="sqlite")
    chat_db.link_conversation_data_source(cid, sid)
    plan = dict(task_type="UNSUPPORTED", objective="直接读取记录总数", required_metrics=[],
                source_ids=[sid], steps=[], assumptions=[], clarification_requirements=[])
    planner = Fake([plan])
    monkeypatch.setattr(business_agent_ui, "deepseek_request", planner)
    normal = sql_model(monkeypatch, "SELECT COUNT(*) AS record_count FROM source_1.voucher")
    app.run()
    app.toggle(key=f"planner.enabled.{cid}").set_value(True).run()
    app.chat_input[0].set_value("报销记录是多少？").run()
    reply = chat_db.get_messages(cid)[-1]
    record, = chat_db.list_agent_runs(cid)
    assert record["execution_status"] == "COMPLETED" and record["tool_call_count"] == 0
    assert reply["chart_payload"]["planner_handoff"] == record["run_id"]
    assert reply["chart_payload"]["query_table"]["rows"] == [[3]]
    assert record["llm_usage"]["llm_call_count"] == normal.call_count == 1


def test_handoff_does_not_run_audit_denied_or_exhausted_plans(sources, monkeypatch):
    record = business_agent_ui.AgentRunRecord(1, "报销记录是多少？", "revision")
    record.validated_plan = dict(task_type="SIMPLE_QUERY", source_ids=[10], steps=[], required_metrics=[])
    record.execution_status = "COMPLETED"
    assert business_agent_ui.can_handoff_query(record)
    record.llm_usage["llm_call_count"] = 3
    assert not business_agent_ui.can_handoff_query(record)
    record.llm_usage["llm_call_count"] = 1
    record.user_question = "审计这份报销表"
    assert not business_agent_ui.can_handoff_query(record)
    record.user_question = "报销记录是多少？"
    request = sql_model(monkeypatch, "SELECT * FROM source_1.cost_centers")
    with pytest.raises(QueryRejectedError):
        business_agent_ui.handoff_query(record, sources, [])
    request.assert_called_once()


def test_deepseek_default_and_custom_model_are_shared(monkeypatch):
    client = Mock()
    monkeypatch.setattr(agent, "client", client)
    monkeypatch.delenv("DEEPSEEK_MODEL", raising=False)
    monkeypatch.delenv("DEEPSEEK_THINKING", raising=False)
    agent._call_llm([])
    assert client.chat.completions.create.call_args.kwargs["model"] == "deepseek-flash"
    assert client.chat.completions.create.call_args.kwargs["extra_body"] == {"thinking": {"type": "disabled"}}
    monkeypatch.setenv("DEEPSEEK_MODEL", "custom-chat")
    deepseek_request("system", "prompt", 300)
    opts = client.with_options.return_value.chat.completions.create.call_args.kwargs
    assert opts["model"] == "custom-chat" and "extra_body" not in opts
    client.with_options.assert_called_once_with(max_retries=0)
