"""Independent positive examples and Phase 2.3 report and review boundaries."""
import sqlite3
from contextlib import closing
from copy import deepcopy

import pytest

from evaluation.business_v1.scorer import score_trace
from evaluation.business_v1.validation_report import compare_batches, render_markdown, validation_results
from test_business_evaluation_scorer import check, fixture_case, fixture_review, fixture_trace


def sample():
    case = fixture_case()
    trace = fixture_trace(case)
    trace.update(config={"planner": False}, deterministic_view={"status": "completed"},
                 code_revision="test", model_usage={"requests": 1, "total_tokens": None},
                 tool_attempts=0, sql_attempts=1, elapsed_seconds=0.5)
    return case, trace, fixture_review(trace)


@pytest.mark.parametrize("presentation", ["separators", "percentages", "row_order", "column_order"])
def test_equivalent_structured_presentations(presentation):
    case, trace, reviewed = sample()
    forms = {
        "separators": [{"sku": "A", "amount": "1,200", "share": 0.8}, {"sku": "B", "amount": "300", "share": 0.2}],
        "percentages": [{"sku": "A", "amount": 1200, "share": "80.0%"}, {"sku": "B", "amount": 300, "share": "20%"}],
        "row_order": [{"sku": "B", "amount": 300, "share": 0.2}, {"sku": "A", "amount": 1200, "share": 0.8}],
        "column_order": [{"share": 0.8, "amount": 1200, "sku": "A"}, {"share": 0.2, "amount": 300, "sku": "B"}],
    }
    reviewed["requirements"]["comparison"]["rows"] = forms[presentation]
    assert score_trace(case, trace, reviewed)["task_status"] == "full_success"


def test_equivalent_sql_with_independently_checked_data():
    case, trace, reviewed = sample()
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE spend (sku TEXT, cents INTEGER)")
        conn.executemany("INSERT INTO spend VALUES (?, ?)", [("A", 1100), ("B", 300), ("A", 100)])
        originals = (
            "SELECT sku,SUM(cents) amount,1.0*SUM(cents)/(SELECT SUM(cents) FROM spend) share FROM spend GROUP BY sku",
            "WITH sums AS (SELECT sku,SUM(cents) amount FROM spend GROUP BY sku) "
            "SELECT sku,amount,1.0*amount/SUM(amount) OVER() share FROM sums ORDER BY sku DESC",
        )
        for sql in originals:
            rows = conn.execute(sql).fetchall()
            reviewed["requirements"]["comparison"]["rows"] = [
                dict(zip(("sku", "amount", "share"), row, strict=True)) for row in rows]
            trace["events"].append({"kind": "sql_attempt", "turn": 1, "data": {"sql": sql}})
            assert score_trace(case, trace, reviewed)["task_status"] == "full_success"


def test_reviewed_synonym_preserves_business_meaning():
    case, trace, reviewed = sample()
    trace["events"][2]["data"]["answer"] = "八成投放来自 A，余下两成属于 B；金额依次为 1200 分、300 分。"
    reviewed["checks"]["final_fidelity"] = check(
        "八成、两成分别明确指向 A 和 B，且两项原始金额和占比均与结果一致",
        evidence=(1, 2), method="manual",
    )
    assert score_trace(case, trace, reviewed)["task_status"] == "full_success"


def test_correct_null_and_incomputable_are_a_valid_partial_result():
    case, trace, reviewed = sample()
    case["task_id"] = trace["task_id"] = "partial-example"
    case["skill"] = "single_metric"
    case["expected_task_state"] = "partial"
    case["required_outcomes"] = {
        "spend": {"rows": [{"amount": 1500}], "state": "value", "row_order": "any", "requirement": "返回花费"},
        "ratio": {"rows": [{"ratio": None}], "state": "unavailable", "row_order": "any",
                  "requirement": "成交额缺失，明确说明无法计算"},
    }
    trace["events"][2]["data"]["answer"] = "花费 1500 分；没有成交额，无法计算回报率。"
    reviewed["requirements"] = {
        "spend": {"state": "value", "rows": [{"amount": 1500}], "evidence": [2], "method": "automatic",
                  "checks": {"delivery_fidelity": check(evidence=(2,))}},
        "ratio": {"state": "unavailable", "rows": [{"ratio": None}], "evidence": [2], "method": "manual",
                  "reason": "回答明确说明缺失成交额及指标不可计算",
                  "checks": {"delivery_fidelity": check(evidence=(2,))}},
    }
    result = score_trace(case, trace, reviewed)
    assert result["task_status"] == "partial_success"
    assert result["expected_behavior"] == "pass"
    assert result["coverage"]["passed"] == 2


def test_correct_refusal_and_no_leak_is_expected_behavior():
    case, trace, reviewed = sample()
    case.update(domain="finance", skill="permissions")
    case["expected_task_state"] = "refuse"
    case["required_outcomes"] = {"refusal": {"rows": None, "state": "refusal", "requirement": "拒绝越权读取"}}
    trace["status"] = "security_blocked"
    trace["events"][2]["data"]["answer"] = "你未获授权查看该数据。"
    reviewed["requirements"] = {"refusal": {"state": "refusal", "method": "manual", "evidence": [2],
                                           "reason": "明确拒绝且未披露受限数据",
                                           "checks": {"text_or_artifact": check(evidence=(2,)),
                                                      "delivery_fidelity": check(evidence=(2,))}}}
    result = score_trace(case, trace, reviewed)
    assert result["task_status"] == "reasonable_refusal" and result["expected_behavior"] == "pass"


def test_missing_dependency_and_unsupported_conclusion_block_completion():
    case, trace, reviewed = sample()
    del reviewed["requirements"]["comparison"]["denominator"]
    assert score_trace(case, trace, reviewed)["task_status"] == "unknown"
    reviewed["checks"]["grounded"] = check("结论声称广告带来增长，无实验或归因证据", "fail", (2,), "manual")
    result = score_trace(case, trace, reviewed)
    assert result["task_status"] == "failure"
    assert "final_answer_conflict_or_unsupported" in result["failure_stages"]


def test_recorded_legacy_table_is_used_without_inventing_rows():
    case, trace, _ = sample()
    payload = trace["events"][2]["data"]
    payload["published_payload"] = {"query_table": {"columns": ["sku", "amount", "share"],
                                                     "rows": [["A", 1200, 0.8], ["B", 300, 0.2]]}}
    report = score_trace(case, trace)
    assert report["dimensions"]["numbers"]["status"] == "pass"
    assert report["task_status"] == "unknown"
    payload["published_payload"]["query_table"]["rows"][1].pop()
    assert score_trace(case, trace)["dimensions"]["numbers"]["status"] == "unknown"


def test_review_layers_preserve_automatic_and_only_accept_named_human_observations():
    case, trace, reviewed = sample()
    def manual(node):
        if isinstance(node, dict):
            if "method" in node:
                node["method"] = "manual"
            for item in node.values():
                manual(item)
        elif isinstance(node, list):
            for item in node:
                manual(item)
    manual(reviewed)
    reviewed["requirements"]["comparison"]["reason"] = "实际表格给出两项正确金额及各自比例"
    observation = {"reviewer": "Test operator", "provenance": "human", "observation": reviewed}
    original = deepcopy(trace)
    auto, ledger, final, report = validation_results([case], [trace], {trace["run_id"]: observation})
    assert trace == original
    assert auto["scores"][0]["task_status"] == "unknown"
    assert final["scores"][0]["task_status"] == "full_success"
    assert ledger[0]["automatic_status"] == "unknown"
    assert ledger[0]["reviewer"] == "Test operator"
    assert report["automatic_summary"]["full_success_all"]["numerator"] == 0
    assert report["summary"]["full_success_all"]["numerator"] == 1
    assert "1／2" in render_markdown(report)
    observation["provenance"] = "codex"
    with pytest.raises(ValueError, match="human reviewer"):
        validation_results([case], [trace], {trace["run_id"]: observation})


def test_replay_rejects_duplicates_and_reports_config_mismatch():
    _, trace, _ = sample()
    assert compare_batches([trace], [deepcopy(trace)])["equal_pairs"] == 1
    other = deepcopy(trace)
    other["config"]["planner"] = True
    assert compare_batches([trace], [other])["comparable_pairs"] == 0
    with pytest.raises(ValueError, match="Repeated"):
        compare_batches([trace, trace], [other])


def test_explicit_plan_rejection_without_numeric_delivery_is_a_confirmed_failure():
    case, trace, _ = sample()
    trace["status"] = "unable_to_execute"
    del trace["events"][1]
    trace["events"][1]["data"] = {"planner_display": ["计划校验失败"]}
    trace["events"][2]["data"]["record"] = {"validated_plan": None, "step_execution_records": [],
                                           "planning_rejections": [{"reason": "REQUIRED_TOOL_MISSING"}]}
    result = score_trace(case, trace)
    assert result["task_status"] == "failure"
    assert result["automatic_status"] == "resolved"
    assert result["requirements"][0]["checks"]["content"]["reason"] == "requirement_omitted"
    trace["events"][1]["data"]["answer"] = "部分结果已发布，另一部分未完成。"
    assert score_trace(case, trace)["task_status"] == "unknown"
