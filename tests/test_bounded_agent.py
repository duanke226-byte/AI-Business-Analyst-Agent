import copy
import json
import sqlite3
from types import SimpleNamespace

import pytest

from src.agent_executor import AgentExecutor, AgentRunRecord
from src.agent_planner import Limits, PlanError, deepseek_request, validate_plan
from src.chat_db import create_conversation, list_agent_runs, save_agent_run
from src.init_chat_db import init_db
from src.tool_registry import ToolContext
from test_business_audit import audit


def step(sid, tool, arguments, depends=()):
    return dict(step_id=sid, tool_name=tool, arguments=arguments, depends_on=list(depends),
                expected_result="Structured evidence")


def plan(kind, steps, metrics=("cpm",)):
    return dict(task_type=kind, objective="Compare validated results", required_metrics=list(metrics),
                source_ids=[1], steps=steps, assumptions=[], clarification_requirements=[])


def args(metric="cpm", **extra):
    return dict(source_id=1, table="Raw_Data", metric=metric, **extra)


def golden():
    return plan("BUSINESS_AUDIT", [
        step("audit", "audit_reported_metric", args(), ["total"]),
        step("total", "calculate_metric", args(use_audit_scope=True), ["fields"]),
        step("fields", "resolve_fields", args()),
    ])


class Fake:
    def __init__(self, plans, usage=True):
        self.plans = iter(plans)
        self.payloads = []
        self.usage = usage

    def __call__(self, system, body, output_tokens):
        self.payloads.append(json.loads(body))
        value = next(self.plans)
        if isinstance(value, Exception):
            raise value
        content = json.dumps(value) if not isinstance(value, str) else value
        usage = SimpleNamespace(prompt_tokens=100, completion_tokens=15, total_tokens=115) if self.usage else None
        return SimpleNamespace(usage=usage, choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def run(ctx, response, limits=Limits(), question="为什么两个渠道合计的 CPM 与媒体结案表不同？"):
    request = Fake(response)
    record = AgentRunRecord(1, question, "source")
    return AgentExecutor(request, limits).start(record, ctx), request


def test_golden_and_evidence(audit):
    conn, tables, scope, bound = audit
    record, model = run(ToolContext(conn, tables, bound, scope.to_dict()),
                        [golden(), {"order": ["audit"]}])
    result = record.evidence_references["audit"]["audit"]["audit_result"]
    assert (result["calculated_value"], result["reported_value"], result["relative_difference"]) == (16, 15, .0625)
    assert result["status"] == "MISMATCH"
    assert result["explanation_code"] == "WEIGHTED_VS_SIMPLE_AVERAGE"
    assert [s["step_id"] for s in record.step_execution_records] == ["fields", "total", "audit"]
    fields, total, audit_step = record.step_execution_records
    assert fields["sql_queries"] == []
    assert total["sql_queries"][0]["sql"].startswith("SELECT count(*)")
    assert any('"Reported CPM"' in q["sql"] and q["parameters"] == ["Total"]
               for q in audit_step["sql_queries"])
    assert (record.tool_call_count, record.llm_usage["llm_call_count"], record.llm_usage["total_tokens"]) == (3, 2, 230)
    assert model.payloads[0]["context"]["confirmed_audit"]["comparison_table"] == "Summary"
    assert "semantic_confirmations" in model.payloads[1]["evidence"]["audit"]["audit"]


def test_changed_data(audit):
    _, tables, scope, bound = audit
    conn = sqlite3.connect(":memory:")
    with conn:
        conn.execute("ATTACH ':memory:' AS source_1")
        conn.execute("CREATE TABLE source_1.Raw_Data(Channel, Spend, IMP, Click, Date)")
        conn.execute("CREATE TABLE source_1.Summary(Channel, \"Reported CPM\", Date)")
        conn.executemany("INSERT INTO source_1.Raw_Data VALUES (?,?,?,?,?)",
                         [("A", 100, 10000, 100, None), ("B", 500, 15000, 200, None)])
        conn.execute("INSERT INTO source_1.Summary VALUES ('Total', 15, NULL)")
        record, _ = run(ToolContext(conn, tables, bound, scope.to_dict()),
                        [golden(), {"order": ["audit"]}])
    conn.close()
    result = record.evidence_references["audit"]["audit"]["audit_result"]
    assert result["calculated_value"] == 24
    assert result["explanation_code"] == "UNKNOWN"


@pytest.mark.parametrize("mutation,code", [
    (lambda s: s[0].update(tool_name="shell"), "UNKNOWN_TOOL"),
    (lambda s: s[0]["arguments"].update(sql="DELETE FROM fact"), "INVALID_ARGUMENT"),
    (lambda s: s[0]["arguments"].update(table="private"), "UNAUTHORIZED_TABLE"),
    (lambda s: s[0]["arguments"].update(source_id=2), "UNAUTHORIZED_TABLE"),
    (lambda s: s[0]["arguments"].update(metric="fake"), "UNKNOWN_METRIC"),
    (lambda s: s[2].update(depends_on=["audit"]), "CYCLIC_DEPENDENCY"),
    (lambda s: s[2].update(depends_on=["missing"]), "INVALID_DEPENDENCY"),
])
def test_reject_plan(mutation, code):
    candidate = golden()
    mutation(candidate["steps"])
    with pytest.raises(PlanError, match=code):
        validate_plan(candidate, {1: {"Raw_Data": []}})


def test_retry_and_untrusted_explanation(audit):
    conn, tables, scope, bound = audit
    record, _ = run(ToolContext(conn, tables, bound, scope.to_dict()),
                    ["not JSON", golden(), {"order": ["audit"], "claim": "CPM is 999"}])
    assert record.llm_usage["llm_call_count"] == 3
    assert record.execution_status == "COMPLETED"
    assert record.warnings == ["DETERMINISTIC_EXPLANATION"]
    assert "CPM is 999" not in json.dumps(record.to_dict())


def test_registered_alias_is_canonical_and_physical_column_is_not_metric(audit):
    authorized = {1: {"Raw_Data": ["Spend", "IMP", "Click"]}}
    alias = plan("METRIC_ANALYSIS", [step("m", "calculate_metric", args("点击率"))], ("点击率",))
    normalized = validate_plan(alias, authorized)
    assert normalized["required_metrics"] == ["ctr"]
    assert normalized["steps"][0]["arguments"]["metric"] == "ctr"
    for name in ("total_value", "投产比", "ROAS"):
        with pytest.raises(PlanError, match="UNKNOWN_METRIC"):
            validate_plan(dict(alias, required_metrics=[name]), authorized)

    conn, tables, scope, bound = audit
    bad = dict(alias, required_metrics=["total_value"])
    record, model = run(ToolContext(conn, tables, bound, scope.to_dict()), [bad, alias, {"order": ["m"]}])
    assert record.execution_status == "COMPLETED"
    assert record.llm_usage["llm_call_count"] == 3 and record.tool_call_count == 1
    assert "ctr" in model.payloads[0]["metric_definitions"]
    assert model.payloads[1]["previous_validation_error"] == "UNKNOWN_METRIC"


def test_clarification_keeps_business_question_without_executing_metric(audit):
    conn, tables, scope, bound = audit
    proposal = plan("NEEDS_CLARIFICATION", [], ("net_cash_in",))
    proposal["clarification_requirements"] = ["请确认收款按订单日还是资金到账日？"]
    record, model = run(ToolContext(conn, tables, bound, scope.to_dict()), [proposal])
    assert record.validated_plan["required_metrics"] == []
    assert record.validated_plan["clarification_requirements"] == proposal["clarification_requirements"]
    assert record.tool_call_count == 0 and len(model.payloads) == 1
    with pytest.raises(PlanError, match="UNAUTHORIZED_SOURCE"):
        validate_plan(dict(proposal, source_ids=[2]), {1: {"Raw_Data": []}})


def test_context_limit_and_tool_limit(audit):
    conn, tables, scope, bound = audit
    ctx = ToolContext(conn, tables, bound, scope.to_dict())
    record, model = run(ctx, [golden()], Limits(prompt_chars=10))
    assert record.execution_status == "LIMIT_REACHED" and not model.payloads
    record, model = run(ctx, [golden(), golden()], Limits(tool_calls=2))
    assert record.execution_status == "LIMIT_REACHED" and record.tool_call_count == 0
    assert record.validated_plan is None and record.warnings == ["TOOL_STEP_LIMIT"]
    assert model.payloads[1]["previous_validation_error"] == "TOOL_STEP_LIMIT"


def test_confirmed_scope_shortcut_cannot_override_scope(audit):
    conn, tables, scope, bound = audit
    ctx = ToolContext(conn, tables, bound, scope.to_dict())
    record, _ = run(ctx, [{"use_confirmed_audit": True, "table": "private"}] * 2)
    assert record.execution_status == "FAILED" and record.tool_call_count == 0
    record, _ = run(ToolContext(conn, tables), [{"use_confirmed_audit": True}] * 2)
    assert record.warnings == ["CONFIRMED_AUDIT_REQUIRED"] and record.tool_call_count == 0


def test_failed_calls_and_missing_usage(audit):
    conn, tables, scope, bound = audit
    ctx = ToolContext(conn, tables, bound, scope.to_dict())
    model = Fake(["invalid", golden()], usage=False)
    record = AgentExecutor(model, Limits(llm_calls=1)).start(AgentRunRecord(1, "x", "source"), ctx)
    assert record.execution_status == "LIMIT_REACHED"
    assert record.llm_usage["llm_call_count"] == 1 and record.llm_usage["total_tokens"] is None
    record, _ = run(ctx, [RuntimeError("request failed")])
    assert record.execution_status == "FAILED" and record.llm_usage["llm_call_count"] == 1


def test_pause_preserve_and_restore(audit, tmp_path):
    conn, tables, scope, bound = audit
    waiting = ToolContext(conn, tables)
    record, model = run(waiting, [golden(), {"order": ["audit"]}])
    assert record.execution_status == "NEEDS_CONFIRMATION" and set(record.evidence_references) == {"fields"}
    db = tmp_path / "history.sqlite"
    init_db(db)
    cid = create_conversation("Golden", db)
    other = create_conversation("Other", db)
    save_agent_run(record, db)
    assert not list_agent_runs(other, db)
    restored = AgentRunRecord(**list_agent_runs(cid, db)[0])
    assert len(model.payloads) == 1
    cancelled = AgentExecutor(model).resume(copy.deepcopy(restored), waiting,
                                             conversation_id=other, source_revision="source")
    assert cancelled.execution_status == "CANCELLED"
    ready = ToolContext(conn, tables, bound, scope.to_dict())
    record = AgentExecutor(model).resume(restored, ready, conversation_id=cid, source_revision="source")
    assert record.execution_status == "COMPLETED"
    assert record.tool_call_count == 4
    assert sum(s["step_id"] == "fields" for s in record.step_execution_records) == 1


def test_grouped_metrics_compare_and_quick_route(audit):
    conn, tables, scope, bound = audit
    ctx = ToolContext(conn, tables, bound)
    question = "计算各渠道 CTR 和 CPM"
    grouped = plan("METRIC_ANALYSIS", [step(m, "calculate_metric", args(m, group_by="Channel"))
                                      for m in ("ctr", "cpm")], ("ctr", "cpm"))
    record, _ = run(ctx, [grouped, {"order": []}], question=question)
    assert [m["value"] for m in record.evidence_references["cpm"]["metrics"]] == [10, 20]
    assert len(record.evidence_references["ctr"]["metrics"]) == 2
    comparison = plan("COMPARISON_ANALYSIS", [
        step("cpc", "calculate_metric", args("cpc", group_by="Channel")),
        step("diff", "compare_metric", {"left": {"step": "cpc", "index": 0},
                                        "right": {"step": "cpc", "index": 1}}, ["cpc"]),
    ], ("cpc",))
    record, _ = run(ctx, [comparison, {"order": ["diff"]}], question="比较渠道 A 和渠道 B 的 CPC")
    assert record.evidence_references["diff"]["comparison"]["expected"] == 1
    assert record.evidence_references["diff"]["comparison"]["reported"] == 1.5
    record, _ = run(ctx, [plan("SIMPLE_QUERY", [])], question="哪个渠道花费最高？")
    assert record.tool_call_count == 0


def test_spend_ambiguity_and_missing_roi(audit):
    conn, tables, _, bound = audit
    ctx = ToolContext(conn, tables, bound)
    ambiguous = plan("METRIC_ANALYSIS", [step("m", "calculate_metric",
                     dict(source_id=1, table="Exceptions", metric="cpm"))])
    record, _ = run(ctx, [ambiguous])
    assert record.execution_status == "NEEDS_CONFIRMATION"
    missing = plan("METRIC_ANALYSIS", [step("m", "calculate_metric", args("roi"))], ("roi",))
    record, _ = run(ctx, [missing])
    assert record.execution_status == "COMPLETED" and not record.evidence_references
    missed, = record.step_execution_records
    assert missed["status"] == "SKIPPED"
    assert missed["result_status"]["metrics"] == [
        {"metric": "roi", "available": False, "reason": "MISSING_REQUIRED_FIELD", "field": "revenue"},
    ]


def test_grouped_and_ungrouped_empty_have_the_same_result_status(audit):
    conn, tables, scope, bound = audit
    ctx = ToolContext(conn, tables, bound, scope.to_dict())
    outcomes = []
    for group in ({}, {"group_by": "Channel"}):
        steps = [step("cpm", "calculate_metric", args(filters={"Channel": "no match"}, **group))]
        record, _ = run(ctx, [plan("METRIC_ANALYSIS", steps), {"order": []}])
        entry, = record.step_execution_records
        assert record.execution_status == entry["status"] == "COMPLETED"
        assert len(entry["sql_queries"]) == 1
        outcomes.append(entry["result_status"])
    assert outcomes[0] == outcomes[1] == {
        "execution": "SUCCEEDED", "matches": "EMPTY", "matched_rows": 0, "match_basis": "SOURCE_ROWS",
        "metrics": [{"metric": "cpm", "available": False, "reason": "NO_MATCHING_RECORDS"}], "reason": None,
    }


def test_missing_roi_preserves_spend_and_skips_only_its_dependents(audit):
    conn, tables, _, bound = audit
    ctx = ToolContext(conn, tables, bound)
    steps = [
        step("spend_basis", "calculate_metric", args()),
        step("roi", "calculate_metric", args("roi")),
        step("roi_comparison", "compare_metric", {
            "left": {"step": "roi", "index": 0}, "right": {"step": "roi", "index": 0},
        }, ["roi"]),
        step("count", "query_data", {"source_id": 1, "table": "Raw_Data"}, ["spend_basis"]),
    ]
    record, model = run(ctx, [plan("COMPARISON_ANALYSIS", steps, ("cpm", "roi")), {"order": ["spend_basis"]}])
    assert record.execution_status == "COMPLETED"
    completed, missing, blocked, independent = record.step_execution_records
    assert completed["status"] == independent["status"] == "COMPLETED"
    assert record.evidence_references["spend_basis"]["metrics"][0]["numerator"] == 400
    assert record.evidence_references["count"] == {"row_count": 2}
    assert missing["detail"] == "MISSING_REQUIRED_FIELD revenue" and missing["sql_queries"] == []
    assert blocked["status"] == "SKIPPED" and blocked["sql_queries"] == []
    assert blocked["blocked_by"][0] == {"step_id": "roi", "index": 0, "reason": "DEPENDENCY_SKIPPED"}
    assert record.tool_call_count == 3 and len(model.payloads) == 2


def test_incomplete_dependency_checks_the_referenced_group(audit):
    from src.semantic_confirmation import confirm, propose

    conn, tables, _, bound = audit
    table = tables[1, "Exceptions"]
    spend = confirm(table, propose(table, "spend"), "SPD", "USD", 1)
    ctx = ToolContext(conn, tables, tuple(bound) + (spend,))
    steps = [
        step("m", "calculate_metric", dict(source_id=1, table="Exceptions", metric="cpm", group_by="Channel")),
        step("check", "compare_metric", {
            "left": {"step": "m", "index": 1}, "right": {"step": "m", "index": 2},
        }, ["m"]),
    ]
    record, _ = run(ctx, [plan("COMPARISON_ANALYSIS", steps), {"order": []}])
    first, blocked = record.step_execution_records
    assert first["result_status"]["matched_rows"] == 2
    assert [metric["reason"] for metric in first["result_status"]["metrics"]] == [
        "INCOMPLETE_NUMERIC_DATA", "ZERO_DENOMINATOR",
    ]
    assert blocked["status"] == "SKIPPED"
    assert [item["reason"] for item in blocked["blocked_by"]] == [
        "ZERO_DENOMINATOR", "METRIC_REFERENCE_NOT_FOUND",
    ]
    assert record.tool_call_count == 1 and record.execution_status == "COMPLETED"


def test_zero_metric_remains_usable_when_another_group_is_unavailable(tmp_path):
    from contextlib import closing

    from src.metric_engine import TableScope
    from src.query_engine import build_multi_source_connection
    from src.semantic_confirmation import confirm, propose

    path = tmp_path / "zero_and_missing.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE "Raw_Data" (Channel TEXT, Spend REAL, IMP INTEGER)')
        db.executemany('INSERT INTO "Raw_Data" VALUES (?,?,?)', [
            ("A", 0, 1000), ("B", 25, 0), ("C", 10, 1000),
        ])
    source = {"data_source_id": 1, "cache_path": str(path)}
    conn, (info,) = build_multi_source_connection([source])
    with closing(conn):
        table = TableScope.from_source(source, info, "Raw_Data")
        ctx = ToolContext(conn, {(1, "Raw_Data"): table}, (confirm(table, propose(table, "spend"), "Spend", "USD", 1),))
        steps = [
            step("m", "calculate_metric", args(group_by="Channel")),
            step("check", "compare_metric", {
                "left": {"step": "m", "index": 0}, "right": {"step": "m", "index": 2},
            }, ["m"]),
        ]
        record, _ = run(ctx, [plan("COMPARISON_ANALYSIS", steps), {"order": []}])
    assert [item["available"] for item in record.step_execution_records[0]["result_status"]["metrics"]] == [
        True, False, True,
    ]
    assert record.evidence_references["m"]["metrics"][0]["numerator"] == 0
    comparison = record.evidence_references["check"]["comparison"]
    assert (comparison["expected"], comparison["reported"], comparison["status"]) == (0, 10, "MISMATCH")


def test_query_failure_is_not_an_empty_match(audit):
    from contextlib import closing

    _, tables, _, bound = audit
    steps = [step("m", "calculate_metric", args())]
    with closing(sqlite3.connect(":memory:")) as conn:
        record, _ = run(ToolContext(conn, tables, bound), [plan("METRIC_ANALYSIS", steps)])
    entry, = record.step_execution_records
    assert record.execution_status == "FAILED"
    assert entry["result_status"]["execution"] == "FAILED"
    assert entry["result_status"]["matches"] == "UNKNOWN" and entry["detail"] == "QUERY_FAILED"


def test_resume_counts_failed_tool_attempts(audit):
    conn, tables, scope, bound = audit
    model = Fake([golden(), {"order": ["audit"]}])
    executor = AgentExecutor(model, Limits(tool_calls=3))
    record = executor.start(AgentRunRecord(1, "CPM", "source"), ToolContext(conn, tables))
    assert record.execution_status == "NEEDS_CONFIRMATION"
    executor.resume(record, ToolContext(conn, tables, bound, scope.to_dict()),
                    conversation_id=1, source_revision="source")
    assert record.execution_status == "LIMIT_REACHED" and record.tool_call_count == 3
    assert set(record.evidence_references) == {"fields", "total"}
    assert len(model.payloads) == 1


def test_sdk_retry_disabled(monkeypatch):
    from unittest.mock import Mock
    from src import agent
    client = Mock()
    monkeypatch.setattr(agent, "client", client)
    deepseek_request("system", "payload", 100)
    client.with_options.assert_called_once_with(max_retries=0)
    client.with_options.return_value.chat.completions.create.assert_called_once()
