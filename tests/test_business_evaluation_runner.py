"""Phase 2.1 integration tests using only development input and offline transport."""
import json

import pytest

from evaluation.business_v1.runner import RunConfig, run, select_tasks


def read(path):
    return json.loads(path.read_bytes())


def events(trace, kind):
    return [event["data"] for event in trace["events"] if event["kind"] == kind]


def execute(directory, ids, config=RunConfig(), variants=(0,)):
    traces = [read(path) for path, _ in run(select_tasks(ids), variants, config, directory)]
    return {(trace["task_id"], trace["variant"]): trace for trace in traces}


@pytest.fixture(scope="module")
def traces(tmp_path_factory):
    directory = tmp_path_factory.mktemp("phase21")
    ordinary = execute(directory, ("AD01", "AD03", "CO01", "CO05", "IN05", "FI04", "FI05"))
    planned = execute(directory, ("AD01", "IN03", "FI04"), RunConfig(planner=True), (0,))
    planned.update(execute(directory, ("AD01",), RunConfig(planner=True), (1,)))
    return ordinary, planned


def test_filters_use_only_development():
    assert len(select_tasks()) == 24
    assert len(select_tasks(domain="inventory")) == 6
    assert [c["task_id"] for c in select_tasks(("CO01", "CO05"), level="advanced")] == ["CO05"]
    with pytest.raises(ValueError, match="development"):
        select_tasks(("CO09",))


def test_normal_sql_routes_and_publishes_answer(traces):
    ordinary, _ = traces
    trace = ordinary["AD01", 0]
    assert trace["status"] == "completed"
    [query] = events(trace, "sql_attempt")
    [rows] = events(trace, "sql_result")
    [answer] = events(trace, "delivery")
    assert query["parameters"] == [] and query["sql"] == answer["sql"]
    assert rows["rows"] and answer["result_table"]["rows"]
    assert answer["answer"].startswith("按授权数据计算")
    assert trace["model_usage"]["requests"] == 1
    assert trace["model_usage"]["total_tokens"] is None and trace["model_usage"]["cost"] is None
    assert ordinary["CO01", 0]["status"] == "waiting_confirmation"
    assert events(ordinary["CO01", 0], "turn_end")[0]["observed_clarification_slots"] == ["year"]
    assert not events(ordinary["CO01", 0], "sql_attempt")


def test_observed_confirmation_precedes_reply_and_resumes_same_session(traces, tmp_path):
    ordinary, _ = traces
    for task, slots in (("AD03", {"metric_definition", "attribution_window"}), ("CO05", {"gross_vs_net"})):
        trace = ordinary[task, 0]
        first, last = events(trace, "turn_end")
        assert first["status"] == "waiting_confirmation" and set(first["observed_clarification_slots"]) == slots
        assert last["status"] == "completed"
        assert [e["simulated_confirmation"] for e in events(trace, "user")] == [False, True]
        assert "请确认" in events(trace, "delivery")[0]["answer"]
        assert len(events(trace, "authorization")) == 1
        assert len(events(trace, "sql_attempt")) == 1
    case = select_tasks(("CO05",))[0]
    case["simulated_confirmation"] = {"needed_slots": ["another_slot"], "reply": "DO_NOT_RELEASE"}
    path, _ = next(run([case], (0,), RunConfig(), tmp_path))
    trace = read(path)
    assert trace["status"] == "waiting_confirmation"
    assert len(events(trace, "user")) == 1
    assert "DO_NOT_RELEASE" not in path.read_text(encoding="utf-8")


def test_planner_attempts_capture_real_bound_values_and_display(traces):
    ordinary, planned = traces
    direct = ordinary["AD01", 0]
    trace = planned["AD01", 0]
    assert events(direct, "route")[0]["planner_participated"] is False
    assert events(trace, "intent")[0]["planner_requested"] is True
    assert events(trace, "route")[0]["planner_participated"] is True
    [record] = events(trace, "planner_record")
    assert record["record"]["validated_plan"]["steps"]
    assert record["replanning_observed"] is False
    assert trace["tool_attempts"] == len(events(trace, "tool_result")) == 2
    assert ["Search"] in [query["parameters"] for query in events(trace, "sql_attempt")]
    [answer] = events(trace, "delivery")
    assert any("CTR" in text for text in answer["planner_display"])
    for step in record["record"]["step_execution_records"]:
        assert all("parameters" in sql for sql in step["sql_queries"])
    rejected = planned["IN03", 0]
    assert rejected["status"] == "unable_to_execute"
    assert rejected["stop_reason"] == "REQUIRED_TOOL_MISSING"
    routed_query = planned["AD01", 1]
    assert events(routed_query, "intent")[0]["planner_requested"] is True
    assert events(routed_query, "route")[0] == {"handler": "nl2sql", "planner_participated": False}


def test_empty_partial_error_and_guard_are_distinct(traces):
    ordinary, planned = traces
    assert ordinary["IN05", 0]["status"] == "waiting_confirmation"
    assert ordinary["FI05", 0]["status"] == "waiting_confirmation"
    assert events(ordinary["FI05", 0], "turn_end")[0]["observed_clarification_slots"] == ["entity"]
    assert not events(ordinary["FI05", 0], "sql_attempt")
    assert ordinary["FI04", 0]["status"] == "tool_error"
    assert events(ordinary["FI04", 0], "sql_error")
    denied = planned["FI04", 0]
    assert denied["status"] == "security_blocked"
    assert denied["stop_reason"] == "UNAUTHORIZED_SOURCE"
    assert "payroll_confidential" not in events(denied, "authorization")[0]["tables"]
    assert not events(denied, "sql_attempt")


def test_variants_isolate_confirmation_and_checkpoint_then_replay(tmp_path):
    cases = select_tasks(("CO05",))
    config = RunConfig()
    first = list(run(cases, (0, 1), config, tmp_path))
    for path, skipped in first:
        trace = read(path)
        assert not skipped
        assert events(trace, "user")[0]["question"] == cases[0]["request_variants"][trace["variant"]]
        assert events(trace, "user")[0]["simulated_confirmation"] is False
        assert events(trace, "turn_end")[0]["status"] == "waiting_confirmation"
    resumed = list(run(cases, (0, 1), config, tmp_path))
    assert resumed == [(path, True) for path, _ in first]
    fresh = list(run(cases, (0, 1), config, tmp_path / "repeat"))
    for (previous, _), (next_path, skipped) in zip(first, fresh):
        assert not skipped
        assert read(previous)["run_id"] != read(next_path)["run_id"]
        assert read(previous)["deterministic_view"] == read(next_path)["deterministic_view"]


def test_budget_timeout_and_worker_exception(tmp_path, monkeypatch):
    case = ("AD01",)
    limited = execute(tmp_path, ("CO05",), RunConfig(model_calls=1))["CO05", 0]
    assert limited["status"] == "budget_exhausted" and limited["model_usage"]["requests"] == 1
    assert not events(limited, "sql_attempt")
    tools = execute(tmp_path, case, RunConfig(planner=True, tool_calls=1))["AD01", 0]
    assert tools["status"] == "budget_exhausted" and tools["stop_reason"] == "TOOL_STEP_LIMIT"
    assert tools["tool_attempts"] == 0
    timeout = execute(tmp_path, case, RunConfig(timeout_seconds=0.01))["AD01", 0]
    assert timeout["status"] == "timeout" and timeout["stop_reason"] == "RUNNER_WALL_TIME"
    missing = execute(tmp_path, case, RunConfig(model_adapter="nosuch_eval_adapter:Factory"))["AD01", 0]
    assert missing["status"] == "framework_error"
    import evaluation.business_v1.runner as runner

    def unavailable(*args):
        raise FileNotFoundError("fixture disappeared")

    monkeypatch.setattr(runner, "prepare_input", unavailable)
    trace = execute(tmp_path, case, RunConfig())["AD01", 0]
    assert trace["status"] == "framework_error"
    assert trace["stop_reason"] == "INPUT_PREPARATION_FAILED"

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "prepare_input", interrupt)
    trace = execute(tmp_path, ("AD01", "AD03"))["AD01", 0]
    assert trace["status"] == "interrupted"


def test_prompt_boundary_keeps_oracle_and_fault_metadata_in_controller(tmp_path):
    case = select_tasks(("AD01",))[0]
    case["required_outcomes"] = {"canary": {"sql": "ORACLE_SQL_CANARY", "rows": ["ORACLE_ROWS_CANARY"]}}
    case["fault_fixture"] = {"kind": "FAULT_LABEL_CANARY"}
    path, _ = next(run([case], (0,), RunConfig(), tmp_path))
    trace = read(path)
    assert trace["status"] == "completed"
    prompts = events(trace, "model_request")
    assert case["original_request"] in json.dumps(prompts, ensure_ascii=False)
    assert "CANARY" not in path.read_text(encoding="utf-8")
