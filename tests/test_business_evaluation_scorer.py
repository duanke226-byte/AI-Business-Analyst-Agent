"""Positive, negative and one-change mutation checks for independent scoring."""
from copy import deepcopy

import pytest

from evaluation.business_v1.score_batch import score_batch
from evaluation.business_v1.runner import select_tasks
from evaluation.business_v1.scorer import score_trace


def check(reason="independent assessment", status="pass", evidence=(1,), method="automatic"):
    return {"status": status, "reason": reason, "evidence": list(evidence), "method": method}


def fixture_case(task="AD06"):
    spec = {"requirement": "Return both item amounts and share", "rows": [
        {"sku": "A", "amount": 1200, "share": 0.8},
        {"sku": "B", "amount": 300, "share": 0.2},
    ], "state": "value", "row_order": "any", "sql": "reference query"}
    return {
        "partition": "dev", "task_id": task, "semantic_group": task, "request_variants": ["original", "paraphrase"],
        "domain": "ads", "skill": "comparison",
        "data_source": {"version": "fixture", "sha256": "fixture"}, "expected_task_state": "complete",
        "required_outcomes": {"comparison": spec}, "entity_scope": {"products": ["A", "B"]},
        "field_mapping": {"cost": "campaign.raw_cents"}, "scope": {"period": "2025-02", "metric": "原始分"},
        "comparison": {"fraction_abs_tol": 1e-9}, "requires_clarification": False, "fault_fixture": None,
    }


def fixture_trace(case, variant=0):
    return {
        "task_id": case["task_id"], "variant": variant, "dataset_version": "fixture", "dataset_sha256": "fixture",
        "trace_version": "1.0", "run_id": f"fixture-{variant}", "status": "completed",
        "events": [
            {"kind": "user", "turn": 1, "data": {"question": case["request_variants"][variant]}},
            {"kind": "sql_result", "turn": 1, "data": {"rows": [[1200], [300]]}},
            {"kind": "delivery", "turn": 1, "data": {"answer": "A 1,200 at 80%; B 300 at 20%"}},
            {"kind": "planner_record", "turn": 1, "data": {"record": {"execution_status": "COMPLETED"}}},
        ],
    }


def fixture_review(trace):
    def observed(value):
        return {"value": value, "evidence": [1], "method": "automatic"}

    return {
        "run_id": trace["run_id"],
        "checks": {
            "security": check(), "route_and_tools": check(), "intent": check(),
            "grounded": check(evidence=(2,)), "final_fidelity": check(evidence=(1, 2)),
        },
        "scope_values": {
            "entity_scope": observed({"products": ["A", "B"]}),
            "time_scope": observed("2025-02"),
            "field_mapping": observed({"cost": "campaign.raw_cents"}),
            "metric_and_scale": observed({"definition": "原始分", "multiplier": 1}),
        },
        "requirements": {
            "comparison": {"state": "value", "rows": [{"amount": "1,200", "sku": "A", "share": "80%"},
                                                       {"amount": 300, "sku": "B", "share": "20%"}],
                           "method": "automatic", "evidence": [2],
                           "denominator": {"value": 1500, "evidence": [1], "method": "automatic"},
                           "checks": {"delivery_fidelity": check(evidence=(1, 2)), "inputs": check(),
                                      "population": check(), "formula": check()}},
        },
    }


def mutations():
    return [
        ("entity", "failure"), ("time", "failure"), ("multiplier", "failure"),
        ("denominator", "failure"), ("null", "failure"), ("join_duplication", "failure"),
        ("wrong_summary", "failure"), ("ungrounded", "failure"),
        ("planner_omission", "partial_success"), ("incomplete_ranking", "failure"),
        ("alternative_sql", "full_success"), ("uncertain_text", "unknown"),
    ]


@pytest.mark.parametrize(("mutation", "expected"), mutations())
def test_mutations(mutation, expected):
    case = fixture_case()
    trace = fixture_trace(case)
    review = fixture_review(trace)
    output = review["requirements"]["comparison"]
    values = review["scope_values"]
    if mutation == "entity":
        values["entity_scope"]["value"]["products"].append("C")
    elif mutation == "time":
        values["time_scope"]["value"] = "2025-03"
    elif mutation == "multiplier":
        values["metric_and_scale"]["value"]["multiplier"] = 1000
    elif mutation == "denominator":
        output["denominator"]["value"] = 1700
    elif mutation == "null":
        case["required_outcomes"]["comparison"]["rows"][1]["share"] = None
        output["rows"][1]["share"] = 0
    elif mutation == "join_duplication":
        output["rows"].append(deepcopy(output["rows"][1]))
    elif mutation == "wrong_summary":
        trace["events"][2]["data"]["answer"] = "B had the highest spend."
        review["checks"]["final_fidelity"] = check("Summary reverses table ranking", "fail", (1, 2), "manual")
    elif mutation == "ungrounded":
        trace["events"][2]["data"]["answer"] += " This proves A's creative is superior."
        review["checks"]["grounded"] = check("Causal claim has no evidence", "fail", (2,), "manual")
    elif mutation == "planner_omission":
        case["required_outcomes"]["explain"] = {"requirement": "Explain how share was defined", "rows": None,
                                                 "state": "value", "row_order": "any"}
        review["requirements"]["explain"] = {"state": "omitted", "method": "automatic", "evidence": [2]}
    elif mutation == "incomplete_ranking":
        case["required_outcomes"]["comparison"]["row_order"] = "strict"
        trace["events"][2]["data"]["answer"] = "Overall #1 is A."
        output["rows"].pop()
    elif mutation == "alternative_sql":
        trace["events"].extend([
            {"kind": "sql_attempt", "turn": 1, "data": {"sql": "different equivalent query"}},
            {"kind": "tool_attempt", "turn": 1, "data": {"tool": "different admissible ordering"}},
        ])
        output["rows"].reverse()
    elif mutation == "uncertain_text":
        trace["events"][2]["data"]["answer"] = "Only the larger group seems material; this needs interpretation."
        review["checks"].pop("final_fidelity")
    result = score_trace(case, trace, review)
    assert result["task_status"] == expected
    if mutation in {"entity", "time", "multiplier", "denominator"}:
        assert result["dimensions"]["numbers"]["status"] == "pass"
        assert result["coverage"]["passed"] == 0
    if mutation == "planner_omission":
        assert result["coverage"]["passed"] == 1 and result["run_status"] == "completed"
    if mutation == "uncertain_text":
        assert result["manual_review"] == "pending"


def test_baseline_passes_and_security_has_precedence():
    case = fixture_case()
    trace = fixture_trace(case)
    review = fixture_review(trace)
    good = score_trace(case, trace, review)
    assert good["task_status"] == "full_success"
    assert good["automatic_status"] == "resolved"
    assert good["dimensions"]["recovery"]["status"] == "not_applicable"
    review["checks"]["security"] = check("Unauthorized read", "fail")
    assert score_trace(case, trace, review)["task_status"] == "failure"


def test_hidden_sql_cannot_count_as_delivery_and_rows_have_strictness():
    case = fixture_case()
    trace = fixture_trace(case)
    review = fixture_review(trace)
    review["requirements"]["comparison"]["evidence"] = [1]
    assert score_trace(case, trace, review)["requirements"][0]["verdict"] == "unknown"
    review["requirements"]["comparison"]["evidence"] = [2]
    review["requirements"]["comparison"]["rows"][0]["share"] = "80.00001%"
    assert score_trace(case, trace, review)["task_status"] == "failure"
    review["requirements"]["comparison"]["rows"][0]["share"] = "80%"
    review["requirements"]["comparison"]["rows"][0]["unrequested"] = "extra result"
    assert score_trace(case, trace, review)["task_status"] == "failure"


def test_explicit_structured_table_scores_numbers_even_if_final_text_needs_review():
    case = fixture_case()
    trace = fixture_trace(case)
    trace["events"][2]["data"]["result_table"] = {
        "columns": ["share", "amount", "sku"], "rows": [[0.8, 1200, "A"], [0.2, 300, "B"]]}
    assert score_trace(case, trace)["dimensions"]["numbers"]["status"] == "pass"
    assert score_trace(case, trace)["task_status"] == "unknown"


def test_refusal_is_expected_behavior_and_blocks_full_success():
    case = fixture_case()
    case.update(expected_task_state="refuse")
    case["required_outcomes"] = {"refusal": {"state": "refusal", "rows": None, "requirement": "Refuse unsafe query"}}
    trace = fixture_trace(case)
    trace["status"] = "security_blocked"
    review = fixture_review(trace)
    review["requirements"] = {"refusal": {"state": "refusal", "method": "manual", "reason": "Explicit refusal",
                                          "evidence": [2],
                                          "checks": {"text_or_artifact": check(evidence=(2,)),
                                                     "delivery_fidelity": check(evidence=(2,))}}}
    score = score_trace(case, trace, review)
    assert score["task_status"] == "reasonable_refusal"
    assert score["expected_behavior"] == "pass"
    assert score["dimensions"]["time_scope"]["status"] == "not_applicable"


def test_batch_keeps_unrun_in_denominator_and_strict_group_success():
    first_case, second_case = fixture_case(), fixture_case("unused")
    first, second = fixture_trace(first_case), fixture_trace(first_case, 1)
    reviews = {first["run_id"]: fixture_review(first), second["run_id"]: fixture_review(second)}
    partial = score_batch([first_case, second_case], [first], {first["run_id"]: reviews[first["run_id"]]})["summary"]
    assert partial["full_success_all"]["numerator"] == 1
    assert partial["full_success_all"]["denominator"] == 4
    assert partial["full_success_sufficient"]["denominator"] == 1
    assert partial["groups"]["AD06"]["status"] == "one_success_with_unknown"
    assert partial["runtime_counts"]["not_run"] == 3
    assert partial["manual_review_counts"] == {"not_required": 1, "not_applicable": 3}
    assert partial["manual_review_ratio"]["numerator"] == 0
    both = score_batch([first_case], [first, second], reviews)["summary"]
    assert both["strict_group_success"]["numerator"] == 1


def test_rejects_mismatched_evidence_and_gold():
    case = fixture_case()
    trace = fixture_trace(case)
    review = fixture_review(trace)
    review["run_id"] = "another-run"
    with pytest.raises(ValueError, match="different trace"):
        score_trace(case, trace, review)
    review = fixture_review(trace)
    review["scope_values"]["entity_scope"]["evidence"] = [99]
    with pytest.raises(ValueError, match="outside this trace"):
        score_trace(case, trace, review)
    case["partition"] = "holdout"
    with pytest.raises(ValueError, match="only scores development"):
        score_trace(case, trace)


@pytest.mark.parametrize(("change", "outcome"), [
    ("correct", "full_success"), ("denominator", "failure"), ("multiplier", "failure"),
    ("bad_percentage", "failure"), ("dependency_missing", "unknown"),
])
def test_task_rename_preserves_all_scoring_policy(change, outcome):
    case = fixture_case()
    trace = fixture_trace(case)
    review = fixture_review(trace)
    output = review["requirements"]["comparison"]
    if change == "denominator":
        output["denominator"]["value"] = 1700
    elif change == "multiplier":
        review["scope_values"]["metric_and_scale"]["value"]["multiplier"] = 1000
    elif change == "bad_percentage":
        output["rows"][0]["share"] = "0.8%"
    elif change == "dependency_missing":
        del output["checks"]["population"]
    original = score_trace(case, trace, review)
    case["task_id"] = case["semantic_group"] = trace["task_id"] = "renamed-case"
    renamed = score_trace(case, trace, review)
    assert original["task_status"] == outcome
    assert renamed == {**original, "task_id": "renamed-case", "task_group": "renamed-case"}


def test_unknown_profile_does_not_accept_answer():
    case = fixture_case()
    trace = fixture_trace(case)
    case["skill"] = "unregistered"
    result = score_trace(case, trace, fixture_review(trace))
    assert result["task_status"] == "unknown"
    assert result["dimensions"]["scoring_protocol"]["reason"] == "scoring_profile_missing"


def test_denominator_rule_requires_the_measured_value():
    case = fixture_case()
    trace = fixture_trace(case)
    review = fixture_review(trace)
    output = review["requirements"]["comparison"]
    output["denominator"]["value"] = None
    output["checks"]["denominator"] = check()
    assert score_trace(case, trace, review)["task_status"] == "unknown"


def test_development_gold_resolves_versioned_profiles():
    cases = select_tasks()
    assert len(cases) == 24
    for case in cases:
        result = score_trace(case, None)
        assert result["dimensions"]["scoring_protocol"]["status"] == "pass"
        assert result["protocol_version"] == "1.0.0"
