from contextlib import closing
from io import BytesIO
import json
from unittest.mock import Mock
from xml.etree import ElementTree
from zipfile import ZipFile

from openpyxl import load_workbook
import pytest

from src import agent, business_agent_ui, chat_db, query_engine
from src.analysis_report import build_report
from src.agent_planner import Limits
from src.init_chat_db import init_db
from src.report_exports import EVIDENCE_TITLE, export_excel, export_word
from src.tool_registry import ToolContext
from test_agent_replanning import ALTERNATIVE, QUESTION, original_plan, sources
from test_bounded_agent import run
from test_business_audit import audit
from test_workbook_ui import app


def test_report_snapshot_is_scoped_and_exports_tool_values(audit, tmp_path):
    conn, tables, scope, bound = audit
    record, model = run(ToolContext(conn, tables, bound, scope.to_dict()),
                        [{"use_confirmed_audit": True}, {"order": ["audit"]}])
    db = tmp_path / "reports.db"
    init_db(db)
    cid = chat_db.create_conversation("Golden", db)
    other = chat_db.create_conversation("Other", db)
    record.conversation_id = cid
    record.user_question = '=HYPERLINK("https://example.test", "question")'
    chat_db.save_agent_run(record, db)
    with pytest.raises(ValueError, match="当前会话"):
        chat_db.create_analysis_report(other, record.run_id, db)
    report = chat_db.create_analysis_report(cid, record.run_id, db)
    assert chat_db.list_analysis_reports(other, db) == {}
    assert report["metrics"][0][4:] == [16, 15, 1, .0625, "超出容差"]
    assert report["provenance"][0][1]["明细来源"]["table"] == "Raw_Data"
    assert report["provenance"][0][1]["对照来源"]["table"] == "Summary"
    assert {"【已验证事实】", "【推断】"} <= {line.split("】")[0] + "】" for line in report["sections"]["原因分析"]}
    assert report["sections"]["待确认事项"] and report["sections"]["业务建议"]
    record.user_question = "Changed after report generation"
    chat_db.save_agent_run(record, db)
    assert chat_db.create_analysis_report(cid, record.run_id, db) == report
    assert chat_db.list_analysis_reports(cid, db) == {record.run_id: report}
    assert len(model.payloads) == 2

    workbook = load_workbook(BytesIO(export_excel(report)))
    metric_sheet = workbook["核心指标"]
    assert [c.value for c in metric_sheet[2][4:8]] == [16, 15, 1, .0625]
    assert metric_sheet["H2"].number_format == "0.00%"
    assert workbook["报告"]["B2"].value.startswith("=HYPERLINK")
    assert workbook["报告"]["B2"].data_type == "s"
    assert any(row[1:] == ("分子", 400) for row in workbook["数据来源及计算依据"].values)
    workbook.close()

    with ZipFile(BytesIO(export_word(report))) as package:
        assert package.testzip() is None
        assert b'application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml' in package.read(
            "[Content_Types].xml")
        document = ElementTree.fromstring(package.read("word/document.xml"))
    content = " ".join(document.itertext())
    assert "复算值 · 16.0" in content and "对照值 · 15" in content and "相对差 · 6.25%" in content
    assert "【推断】" in content and "待确认事项" in content and "Summary" in content

    chat_db.delete_conversation(cid, db)
    assert chat_db.list_analysis_reports(cid, db) == {}


def _word_paragraphs(report):
    with ZipFile(BytesIO(export_word(report))) as package:
        document = ElementTree.fromstring(package.read("word/document.xml"))
    return ["".join(node.itertext()) for node in document.findall(".//{*}p")]


def _preview(app):
    return next(item for item in app.expander if item.label == "业务分析报告预览与下载")


def _assert_sql_surfaces(report, preview, expected):
    assert [code.value for code in preview.code] == [sql for sql, _ in expected]
    assert [text.value for text in preview.text if text.value.startswith("绑定参数")] == [
        "绑定参数（按顺序） · " + json.dumps(params, ensure_ascii=False) for _, params in expected
    ]
    with closing(load_workbook(BytesIO(export_excel(report)))) as workbook:
        cells = list(workbook[EVIDENCE_TITLE].values)[1:]
        assert [(row[6], json.loads(row[7])) for row in cells if row[6] is not None] == expected
    paragraphs = _word_paragraphs(report)
    statements = [line.split(" · ", 1)[1] for line in paragraphs if line.startswith("实际 SQL ")]
    params = [json.loads(line.split(" · ", 1)[1]) for line in paragraphs if line.startswith("绑定参数")]
    assert list(zip(statements, params, strict=True)) == expected


@pytest.mark.parametrize("scenario", ["recovered", "no_source", "budget", "mismatch"])
def test_report_reuses_saved_evidence_in_preview_and_both_office_exports(app, tmp_path, monkeypatch, scenario):
    with sources(tmp_path, alternative=scenario != "no_source", same_spend=scenario != "mismatch") as ctx:
        model_responses = [original_plan(consumers=scenario == "recovered")]
        if scenario in {"recovered", "mismatch"}:
            model_responses.append(ALTERNATIVE)
        model_responses.append({"order": ["spend"]})
        limits = Limits(tool_calls=2) if scenario == "budget" else Limits()
        record, model = run(ctx, model_responses, limits, QUESTION)
    calls = len(model.payloads)
    cid = app.session_state["active_conversation_id"]
    record.conversation_id = cid
    chat_db.save_agent_run(record)
    blocked = Mock(side_effect=AssertionError("A persisted report may not run business SQL or request a model"))
    monkeypatch.setattr(agent, "_call_llm", blocked)
    monkeypatch.setattr(business_agent_ui, "deepseek_request", blocked)
    monkeypatch.setattr(query_engine, "build_multi_source_connection", blocked)
    monkeypatch.setattr(business_agent_ui, "build_multi_source_connection", blocked)
    app.chat_input[0].set_value("生成业务分析报告").run()
    assert not app.exception
    preview = _preview(app)
    report = chat_db.list_analysis_reports(cid)[record.run_id]
    assert report["execution_evidence"] == record.step_execution_records
    expected = [(query["sql"], query["parameters"])
                for step in record.step_execution_records for query in step["sql_queries"]]
    _assert_sql_surfaces(report, preview, expected)

    document = _word_paragraphs(report)
    xlsx = load_workbook(BytesIO(export_excel(report)))
    try:
        excel_overview = [row[1] for row in xlsx["报告"].values if row[1]]
        excel_basis = list(xlsx["数据来源及计算依据"].values)
        excel_metrics = list(xlsx["核心指标"].values)
        visible = [text.value for text in preview.text]
        assert any("原表投放金额 400 USD" in text for text in visible)
        assert any("原表投放金额 400 USD" in text for text in document)
        assert any("原表投放金额 400 USD" in text for text in excel_overview)
        assert any(row[1] == "原表投放金额" and row[3:5] == ("USD", 400) for row in excel_metrics)
        assert any("缺少必要字段「成交金额／收入」" in text for text in visible)
        assert any("缺少必要字段「成交金额／收入」" in text for text in document)
        assert any("缺少必要字段「成交金额／收入」" in text for text in excel_overview)
        if scenario == "recovered":
            formula = "1,300 USD ÷ 400 USD = 3.25"
            assert any(formula in text for text in visible)
            assert any(formula in text for text in document)
            assert any(formula in text for text in excel_overview)
            assert any(row[1] == "ROI" and row[4] == 3.25 for row in excel_metrics)
            basis = dict(report["provenance"])
            assert basis["补查 · 原表结果"]["来源表"] == {"source_id": 1, "table": "Delivery"}
            assert basis["补查 · 备选表结果"]["来源表"] == ALTERNATIVE
            assert basis["补查 · 对账结果"]["状态"] == "通过"
            assert basis["补查 · 对账结果"]["行数一致"] is True
            derived = basis["补查 · 最终派生指标"]
            assert derived["归因范围"] == {"status": "CONFIRMED", **ALTERNATIVE, "filters": {"Market": "East"}}
            assert ("补查 · 最终派生指标", "代入计算", formula) in excel_basis
            assert ("补查 · 对账结果", "状态", "通过") in excel_basis
            assert "归因口径 · 已确认收入与花费采用同一归因范围" in document
            assert any(item["status"] == "SKIPPED" and item["step_id"] == "compare_roi"
                       for item in report["execution_evidence"])
        else:
            assert not any(row[1] == "ROI" and row[4] is not None for row in excel_metrics)
            reason = {"no_source": "没有可核验", "budget": "剩余预算不足", "mismatch": "对账未通过"}[scenario]
            assert any(reason in text for text in visible)
            assert any(reason in text for text in excel_overview)
            assert any(reason in text for text in document)
            if scenario == "mismatch":
                assert ("补查 · 对账结果", "状态", "未通过") in excel_basis
                assert ("补查 · 备选表结果", "投放金额", "401 USD") in excel_basis
    finally:
        xlsx.close()

    app.run()
    assert chat_db.list_analysis_reports(cid)[record.run_id] == report
    assert len(model.payloads) == calls
    blocked.assert_not_called()


def test_legacy_snapshot_opens_without_backfilling_sql(app, tmp_path, monkeypatch):
    with sources(tmp_path, alternative=False) as ctx:
        record, _ = run(ctx, [original_plan(), {"order": ["spend"]}], question=QUESTION)
    cid = app.session_state["active_conversation_id"]
    record.conversation_id = cid
    chat_db.save_agent_run(record)
    old = build_report(record.to_dict())
    old.pop("execution_evidence")
    with closing(chat_db._connect()) as db, db:
        db.execute("INSERT INTO analysis_reports(run_id, payload) VALUES (?,?)", (record.run_id, json.dumps(old)))
    blocked = Mock(side_effect=AssertionError("An existing report must be loaded, not regenerated"))
    monkeypatch.setattr(chat_db, "build_report", blocked)
    app.chat_input[0].set_value("查看业务分析报告").run()
    assert not app.exception
    preview = _preview(app)
    assert not preview.code
    assert any("未保存步骤级 SQL 和绑定参数" in line.value for line in preview.caption)
    report = chat_db.list_analysis_reports(cid)[record.run_id]
    assert report == json.loads(json.dumps(old))
    assert "未保存步骤级 SQL 和绑定参数。" in _word_paragraphs(report)
    with closing(load_workbook(BytesIO(export_excel(report)))) as workbook:
        assert workbook[EVIDENCE_TITLE]["D2"].value == "未保存步骤级 SQL 和绑定参数。"
    blocked.assert_not_called()


def test_legacy_run_distinguishes_step_sql_missing_and_parameters_missing(audit):
    conn, tables, scope, bound = audit
    record, _ = run(ToolContext(conn, tables, bound, scope.to_dict()),
                    [{"use_confirmed_audit": True}, {"order": ["audit"]}])
    recorded = record.step_execution_records[0]["sql_queries"][0].copy()
    # Historical records can omit SQL on one step but retain SQL without parameters on another.
    record.step_execution_records = [
        {"step_id": "old_step", "tool": "calculate_metric", "status": "COMPLETED"},
        {"step_id": "audit", "tool": "audit_reported_metric", "status": "COMPLETED",
         "sql_queries": [{"sql": recorded["sql"]}]},
    ]
    report = build_report(record.to_dict())
    with closing(load_workbook(BytesIO(export_excel(report)))) as workbook:
        worksheet = workbook[EVIDENCE_TITLE]
        assert worksheet["D2"].value == "该步骤未保存 SQL 和绑定参数。"
        assert (worksheet["G3"].value, worksheet["H3"].value) == (recorded["sql"], "绑定参数未保存。")
    paragraphs = _word_paragraphs(report)
    assert "该步骤未保存 SQL 和绑定参数。" in paragraphs
    assert f"实际 SQL 1 · {recorded['sql']}" in paragraphs
    assert "绑定参数（按顺序） · 绑定参数未保存。" in paragraphs


def test_excel_preserves_complete_long_statement_as_literal_text(audit):
    conn, tables, scope, bound = audit
    record, _ = run(ToolContext(conn, tables, bound, scope.to_dict()),
                    [{"use_confirmed_audit": True}, {"order": ["audit"]}])
    report = build_report(record.to_dict())
    sql = "SELECT ? AS " + '"' + 33000 * "列" + '"'
    report["execution_evidence"] = [{"step_id": "s", "tool": "query_data", "status": "COMPLETED",
                                     "sql_queries": [{"sql": sql, "parameters": ["=1+1"]}]}]
    with closing(load_workbook(BytesIO(export_excel(report)))) as workbook:
        worksheet = workbook[EVIDENCE_TITLE]
        assert "".join(row[6] for row in list(worksheet.values)[1:]) == sql
        assert worksheet["H2"].data_type == "s" and json.loads(worksheet["H2"].value) == ["=1+1"]
