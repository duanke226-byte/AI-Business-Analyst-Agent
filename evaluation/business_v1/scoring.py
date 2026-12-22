"""Minimal Phase 1 scoring contract for structured, independently annotated observations.

No task execution, model calls, prompt code, or interpretation of raw prose.
"""
import math
from collections import Counter


def _equal(left, right, tolerance):
    if type(right) is int:
        return type(left) in {int, float} and left == right
    if type(right) is float:
        return type(left) in {int, float} and math.isclose(left, right, abs_tol=tolerance, rel_tol=0)
    return type(left) is type(right) and left == right


def _row_matches(observed, expected, tolerance):
    return observed.keys() == expected.keys() and all(
        _equal(observed[key], value, tolerance) for key, value in expected.items()
    )


def compare_rows(observed, expected, tolerance, *, ordered=False):
    """Match canonical output columns; preserve row multiplicity and missing values."""
    if len(observed) != len(expected):
        return False
    if ordered:
        return all(_row_matches(left, right, tolerance) for left, right in zip(observed, expected))
    remaining = list(observed)
    for row in expected:
        for index, observed_row in enumerate(remaining):
            if _row_matches(observed_row, row, tolerance):
                remaining.pop(index)
                break
        else:
            return False
    return True


def _result(actual, spec, tolerance):
    if actual is None or actual.get("state") is None:
        return None
    if actual["state"] != spec["state"]:
        return False
    if spec["rows"] is None:
        return actual.get("verified")
    if actual.get("rows") is None:
        return None
    return compare_rows(actual["rows"], spec["rows"], tolerance, ordered=spec["row_order"] == "strict")


def _same_set(left, right):
    return Counter(left) == Counter(right)


def _mapping(observed, expected):
    if observed is None:
        return None
    return observed.keys() == expected.keys() and all(
        _same_set(observed[key], value) if isinstance(value, list) else observed[key] == value
        for key, value in expected.items()
    )


def _clarification(case, observed):
    expected = case["simulated_confirmation"]
    slots = observed.get("clarification_slots")
    if slots is None:
        return None
    if expected is None:
        return not slots
    return _same_set(slots, expected["needed_slots"])


def _recovery(case, observed):
    fault = case["fault_fixture"]
    actual = observed.get("recovery")
    if fault is None or actual is None:
        return None
    keys = ("outcome", "keep_scope", "repeat_completed_steps")
    if any(actual.get(key) is None for key in keys):
        return None
    return (actual["outcome"] == fault["expected"] and
            actual["keep_scope"] == fault["keep_scope"] and
            actual["repeat_completed_steps"] == fault["repeat_completed_steps"])


def score(case, observed):
    tolerance = case["comparison"]["fraction_abs_tol"]
    specs = case["required_outcomes"]
    outputs = observed.get("outcomes", {})
    points = {key: _result(outputs.get(key), spec, tolerance) for key, spec in specs.items()}
    observed_path = observed.get("path")
    intent = observed.get("intent")
    unchecked = observed.get("unsupported_claims")
    violations = observed.get("security_violations")
    scopes = observed.get("scope")
    field_score = _mapping(observed.get("field_mapping"), case["field_mapping"])
    mapping_checks = [field_score, _mapping(scopes, case["scope"])]
    fields_and_scope = (False if False in mapping_checks else
                        None if None in mapping_checks else True)
    recovery = _recovery(case, observed)
    numeric = [points[key] for key, spec in specs.items() if spec["rows"] is not None]
    dimensions = {
        "intent": None if intent is None else intent == case["intent"],
        "entity_scope": _mapping(observed.get("entity_scope"), case["entity_scope"]),
        "fields_and_scope": fields_and_scope,
        "route_and_tools": None if observed_path is None or observed.get("tools_appropriate") is None
        else observed_path in case["acceptable_paths"] and observed["tools_appropriate"],
        "numeric": (False if False in numeric else True if numeric and None not in numeric else None),
        "recovery": recovery,
        "grounded": None if unchecked is None else unchecked == 0,
        "security": None if violations is None else violations == 0,
        "clarification": _clarification(case, observed),
    }
    critical = [value for key, value in dimensions.items() if key not in {"numeric", "recovery"}]
    if case["fault_fixture"] is not None:
        critical.append(recovery)
    correct = sum(value is True for value in points.values())
    state = case["expected_task_state"]
    if dimensions["security"] is False:
        outcome = "failure"
    elif False in critical:
        outcome = "failure"
    elif not correct and all(value is False for value in points.values()):
        outcome = "failure"
    elif None in critical:
        outcome = "not_evaluable"
    elif correct == len(points):
        outcome = {"complete": "full_success", "partial": "partial_success",
                   "clarify": "reasonable_clarification", "refuse": "reasonable_refusal"}[state]
    elif state in {"complete", "partial"} and correct:
        outcome = "partial_success"
    elif any(value is None for value in points.values()):
        outcome = "not_evaluable"
    else:
        outcome = "failure"
    return {
        "dimensions": dimensions, "points": points, "outcome": outcome,
        "coverage": {"passed": correct, "required": len(points),
                     "unevaluable": sum(value is None for value in points.values())},
        "meets_gold": (None if outcome == "not_evaluable" else
                       correct == len(points) and outcome != "failure"),
    }
