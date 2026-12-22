"""Run the frozen Phase 4.4 paired benchmark after explicit API authorization."""
import argparse
from collections import Counter
from contextlib import closing
from dataclasses import asdict
import json
import os
from pathlib import Path

from dotenv import get_key

from .build import ROOT, canonical, sha256
from .deepseek_benchmark_transport import (DeepSeekBroker, Ledger, MAX_MICROYUAN, MAX_OUTPUT,
                                            MAX_REGRESSION_REQUESTS, MODEL, THINKING, VERSION)
from .phase3_benchmark import CONFIG, TASKS, benchmark
from .runner import REPO, _revision, select_tasks
from .score_batch import rate, summarize

CHALLENGES = ("AD04", "CO02", "IN01", "FI03")
HISTORY = REPO / "outputs" / "phase3-real"
FROZEN_PLAN = ROOT / "phase44_plan.json"


def read(path):
    return json.loads(path.read_bytes())


def verified_fixture(split):
    folder = ROOT / "fixtures" / split
    manifest = folder / "manifest.json"
    for name, digest in read(manifest)["artifact_sha256"].items():
        if sha256((folder / name).read_bytes()) != digest:
            raise ValueError(f"Fixture integrity check failed: {split}/{name}")
    return sha256(manifest.read_bytes())


def observed_history():
    manifest = HISTORY / "trace-sha256.json"
    traces = read(manifest)
    if len(traces) != 2 * len(TASKS):
        raise ValueError("Original Phase 3 trace count changed")
    for filename, digest in traces.items():
        if sha256((HISTORY / filename).read_bytes()) != digest:
            raise ValueError(f"Original Phase 3 trace changed: {filename}")
    return {name: sha256((HISTORY / name).read_bytes())
            for name in ("plan.json", "results.json", "ledger.json", "trace-sha256.json")}


def make_plan():
    cases = {case["task_id"]: case for case in select_tasks(TASKS + CHALLENGES)}
    arms = []
    for index, task in enumerate(TASKS + CHALLENGES):
        case = cases[task]
        for planner in ((False, True) if index % 2 == 0 else (True, False)):
            arms.append({"task_id": task, "variant": 0, "planner": planner,
                         "cohort": "phase3_retest" if task in TASKS else "development_challenge",
                         "question_sha256": sha256(case["request_variants"][0].encode("utf-8")),
                         "dataset_sha256": case["data_source"]["sha256"],
                         "authorized_tables": case["data_source"]["authorized_tables"],
                         "confirmation_sha256": sha256(canonical(case["simulated_confirmation"]))})
    scripts = ("phase44_benchmark.py", "phase3_benchmark.py", "deepseek_benchmark_transport.py",
               "scorer.py", "scoring.py", "score_batch.py")
    return {"version": "phase-4.4-v1", "arms": arms, "execution_revision": _revision(),
            "code_sha256": {filename: sha256((ROOT / filename).read_bytes().replace(b"\r\n", b"\n"))
                            for filename in scripts},
            "fixture_manifest_sha256": {split: verified_fixture(split) for split in ("dev", "holdout")},
            "phase3_sha256": observed_history(),
            "scoring_protocol_sha256": sha256((ROOT / "scoring_protocol.json").read_bytes().replace(b"\r\n", b"\n")),
            "model": MODEL, "model_version_documented": VERSION, "thinking": THINKING, "temperature": 0,
            "config": {str(planner).lower(): asdict(config) for planner, config in CONFIG.items()},
            "acceptance": {"primary": "Frozen score protocol and evidence for every required outcome",
                           "historical_comparison": "Same task and switch; classify change only with decisive evidence on both sides",
                           "challenge_comparison": "Report separately; no pre-fix baseline for the four tasks",
                           "pilot": "Both AD01 arms must reconcile actual model usage and request ledger before continuing"},
            "budget": {"logical_requests": MAX_REGRESSION_REQUESTS, "http_attempts": MAX_REGRESSION_REQUESTS,
                       "microyuan": MAX_MICROYUAN, "max_output_tokens": MAX_OUTPUT}}


def verify_plan():
    plan = read(FROZEN_PLAN)
    if plan != make_plan():
        raise ValueError("Frozen Phase 4.4 plan does not match code, fixtures or configuration")
    return plan


def arm_observation(arm, output, ledger):
    if not arm["trace"]:
        return {"routes": [], "planner_participated": None, "plan_rejections": None,
                "clarification_turns": None, "recovery_events": None}
    trace = read(output / arm["trace"])
    events = trace["events"]
    routes = [item["data"] for item in events if item["kind"] == "route"]
    records = [item["data"]["record"] for item in events if item["kind"] == "planner_record"]
    rows = [row for row in ledger if row["run_id"] == trace["run_id"]]
    return {"routes": routes,
            "planner_participated": any(route["planner_participated"] for route in routes) if routes else None,
            "plan_rejections": [rejection for record in records for rejection in record.get("planning_rejections", [])],
            "clarification_turns": sum(item["kind"] == "turn_end" and item["data"]["status"] == "waiting_confirmation"
                                       for item in events),
            "recovery_events": [item["data"]["published_payload"].get("query_diagnostic") for item in events
                                if item["kind"] == "delivery" and item["data"]["published_payload"].get("query_diagnostic")],
            "replanning": [record["replanning"] for record in records if record.get("replanning")],
            "model_usage": trace["model_usage"], "tool_attempts": trace["tool_attempts"],
            "sql_attempts": trace["sql_attempts"], "elapsed_seconds": trace["elapsed_seconds"],
            "cost_bound_microyuan": sum(row.get("cost_bound_microyuan", 0) for row in rows)}


def regression_report(output, results):
    groups = {}
    arm_rows = []
    history = read(HISTORY / "results.json")
    for name, tasks in (("phase3_retest", TASKS), ("development_challenge", CHALLENGES)):
        for switch in ("off", "on"):
            scores = [score for score in results["automatic"][switch]["scores"] if score["task_id"] in tasks]
            observed = []
            for arm in results["arms"]:
                if arm["cohort"] != name or arm["planner"] != (switch == "on"):
                    continue
                score = next(score for score in scores if score["task_id"] == arm["task_id"])
                old_score = next((row for row in history["automatic"][switch]["scores"]
                                  if row["task_id"] == arm["task_id"]), None)
                record = {**arm, **arm_observation(arm, output, results["ledger"]),
                          "score": score, "phase3_automatic_status": (old_score or {}).get("task_status")}
                arm_rows.append(record)
                observed.append(record)
            groups[name, switch] = cohort_report(scores, observed)
    return {"arms": arm_rows, "cohorts": {f"{name}_{switch}": report for (name, switch), report in groups.items()},
            "ledger": results["ledger"]}


def cohort_report(scores, arms):
    measured = [arm for arm in arms if arm["trace"]]
    routed = [arm for arm in measured if arm["planner_participated"] is not None]
    planned = [arm for arm in routed if arm["planner_participated"]]
    planner_records = [arm for arm in planned if arm["status"] not in {"framework_error", "timeout", "interrupted"}]
    counters = Counter(score["task_status"] for score in scores)
    report = summarize(scores)
    for key, name in (("partial_success", "partial_rate"), ("reasonable_refusal", "refusal_rate"), ("failure", "failure_rate")):
        report[name] = rate(counters[key], len(scores), unknown=counters["unknown"] + counters["not_run"],
                            scope="all planned executions in this cohort and switch")
    report.update(planner_actual=rate(len(planned), len(measured), unknown=len(measured) - len(routed),
                                     scope="observed executions"),
                  any_plan_rejection=rate(sum(bool(arm["plan_rejections"]) for arm in planner_records), len(planned),
                                          unknown=len(planned) - len(planner_records), scope="actual Planner executions"),
                  observed_executions=len(measured),
                  meters={meter: sum(arm[meter] for arm in measured) for meter in
                          ("logical_requests", "http_attempts", "tool_attempts", "sql_attempts",
                           "elapsed_seconds", "cost_bound_microyuan")},
                  usage_by_key={meter: {"total": sum(item["model_usage"][meter] or 0 for item in measured),
                                         "unknown": sum(item["model_usage"][meter] is None for item in measured)}
                                for meter in ("prompt_tokens", "completion_tokens", "total_tokens")})
    report["mean_per_observed_arm"] = {meter: (report["meters"][meter] / len(measured) if measured else None)
                                       for meter in ("logical_requests", "tool_attempts", "elapsed_seconds")}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="send paid requests after operator authorization")
    parser.add_argument("--output", type=Path, default=REPO / "outputs" / "phase44-real")
    args = parser.parse_args()
    plan = verify_plan()
    print("Verified Phase 4.4 plan:", sha256(FROZEN_PLAN.read_bytes()), flush=True)
    if not args.execute:
        return 0
    output = args.output.resolve()
    if output == (REPO / "outputs").resolve() or not output.is_relative_to((REPO / "outputs").resolve()):
        parser.error("Use a new directory under ignored outputs/")
    key = os.environ.get("DEEPSEEK_API_KEY") or get_key(REPO / ".env", "DEEPSEEK_API_KEY")
    if not key:
        parser.error("DeepSeek credentials unavailable")
    cases = {case["task_id"]: case for case in select_tasks(TASKS + CHALLENGES)}
    arms = [{**arm, "status": "not_run", "trace": None} for arm in plan["arms"]]
    output.mkdir(parents=True, exist_ok=False)
    (output / "plan.json").write_bytes(canonical(plan))
    with closing(DeepSeekBroker(key, Ledger(output / "ledger.json", request_limit=MAX_REGRESSION_REQUESTS))) as broker:
        exit_code = benchmark(output, broker, cases, arms, verify_pilot=True)
    report = regression_report(output, read(output / "results.json"))
    (output / "regression-report.json").write_bytes(canonical(report))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
