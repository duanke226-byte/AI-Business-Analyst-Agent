from io import BytesIO
import json
import pytest

from golden_workbook import golden_workbook
from src import business_agent_ui as ui, chat_db
from test_bounded_agent import Fake, plan, step
from test_workbook_ui import app, confirm


def test_business_prompt_pause_resume_and_fast_path(app, monkeypatch):
    # Exercise the regular chat through its actual app entry point.
    import src.agent
    stream = BytesIO()
    golden_workbook().save(stream)
    app.file_uploader[0].upload("Golden.xlsx", stream.getvalue()).run()
    app.multiselect[0].set_value([0, 1]).run()
    confirm(app).click().run()
    cid = app.session_state["active_conversation_id"]
    source, = chat_db.get_conversation_data_sources(cid)
    sid = source["data_source_id"]
    table = source["manifest"][0]["table_name"]
    sql = f'SELECT Channel, Spend FROM source_1."{table}" ORDER BY Spend DESC LIMIT 1'
    legacy = Fake([json.dumps({"can_answer": True, "sql": sql, "chart": None})])
    legacy_messages = []

    def legacy_request(messages):
        legacy_messages.append(messages)
        return legacy("", "{}", 0)

    monkeypatch.setattr(src.agent, "_call_llm", legacy_request)
    app.chat_input[0].set_value("哪个渠道花费最高？").run()
    assert len(legacy_messages) == 1
    ordinary = chat_db.get_messages(cid)[-1]
    assert ordinary["sql"] == sql and "`Channel` = `B` · `Spend` = `300`" in ordinary["content"]
    assert not chat_db.list_agent_runs(cid)
    candidate = plan("METRIC_ANALYSIS", [step("m", "calculate_metric",
                     dict(source_id=sid, table=table, metric="cpm", group_by="Channel"))])
    candidate["source_ids"] = [sid]
    model = Fake([candidate, {"order": ["m"]}])
    monkeypatch.setattr(ui, "deepseek_request", model)
    app.toggle(key=f"planner.enabled.{cid}").set_value(True).run()
    app.chat_input[0].set_value("计算各渠道 CPM").run()
    paused, = chat_db.list_agent_runs(cid)
    assert paused["execution_status"] == "NEEDS_CONFIRMATION"
    key = "planner.run." + paused["run_id"]
    app.selectbox(key=key+".spend.column").set_value("Spend").run()
    app.text_input(key=key+".spend.unit").set_value("USD").run()
    app.button(key=key+".resume").click().run()
    assert not app.exception and not app.error
    final, = chat_db.list_agent_runs(cid)
    assert final["execution_status"] == "COMPLETED"
    assert [m["value"] for m in final["evidence_references"]["m"]["metrics"]] == [10, 20]
    app.run()
    assert len(model.payloads) == 2


def test_missing_roi_does_not_hide_spend_after_confirmation_and_reopen(app, monkeypatch):
    stream = BytesIO()
    golden_workbook().save(stream)
    app.file_uploader[0].upload("Golden.xlsx", stream.getvalue()).run()
    app.multiselect[0].set_value([0]).run()
    confirm(app).click().run()
    cid = app.session_state["active_conversation_id"]
    source, = chat_db.get_conversation_data_sources(cid)
    sid, table = source["data_source_id"], source["manifest"][0]["table_name"]
    scope = dict(source_id=sid, table=table)
    candidate = plan("METRIC_ANALYSIS", [
        step("roi", "calculate_metric", dict(scope, metric="roi")),
        step("cpm", "calculate_metric", dict(scope, metric="cpm")),
        step("count", "query_data", scope),
    ], ("roi", "cpm"))
    candidate["source_ids"] = [sid]
    model = Fake([candidate, {"order": ["cpm"]}])
    monkeypatch.setattr(ui, "deepseek_request", model)
    app.toggle(key=f"planner.enabled.{cid}").set_value(True).run()
    app.chat_input[0].set_value("计算 ROI 和 CPM，并给出投放金额与匹配行数").run()
    paused, = chat_db.list_agent_runs(cid)
    assert [s["status"] for s in paused["step_execution_records"]] == ["SKIPPED", "NEEDS_CONFIRMATION"]
    key = "planner.run." + paused["run_id"]
    app.selectbox(key=key+".spend.column").set_value("Spend").run()
    app.text_input(key=key+".spend.unit").set_value("USD").run()
    app.button(key=key+".resume").click().run()
    app.run()
    completed, = chat_db.list_agent_runs(cid)
    assert not app.exception and completed["execution_status"] == "COMPLETED"
    assert [(s["step_id"], s["status"]) for s in completed["step_execution_records"]] == [
        ("roi", "SKIPPED"), ("cpm", "NEEDS_CONFIRMATION"), ("cpm", "COMPLETED"), ("count", "COMPLETED"),
    ]
    assert completed["evidence_references"]["count"]["row_count"] == 2
    assert completed["tool_call_count"] == 4 and len(model.payloads) == 2
    assert any("已跳过 ROI" in line.value and "成交金额" in line.value for line in app.info)
    assert any("投放金额" in line.value and "400.00 USD" in line.value for line in app.caption)


def test_golden_audit_repairs_oversized_plan_with_saved_scope(app, monkeypatch):
    stream = BytesIO()
    golden_workbook().save(stream)
    app.file_uploader[0].upload("Golden.xlsx", stream.getvalue()).run()
    app.multiselect[0].set_value([0, 1]).run()
    confirm(app).click().run()
    cid = app.session_state["active_conversation_id"]
    source, = chat_db.get_conversation_data_sources(cid)
    sid = source["data_source_id"]
    raw, summary = [entry["table_name"] for entry in source["manifest"]]
    key = f"audit.{cid}.{sid}"
    app.toggle(key=f"audit.open.{cid}").set_value(True).run()
    app.selectbox(key=f"audit.book.{cid}").set_value(sid).run()
    app.selectbox(key=key+".raw").set_value(raw).run()
    app.selectbox(key=key+".ref").set_value(summary).run()
    app.selectbox(key=key+".metric").set_value("cpm").run()
    key += f".{raw}.{summary}.cpm"
    app.text_input(key=key+".spend.unit").set_value("USD")
    app.selectbox(key=key+".reported").set_value("Reported CPM")
    app.text_input(key=key+".reported_unit").set_value("USD")
    app.selectbox(key=key+".channel").set_value("Channel")
    app.selectbox(key=key+".grain").set_value("整体")
    app.selectbox(key=key+".refgrain").set_value("整体")
    app.multiselect(key=key+".reference.filters").set_value(["Channel"]).run()
    app.text_input(key=key+".reference.eq.Channel").set_value("Total").run()
    app.button(key=key+".run").click().run()
    saved, = chat_db.list_audit_records(cid)
    assert saved["audit_result"]["status"] == "MISMATCH"
    arguments = dict(source_id=sid, table=raw, metric="cpm")
    oversized = plan("BUSINESS_AUDIT", [
        *(step(f"extra{i}", "resolve_fields", arguments) for i in range(8)),
        step("audit", "audit_reported_metric", arguments),
    ])
    oversized["source_ids"] = [sid]
    model = Fake([oversized, {"use_confirmed_audit": True}, {"order": ["audit"]},
                  oversized, oversized])
    monkeypatch.setattr(ui, "deepseek_request", model)
    app.toggle(key=f"planner.enabled.{cid}").set_value(True).run()
    question = "为什么两个渠道合计的CPM与媒体结案表不同？"
    app.chat_input[0].set_value(question).run()
    assert not app.exception and not app.error
    record, = chat_db.list_agent_runs(cid)
    assert record["selected_audit_id"] == saved["audit_result"]["audit_id"]
    assert record["execution_status"] == "COMPLETED"
    assert record["planning_rejections"] == [{"reason": "TOOL_STEP_LIMIT", "proposed_steps": 9}]
    assert (record["llm_usage"]["llm_call_count"], record["tool_call_count"]) == (3, 1)
    assert model.payloads[1]["previous_validation_error"] == "TOOL_STEP_LIMIT"
    assert model.payloads[1]["max_tool_steps"] == 8
    evidence = record["evidence_references"]["audit"]["audit"]
    result = evidence["audit_result"]
    assert (result["calculated_value"], result["reported_value"], result["relative_difference"]) == (16, 15, .0625)
    assert result["explanation_code"] == "WEIGHTED_VS_SIMPLE_AVERAGE"
    assert result["source_provenance"]["table"] == raw and result["comparison_provenance"]["table"] == summary
    audit_step, = record["step_execution_records"]
    assert any('"Reported CPM"' in query["sql"] and query["parameters"] == ["Total"]
               for query in audit_step["sql_queries"])
    assert any(e.label == "查看SQL与工具证据" for e in app.expander)
    executed_sql = [query["sql"] for query in audit_step["sql_queries"]]
    assert [block.value for block in app.code] == executed_sql
    assert any("相对差 6.25%" in item.value for item in app.markdown)
    report_key = f"report.{record['run_id']}"
    app.button(key=report_key).click().run()
    assert not app.exception and not app.error
    report = chat_db.list_analysis_reports(cid)[record["run_id"]]
    assert report["metrics"][0][4:8] == [16, 15, 1, .0625]
    assert any("【推断】" in line for line in report["sections"]["原因分析"])
    preview = next(e for e in app.expander if e.label == "业务分析报告预览与下载")
    assert [block.value for block in preview.code] == executed_sql
    assert {button.label for button in app.get("download_button")} >= {"下载 Word 报告", "下载 Excel 报告"}
    assert len(model.payloads) == 3
    app.toggle(key=f"planner.enabled.{cid}").set_value(False).run()
    app.toggle(key=f"planner.enabled.{cid}").set_value(True).run()
    assert chat_db.list_analysis_reports(cid)[record["run_id"]] == report
    preview = next(e for e in app.expander if e.label == "业务分析报告预览与下载")
    assert [block.value for block in preview.code] == executed_sql
    assert {button.label for button in app.get("download_button")} >= {"下载 Word 报告", "下载 Excel 报告"}
    assert len(model.payloads) == 3
    app.chat_input[0].set_value("导出业务分析报告").run()
    assert not app.exception and not app.error
    assert chat_db.list_analysis_reports(cid)[record["run_id"]] == report
    assert len(model.payloads) == 3
    app.chat_input[0].set_value(question).run()
    failed = chat_db.list_agent_runs(cid)[0]
    assert failed["execution_status"] == "LIMIT_REACHED" and failed["tool_call_count"] == 0
    assert any("模型生成的计划仍超出工具步骤上限" in item.value for item in app.warning)


@pytest.mark.parametrize("chat_confirmation", [False, True])
def test_spd_ambiguity_requires_explicit_confirmation(app, monkeypatch, chat_confirmation):
    workbook = golden_workbook()
    workbook["Exceptions"].append(["valid", 300, .3, 15000, "2026-01-01"])
    stream = BytesIO()
    workbook.save(stream)
    app.file_uploader[0].upload("Ambiguous.xlsx", stream.getvalue()).run()
    app.multiselect[0].set_value([2]).run()
    confirm(app).click().run()
    cid = app.session_state["active_conversation_id"]
    source, = chat_db.get_conversation_data_sources(cid)
    sid = source["data_source_id"]
    table = source["manifest"][0]["table_name"]
    manifest, = chat_db.list_data_source_tables(sid)
    scaled = next(c["sql_name"] for c in manifest["columns"] if c["original_name"] == "spd'000")
    candidate = plan("METRIC_ANALYSIS", [step("m", "calculate_metric",
                     dict(source_id=sid, table=table, metric="cpm", filters={"Channel": "valid"}))])
    candidate["source_ids"] = [sid]
    model = Fake([candidate, {"order": ["m"]}])
    monkeypatch.setattr(ui, "deepseek_request", model)
    app.toggle(key=f"planner.enabled.{cid}").set_value(True).run()
    app.chat_input[0].set_value("复算 valid 渠道 CPM").run()
    run, = chat_db.list_agent_runs(cid)
    assert run["execution_status"] == "NEEDS_CONFIRMATION"
    assert not chat_db.list_analysis_reports(cid)
    key = "planner.run." + run["run_id"]
    assert app.selectbox(key=key+".spend.column").value is None
    if chat_confirmation:
        app.chat_input[0].set_value("确认指标字段为 spd'000").run()
        other = chat_db.create_conversation("Other")
        app.session_state["active_conversation_id"] = other
        app.run()
        app.session_state["active_conversation_id"] = cid
        app.run()
        suspended, = chat_db.list_agent_runs(cid)
        assert suspended["confirmation_draft"]["values"]["column"] == scaled
        app.chat_input[0].set_value("原始币种 USD，倍率 1000").run()
        profile = chat_db.get_conversation_data_sources(cid)[0]["business_profiles"][table]
        assert profile["amounts"]["spend"]["column"] == scaled
    else:
        app.selectbox(key=key+".spend.column").set_value(scaled).run()
        app.text_input(key=key+".spend.unit").set_value("USD")
        app.number_input(key=key+".spend.scale").set_value(1000.0).run()
        app.button(key=key+".resume").click().run()
    completed, = chat_db.list_agent_runs(cid)
    assert completed["execution_status"] == "COMPLETED"
    metric, = completed["evidence_references"]["m"]["metrics"]
    assert metric["value"] == 20 and metric["source_columns"]["spend"]["actual_column"] == scaled
    assert metric["source_columns"]["spend"]["multiplier"] == 1000
    assert len(model.payloads) == 2 and completed["tool_call_count"] == 2
