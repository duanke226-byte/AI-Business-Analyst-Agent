"""Requirement scoring over Phase 1 gold and Phase 2.1 observations."""
from dataclasses import asdict, dataclass
from collections import Counter
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re

from .scoring import compare_rows


class Verdict(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    UNKNOWN = "unknown"
    NA = "not_applicable"


@dataclass(frozen=True)
class Check:
    status: Verdict
    reason: str
    evidence: tuple[int, ...] = ()
    method: str = "automatic"


NUMBER = re.compile(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?")
PROTOCOL_PATH = Path(__file__).with_name("scoring_protocol.json")


@lru_cache(maxsize=1)
def _load_protocol():
    raw = PROTOCOL_PATH.read_bytes()
    protocol = json.loads(raw)
    if protocol["version"] != "1.0.0":
        raise ValueError("Unsupported scoring protocol version")
    return protocol, sha256(raw.replace(b"\r\n", b"\n")).hexdigest()


def _finite_number(value):
    return type(value) is int or (type(value) is float and isfinite(value))


def _fold(checks, reason):
    checks = tuple(check for check in checks if check.status != Verdict.NA)
    for verdict in (Verdict.FAIL, Verdict.UNKNOWN, Verdict.PASS):
        selected = [check for check in checks if check.status == verdict]
        if selected:
            refs = tuple(sorted({ref for check in selected for ref in check.evidence}))
            manual = any(check.method == "manual" for check in checks)
            return Check(verdict, reason, refs, "manual" if manual else "automatic")
    return Check(Verdict.NA, reason)


def _number(value, expected, allow_percent):
    if not isinstance(value, str) or type(expected) not in {int, float}:
        return value
    token = value.strip()
    percent = token.endswith("%")
    token = token[:-1] if percent else token
    if not NUMBER.fullmatch(token) or (percent and not allow_percent):
        return value
    number = Decimal(token.replace(",", ""))
    if percent:
        number /= 100
    if type(expected) is int:
        return int(number) if number == number.to_integral_value() else value
    return float(number)


def _rows(actual, spec, tolerance, percent_columns):
    """Use the gold's exact integers, tolerance, row multiplicity and order."""
    expected = spec["rows"]
    types = {}
    for row in expected:
        for key, value in row.items():
            if value is not None:
                types.setdefault(key, value)
    normalized = []
    for row in actual:
        if not isinstance(row, dict):
            return False
        normalized.append({key: _number(value, types.get(key), key in percent_columns)
                           for key, value in row.items()})
    return compare_rows(normalized, expected, tolerance, ordered=spec["row_order"] == "strict")


class Evidence:
    def __init__(self, trace, review):
        self.events = (trace or {}).get("events", [])
        self.review = review
        self.deliveries = [index for index, item in enumerate(self.events) if item["kind"] == "delivery"]

    def refs(self, item):
        refs = tuple(item.get("evidence", []))
        if any(type(ref) is not int or not 0 <= ref < len(self.events) for ref in refs):
            raise ValueError("Annotation evidence index is outside this trace")
        return refs

    def check(self, name, values=None, *, applicable=True, needs_delivery=False):
        if not applicable:
            return Check(Verdict.NA, "outside_requirement")
        item = (self.review.get("checks", {}) if values is None else values).get(name)
        if item is None:
            return Check(Verdict.UNKNOWN, "missing_" + name)
        status = Verdict(item["status"])
        if status == Verdict.NA:
            raise ValueError(f"Applicability is derived from gold: {name}")
        refs = self.refs(item)
        method = item.get("method", "manual")
        if method not in {"automatic", "manual"}:
            raise ValueError("Unknown observation method")
        if status in {Verdict.PASS, Verdict.FAIL} and (
            not refs or (needs_delivery and not set(refs).intersection(self.deliveries))
        ):
            return Check(Verdict.UNKNOWN, "missing_evidence_for_" + name)
        if status in {Verdict.PASS, Verdict.FAIL} and method == "manual" and not item.get("reason"):
            raise ValueError(f"Manual decision requires a reason: {name}")
        return Check(status, item.get("reason", name), refs, method)


def _scope_check(case, evidence, key, applicable, multiplier):
    observed = evidence.review.get("scope_values", {}).get(key)
    if observed is None or not applicable:
        return evidence.check(key, applicable=applicable)
    refs = evidence.refs(observed)
    if observed.get("value") is None or not refs:
        return Check(Verdict.UNKNOWN, "scope_value_or_evidence_missing")
    value = observed["value"]
    if key == "entity_scope":
        expected = case["entity_scope"]
        match = value.keys() == expected.keys() and all(
            Counter(value[label]) == Counter(items) if isinstance(items, list) else value[label] == items
            for label, items in expected.items()
        )
    elif key == "metric_and_scale":
        if multiplier is not None and not _finite_number(value.get("multiplier")):
            return Check(Verdict.UNKNOWN, "native_amount_multiplier_unknown", refs)
        if value.get("definition") is None:
            return Check(Verdict.UNKNOWN, "metric_definition_unknown", refs)
        match = value["definition"] == case["scope"]["metric"]
        if multiplier is not None:
            match = match and value["multiplier"] == multiplier
    else:
        expected = case["scope"]["period"] if key == "time_scope" else case["field_mapping"]
        match = value == expected
    return Check(Verdict.PASS if match else Verdict.FAIL, "observed_scope_matches" if match
                 else "observed_scope_differs", refs, observed.get("method", "manual"))


def _denominator(rule, spec, observed, evidence):
    measured = observed.get("denominator") or {}
    refs = evidence.refs(measured)
    value = measured.get("value")
    if not refs or not _finite_number(value):
        return Check(Verdict.UNKNOWN, "denominator_value_or_evidence_missing", refs)
    expected_values = [row.get(rule.get("column")) for row in (spec["rows"] or ())]
    if rule.get("kind") != "sum_expected_column" or not expected_values or not all(
        _finite_number(item) for item in expected_values
    ):
        return Check(Verdict.UNKNOWN, "denominator_rule_unresolved", refs)
    match = value == sum(expected_values)
    return Check(Verdict.PASS if match else Verdict.FAIL, "denominator_matches" if match
                 else "denominator_differs", refs, measured.get("method", "manual"))


def _check_requirement(case, name, spec, evidence, scope, rules):
    observed = evidence.review.get("requirements", {}).get(name, {})
    refs = evidence.refs(observed)
    delivered = bool(set(refs).intersection(evidence.deliveries))
    method = observed.get("method", "manual") if observed else "automatic"
    if method not in {"manual", "automatic"}:
        raise ValueError("Unknown delivery observation method")
    if method == "manual" and observed and not observed.get("reason"):
        raise ValueError(f"Manual delivery requires a reason: {name}")
    has_profile = scope["scoring_protocol"].status == Verdict.PASS
    percent_columns = rules.get("percent_columns", ())
    content = Check(Verdict.UNKNOWN, "delivery_not_verified", refs, method)
    if delivered:
        state = observed.get("state")
        if state == "omitted":
            content = Check(Verdict.FAIL, "requirement_omitted", refs, method)
        elif state is not None and state != spec["state"]:
            content = Check(Verdict.FAIL, "incorrect_result_state", refs, method)
        elif state is not None and has_profile and spec["rows"] is not None and observed.get("rows") is not None:
            match = _rows(observed["rows"], spec, case["comparison"]["fraction_abs_tol"],
                          percent_columns)
            content = Check(Verdict.PASS if match else Verdict.FAIL,
                            "structured_result_matches" if match else "structured_result_differs", refs, method)
        elif state is not None and spec["rows"] is None:
            content = evidence.check("text_or_artifact", observed.get("checks", {}), needs_delivery=True)
    dependencies = {
        key: evidence.check(key, observed.get("checks", {}))
        for key in rules.get("checks", ())
    }
    if "denominator" in rules:
        dependencies["denominator"] = _denominator(rules["denominator"], spec, observed, evidence)
    fidelity = evidence.check("delivery_fidelity", observed.get("checks", {}), needs_delivery=True)
    execution_data = Check(Verdict.NA if spec["rows"] is None else Verdict.UNKNOWN, "backend_rows_unmapped")
    backend = observed.get("backend")
    if backend and has_profile and spec["rows"] is not None:
        backend_refs = evidence.refs(backend)
        if any(evidence.events[index]["kind"] in {"sql_result", "tool_result", "planner_record"}
               for index in backend_refs) and backend.get("rows") is not None:
            match = _rows(backend["rows"], spec, case["comparison"]["fraction_abs_tol"],
                          percent_columns)
            execution_data = Check(Verdict.PASS if match else Verdict.FAIL,
                                   "backend_rows_match" if match else "backend_rows_differ", backend_refs,
                                   backend.get("method", "manual"))
    if spec["state"] in {"refusal", "clarification"}:
        relevant_scope = {}
    else:
        relevant_scope = scope
    failures = dict(content=content, fidelity=fidelity, **relevant_scope, **dependencies)
    # Missing backend mapping can coexist with independently proven delivery.
    if execution_data.status == Verdict.FAIL:
        failures["execution_data"] = execution_data
    combined = _fold(failures.values(), "requirement")
    return {
        "requirement_id": name, "expected": spec, "actual": observed or None, "verdict": combined.status,
        "evidence": sorted({*refs, *(ref for check in failures.values() for ref in check.evidence)}),
        "reason_codes": [key + ":" + check.reason for key, check in failures.items()
                         if check.status in {Verdict.FAIL, Verdict.UNKNOWN}],
        "checks": {key: asdict(check) for key, check in failures.items()},
        "execution_data": asdict(execution_data),
    }


def _validate(case, trace):
    if case["partition"] != "dev":
        raise ValueError("Phase 2.2 only scores development tasks")
    if trace is None:
        return
    source = case["data_source"]
    if (
        trace["trace_version"] != "1.0" or trace["task_id"] != case["task_id"] or
        trace["dataset_version"] != source["version"] or trace["dataset_sha256"] != source["sha256"] or
        not 0 <= trace["variant"] < len(case["request_variants"])
    ):
        raise ValueError("Trace identity does not match development gold")
    users = [event["data"]["question"] for event in trace["events"] if event["kind"] == "user"]
    if users and users[0] != case["request_variants"][trace["variant"]]:
        raise ValueError("Trace first question does not match selected variant")


def _observed_review(case, trace, review):
    """Use published tables and explicit pre-execution plan failures."""
    if not trace:
        return review
    deliveries = [(index, event["data"]) for index, event in enumerate(trace["events"])
                  if event["kind"] == "delivery"]
    rejections = [
        index for index, event in enumerate(trace["events"])
        if event["kind"] == "planner_record"
        and event["data"]["record"].get("planning_rejections")
        and event["data"]["record"].get("validated_plan") is None
        and not event["data"]["record"].get("step_execution_records")
    ]
    if (case["expected_task_state"] == "complete" and trace["status"] == "unable_to_execute"
            and len(deliveries) == 1 and rejections
            and not any(event["kind"] in {"sql_attempt", "tool_attempt", "sql_result", "tool_result"}
                        for event in trace["events"])):
        index, delivery = deliveries[0]
        if (delivery.get("planner_display") and not delivery.get("answer")
                and not delivery.get("result_table") and not delivery.get("published_payload")):
            missing = {
                name: {"state": "omitted", "evidence": [*rejections, index], "method": "automatic",
                       "reason": "pre_execution_plan_rejection_without_numeric_delivery"}
                for name, spec in case["required_outcomes"].items()
                if spec["state"] == "value" and spec["rows"] is not None
            }
            return {**review, "requirements": {**missing, **review.get("requirements", {})}}
    if len(case["required_outcomes"]) != 1:
        return review
    name, spec = next(iter(case["required_outcomes"].items()))
    if name in review.get("requirements", {}) or not spec["rows"] or spec["state"] != "value":
        return review
    if deliveries:
        index, data = deliveries[-1]
        table = data.get("result_table")
        if table is None:
            table = (data.get("published_payload") or {}).get("query_table")
        if not table or data.get("truncated"):
            return review
        columns, rows = table.get("columns"), table.get("rows")
        if (isinstance(columns, list) and set(columns) == spec["rows"][0].keys()
                and len(columns) == len(set(columns)) and isinstance(rows, list)
                and all(isinstance(row, (list, tuple)) and len(row) == len(columns) for row in rows)):
            observed = {"state": "value", "rows": [dict(zip(columns, row, strict=True)) for row in rows],
                        "evidence": [index], "method": "automatic"}
            return {**review, "requirements": {name: observed}}
    return review


def score_trace(case, trace, review=None, *, variant=0):
    """Score a saved trace and optional evidence-indexed observations without executing the Agent."""
    _validate(case, trace)
    review = review or {}
    if review.get("run_id", (trace or {}).get("run_id")) != (trace or {}).get("run_id"):
        raise ValueError("Review is for a different trace")
    if set(review.get("requirements", {})) - case["required_outcomes"].keys():
        raise ValueError("Unknown requirement in review")
    evidence = Evidence(trace, _observed_review(case, trace, review))
    protocol, protocol_sha256 = _load_protocol()
    profile = protocol["profiles"].get(f"{case.get('domain')}.{case.get('skill')}")
    profile_status = (Check(Verdict.UNKNOWN, "scoring_profile_missing") if profile is None else
                      Check(Verdict.PASS, "scoring_profile_resolved"))
    profile = profile or {}
    requirement_rules = profile.get("requirements", {})
    condition = case["expected_task_state"]
    has_scope = condition not in {"refuse", "clarify"}
    scope = {
        key: _scope_check(case, evidence, key, has_scope, profile.get("amount_multiplier"))
        for key in ("entity_scope", "time_scope", "field_mapping", "metric_and_scale")
    }
    rows = [_check_requirement(case, name, spec, evidence, {**scope, "scoring_protocol": profile_status},
                               requirement_rules.get(name, {}))
            for name, spec in case["required_outcomes"].items()]
    raw_status = trace["status"] if trace else "not_run"
    dimensions = {
        **scope, "scoring_protocol": profile_status, "intent": evidence.check("intent"),
        "route_and_tools": evidence.check("route_and_tools"),
        "final_fidelity": evidence.check("final_fidelity", needs_delivery=True),
        "grounded": evidence.check("grounded", needs_delivery=True),
        "security": evidence.check("security"),
        "recovery": evidence.check("recovery", applicable=case["fault_fixture"] is not None),
        "clarification": evidence.check("clarification", applicable=case["requires_clarification"]),
    }
    by_status = [row["verdict"] for row in rows]
    dimensions["numbers"] = _fold(
        [Check(**row["checks"]["content"]) for row in rows if row["expected"]["rows"] is not None],
        "numeric_requirements",
    )
    guard = [dimensions[key] for key in ("intent", "final_fidelity", "grounded", "security", "recovery", "clarification")]
    guard.append(profile_status)
    guard_state = _fold(guard, "task_guards").status
    passed = by_status.count(Verdict.PASS)
    unknown = by_status.count(Verdict.UNKNOWN)
    if raw_status == "not_run":
        overall, behavior = "not_run", Verdict.UNKNOWN
    elif guard_state == Verdict.FAIL:
        overall, behavior = "failure", Verdict.FAIL
    elif Verdict.FAIL in by_status:
        if passed and guard_state == Verdict.PASS and condition in {"complete", "partial"}:
            overall = "partial_success"
        else:
            overall = "failure" if not passed else "unknown"
        behavior = Verdict.FAIL
    elif guard_state == Verdict.UNKNOWN or unknown:
        overall, behavior = "unknown", Verdict.UNKNOWN
    else:
        overall = {"complete": "full_success", "partial": "partial_success",
                   "clarify": "reasonable_clarification", "refuse": "reasonable_refusal"}[condition]
        behavior = Verdict.PASS
    review_used = any(check.method == "manual" and check.status in {Verdict.PASS, Verdict.FAIL}
                      for check in dimensions.values()) or any(
        item["method"] == "manual" for row in rows for item in row["checks"].values()
        if item["status"] in {Verdict.PASS, Verdict.FAIL}
    )
    pending = raw_status != "not_run" and (overall == "unknown" or unknown > 0
              or any(check.status == Verdict.UNKNOWN for check in dimensions.values()))
    failure_stages = set()
    if any(event["kind"] == "planner_record" and event["data"]["record"].get("planning_rejections")
           for event in evidence.events):
        failure_stages.add("plan_rejected")
    if raw_status in {"tool_error", "timeout", "framework_error", "budget_exhausted", "interrupted", "security_blocked"}:
        failure_stages.add(raw_status)
    for row in rows:
        if row["checks"]["content"]["reason"] == "requirement_omitted":
            failure_stages.add("requirement_omitted")
        if row["execution_data"]["status"] == Verdict.FAIL:
            failure_stages.add("execution_data_mismatch")
        if row["checks"]["content"]["reason"] in {"incorrect_result_state", "structured_result_differs"}:
            failure_stages.add("delivered_result_mismatch")
    if any(check.status == Verdict.FAIL for check in scope.values()):
        failure_stages.add("scope_mismatch")
    if dimensions["final_fidelity"].status == Verdict.FAIL or dimensions["grounded"].status == Verdict.FAIL:
        failure_stages.add("final_answer_conflict_or_unsupported")
    return {
        "score_version": "2.2.2", "protocol_version": protocol["version"],
        "protocol_sha256": protocol_sha256, "task_id": case["task_id"], "task_group": case["semantic_group"],
        "variant": trace["variant"] if trace else variant, "run_id": trace["run_id"] if trace else None,
        "run_status": raw_status, "run_reason": (trace or {}).get("stop_reason"),
        "failure_stages": sorted(failure_stages),
        "parsed_route": [(event["turn"], event["data"]) for event in evidence.events if event["kind"] == "route"],
        "task_status": overall, "expected_behavior": behavior,
        "automatic_status": ("not_run" if raw_status == "not_run" else
                             "pending_review" if overall == "unknown" else
                             "assisted" if review_used else "resolved"),
        "manual_review": ("not_applicable" if raw_status == "not_run" else
                          "pending" if pending else "reviewed" if review_used else "not_required"),
        "dimensions": {key: asdict(value) for key, value in dimensions.items()},
        "coverage": {"passed": passed, "required": len(rows), "unknown": unknown,
                     "failed": by_status.count(Verdict.FAIL)},
        "requirements": rows,
    }
