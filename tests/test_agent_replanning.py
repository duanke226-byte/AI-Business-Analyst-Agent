from contextlib import closing, contextmanager
import copy
from dataclasses import replace
import json
import sqlite3

import pytest

from src.agent_executor import AgentExecutor, AgentRunRecord, Limits
from src import business_agent_ui, chat_db
from src.metric_engine import TableScope
from src.query_engine import build_multi_source_connection
from src.semantic_confirmation import confirm, propose
from src.tool_registry import ToolContext
from test_bounded_agent import Fake, plan, run, step
from test_workbook_ui import app


@contextmanager
def sources(tmp_path, *, alternative=True, same_spend=True, roi_confirmed=True):
    spend, revenue = tmp_path / "spend.db", tmp_path / "revenue.db"
    with closing(sqlite3.connect(spend)) as db, db:
        db.execute("CREATE TABLE Delivery (Market TEXT, Spend REAL, IMP INTEGER)")
        db.executemany("INSERT INTO Delivery VALUES (?,?,?)", [
            ("East", 100, 10000), ("East", 300, 15000), ("West", 999, 1000),
        ])
    with closing(sqlite3.connect(revenue)) as db, db:
        db.execute("CREATE TABLE Orders (Market TEXT, Spend REAL, Revenue REAL)")
        db.executemany("INSERT INTO Orders VALUES (?,?,?)", [
            ("East", 100, 500), ("East", 300 if same_spend else 301, 800), ("West", 999, 9999),
        ])
    linked = [{"data_source_id": 1, "cache_path": str(spend)}]
    if alternative:
        linked.append({"data_source_id": 2, "cache_path": str(revenue)})
    conn, schema = build_multi_source_connection(linked)
    with closing(conn):
        tables = {(source["data_source_id"], name): TableScope.from_source(source, info, name)
                  for source, info in zip(linked, schema) for name in info["tables"]}
        confirmations = tuple(confirm(table, propose(table, concept), column, "USD", 1)
                              for key, table in tables.items()
                              for concept, column in (("spend", "Spend"), ("revenue", "Revenue"))
                              if concept == "spend" or key[0] == 2)
        yield ToolContext(conn, tables, confirmations, roi_confirmed=roi_confirmed)


QUESTION = "核对 East 市场投放金额，并计算 ROI"
ALTERNATIVE = {"source_id": 2, "table": "Orders"}


def original_plan(*, consumers=False):
    scope = {"source_id": 1, "table": "Delivery", "filters": {"Market": "East"}}
    steps = [step("roi", "calculate_metric", dict(scope, metric="roi")),
             step("spend", "calculate_metric", dict(scope, metric="cpm"))]
    if consumers:
        steps += [
            step("compare_roi", "compare_metric", {
                "left": {"step": "roi", "index": 0}, "right": {"step": "roi", "index": 0},
            }, ["roi"]),
            step("row_count", "query_data", scope),
        ]
    return plan("COMPARISON_ANALYSIS" if consumers else "METRIC_ANALYSIS", steps, ("cpm", "roi"))


def test_recovers_roi_with_verified_alternative_without_rerunning_completed_steps(tmp_path):
    with sources(tmp_path) as ctx:
        original = original_plan(consumers=True)
        record, model = run(ctx, [original, ALTERNATIVE, {"order": ["spend"]}], question=QUESTION)
    assert record.execution_status == "COMPLETED"
    assert record.replanning["status"] == "RECOVERED"
    assert model.payloads[1]["candidates"] == [ALTERNATIVE]
    assert (record.llm_usage["llm_call_count"], record.tool_call_count) == (3, 5)
    events = record.step_execution_records
    for sid in ("roi", "spend", "compare_roi", "row_count"):
        assert sum(event["step_id"] == sid for event in events) == 1
    assert record.evidence_references["spend"]["metrics"][0]["numerator"] == 400
    assert record.evidence_references["row_count"]["row_count"] == 2
    ids = record.replanning["replaced_dependencies"]
    roi, = record.evidence_references[ids["roi"]]["metrics"]
    assert (roi["numerator"], roi["denominator"], roi["value"], roi["rows"]) == (1300, 400, 3.25, 2)
    assert roi["source_tables"] == [ALTERNATIVE]
    assert record.evidence_references[ids["compare_roi"]]["comparison"]["status"] == "MATCH"
    recovered = next(event for event in events if event["step_id"] == ids["roi"])
    assert len(recovered["sql_queries"]) == 1
    query, = recovered["sql_queries"]
    assert '"Orders"' in query["sql"] and query["parameters"] == ["East"]
    assert next(item for item in record.validated_plan["steps"] if item["step_id"] == "spend") == original["steps"][1]


@pytest.mark.parametrize(("alternative", "limits", "reason"), [
    (False, Limits(), "REPLAN_NO_COMPATIBLE_SOURCE"),
    (True, Limits(tool_calls=2), "REPLAN_BUDGET_EXHAUSTED"),
    (True, Limits(llm_calls=1), "REPLAN_BUDGET_EXHAUSTED"),
])
def test_keeps_spend_when_no_source_or_budget(tmp_path, alternative, limits, reason):
    with sources(tmp_path, alternative=alternative) as ctx:
        record, model = run(ctx, [original_plan(), {"order": ["spend"]}], limits, QUESTION)
    assert record.execution_status == "COMPLETED"
    assert record.replanning is None and reason in record.warnings
    assert not any("candidates" in body for body in model.payloads)
    assert record.evidence_references["spend"]["metrics"][0]["numerator"] == 400
    assert record.step_execution_records[0]["detail"] == "MISSING_REQUIRED_FIELD revenue"
    assert record.tool_call_count == 2


def test_sqlite_permission_denial_does_not_trigger_replan(tmp_path):
    with sources(tmp_path) as ctx:
        candidate = original_plan()
        candidate["steps"].append(step("blocked", "query_data", {"source_id": 2, "table": "Orders"}))
        candidate["source_ids"].append(2)
        ctx.connection.set_authorizer(lambda action, table, column, db, trigger:
                                      sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and table == "Orders"
                                      else sqlite3.SQLITE_OK)
        # Use a filtered count so SQLite always checks a concrete column/table read.
        candidate["steps"][-1]["arguments"]["filters"] = {"Market": "East"}
        record, model = run(ctx, [candidate], question=QUESTION)
    assert record.execution_status == "FAILED"
    assert record.step_execution_records[-1]["detail"] == "QUERY_REJECTED"
    assert record.replanning is None and len(model.payloads) == 1
    assert record.evidence_references["spend"]["metrics"][0]["numerator"] == 400


def test_unauthorized_initial_plan_stops_without_a_recovery_request(tmp_path):
    with sources(tmp_path) as ctx:
        candidate = original_plan()
        candidate["source_ids"].append(99)
        candidate["steps"][0]["arguments"].update(source_id=99, table="NotLinked")
        record, model = run(ctx, [candidate, original_plan()], question=QUESTION)
    assert record.execution_status == "FAILED" and record.warnings == ["UNAUTHORIZED_SOURCE"]
    assert record.replanning is None and len(model.payloads) == 1 and record.tool_call_count == 0


@pytest.mark.parametrize("selection", [
    {"source_id": 99, "table": "Unlinked"},
    {"source_id": 2, "table": "Orders", "filters": {}},
])
def test_model_cannot_expand_authorized_set_or_change_scope(tmp_path, selection):
    with sources(tmp_path) as ctx:
        record, model = run(ctx, [original_plan(), selection, {"order": ["spend"]}], question=QUESTION)
    assert record.execution_status == "COMPLETED" and record.tool_call_count == 2
    assert record.replanning["status"] == "REJECTED"
    assert record.replanning["reason"] == "REPLAN_SOURCE_NOT_ELIGIBLE"
    assert record.validated_plan == original_plan()
    assert len(model.payloads) == 3


def test_unreconciled_alternative_leaves_original_spend_only(tmp_path):
    with sources(tmp_path, same_spend=False) as ctx:
        record, model = run(ctx, [original_plan(), ALTERNATIVE, {"order": ["spend"]}], question=QUESTION)
    assert record.replanning["status"] == "UNVERIFIED"
    assert "REPLAN_SCOPE_MISMATCH" in record.warnings
    assert set(record.evidence_references) == {"spend"}
    assert record.step_execution_records[-1]["sql_queries"][0]["parameters"] == ["East"]
    assert record.tool_call_count == 3 and len(model.payloads) == 3


def test_replanned_step_waits_for_attribution_confirmation_and_survives_reload(tmp_path):
    with sources(tmp_path, roi_confirmed=False) as ctx:
        model = Fake([original_plan(), ALTERNATIVE, {"order": ["spend"]}])
        executor = AgentExecutor(model)
        initial = executor.start(AgentRunRecord(1, QUESTION, "revision"), ctx)
        restored = AgentRunRecord(**json.loads(json.dumps(initial.to_dict())))
        assert restored.execution_status == "NEEDS_CONFIRMATION" and restored.replanning["status"] == "ACCEPTED"
        assert len(model.payloads) == 2
        cancelled = executor.resume(copy.deepcopy(restored), ctx, conversation_id=1, source_revision="changed")
        assert cancelled.execution_status == "CANCELLED" and len(model.payloads) == 2
        final = executor.resume(restored, replace(ctx, roi_confirmed=True), conversation_id=1, source_revision="revision")
    assert final.execution_status == "COMPLETED" and final.replanning["status"] == "RECOVERED"
    assert len(model.payloads) == 3 and final.tool_call_count == 4
    assert sum(event["step_id"] == "spend" for event in final.step_execution_records) == 1


def test_replanned_roi_uses_real_chat_and_confirmation(app, tmp_path, monkeypatch):
    with sources(tmp_path):
        pass
    cid = app.session_state["active_conversation_id"]
    original = chat_db.add_data_source("Synthetic delivery", str(tmp_path / "spend.db"), source_type="sqlite")
    alternate = chat_db.add_data_source("Synthetic orders", str(tmp_path / "revenue.db"), source_type="sqlite")
    spend = {"column": "Spend", "currency": "USD", "multiplier": 1}
    revenue = {"column": "Revenue", "currency": "USD", "multiplier": 1}
    for sid, table, amounts in (
        (original, "Delivery", {"spend": spend}),
        (alternate, "Orders", {"spend": spend, "revenue": revenue}),
    ):
        chat_db.link_conversation_data_source(cid, sid)
        chat_db.save_business_profile(cid, sid, table, {"amounts": amounts})
    candidate = original_plan()
    candidate["source_ids"] = [original]
    for item in candidate["steps"]:
        item["arguments"]["source_id"] = original
    model = Fake([candidate, dict(ALTERNATIVE, source_id=alternate), {"order": ["spend"]}])
    monkeypatch.setattr(business_agent_ui, "deepseek_request", model)
    app.run()
    app.toggle(key=f"planner.enabled.{cid}").set_value(True).run()
    app.chat_input[0].set_value(QUESTION).run()
    paused, = chat_db.list_agent_runs(cid)
    assert paused["execution_status"] == "NEEDS_CONFIRMATION" and paused["replanning"]["status"] == "ACCEPTED"
    assert any("Orders" in line.value and "Delivery" in line.value for line in app.info)
    key = "planner.run." + paused["run_id"]
    app.checkbox(key=key+".roi").set_value(True).run()
    app.button(key=key+".resume").click().run()
    completed, = chat_db.list_agent_runs(cid)
    assert not app.exception and completed["replanning"]["status"] == "RECOVERED"
    assert any("ROI" in line.value and "Orders" in line.value and "补查" in line.value for line in app.caption)
    assert sum(event["step_id"] == "spend" for event in completed["step_execution_records"]) == 1
    assert len(model.payloads) == 3


@pytest.mark.parametrize("question", ["看一下投放金额", "只用 Delivery 计算 ROI 并查投放金额"])
def test_does_not_replan_for_unrequested_or_source_restricted_metric(tmp_path, question):
    with sources(tmp_path) as ctx:
        record, model = run(ctx, [original_plan(), {"order": ["spend"]}], question=question)
    assert not any("candidates" in body for body in model.payloads)
    assert record.replanning is None and record.tool_call_count == 2
