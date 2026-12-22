"""Validate and report saved development runs without changing their evidence."""
import argparse
from collections import Counter
import json
from pathlib import Path
from statistics import median

from .build import canonical, sha256
from .runner import select_tasks
from .score_batch import rate, score_batch


def key(trace):
    return trace["task_id"], trace["variant"]


def compare_batches(first, second):
    def index(traces):
        indexed = {key(trace): trace for trace in traces}
        if len(indexed) != len(traces):
            raise ValueError("Repeated question variant within one batch")
        return indexed

    left, right = index(first), index(second)
    matches = []
    for item in sorted(left.keys() | right.keys()):
        a, b = left.get(item), right.get(item)
        if not a or not b:
            matches.append({"case": list(item), "comparable": False, "equal": None, "reason": "trace_missing"})
            continue
        comparable = all(a[name] == b[name] for name in
                         ("config", "dataset_sha256", "dataset_version", "trace_version", "code_revision"))
        matches.append({"case": list(item), "comparable": comparable,
                        "equal": a["deterministic_view"] == b["deterministic_view"] if comparable else None,
                        "reason": None if comparable else "configuration_or_revision_differs"})
    return {"planned_pairs": len(matches), "comparable_pairs": sum(m["comparable"] for m in matches),
            "equal_pairs": sum(m["equal"] is True for m in matches), "pairs": matches}


def _review_input(human_reviews, traces):
    accepted = {}
    authors = {}
    trace_ids = {trace["run_id"]: trace for trace in traces}
    for run_id, submission in human_reviews.items():
        reviewer = submission.get("reviewer")
        if run_id not in trace_ids or submission.get("provenance") != "human" or not reviewer or not reviewer.strip():
            raise ValueError("Review must name its human reviewer and reference a batch run ID")
        observation = submission.get("observation", {})
        def check_methods(node):
            if isinstance(node, dict):
                if node.get("method", "manual") != "manual":
                    raise ValueError("Human review cannot be passed as automatic evidence")
                for child in node.values():
                    check_methods(child)
            elif isinstance(node, list):
                for child in node:
                    check_methods(child)
        check_methods(observation)
        accepted[run_id] = observation
        authors[run_id] = reviewer
    return accepted, authors


def review_records(automatic, final, traces, authors, submissions):
    by_run = {trace["run_id"]: trace for trace in traces}
    finals = {(s["task_id"], s["variant"]): s for s in final["scores"]}
    output = []
    for baseline in automatic["scores"]:
        run_id = baseline["run_id"]
        if run_id is None:
            continue
        trace = by_run[run_id]
        result = finals[baseline["task_id"], baseline["variant"]]
        authored = submissions.get(run_id, {})
        requirements = {row["requirement_id"]: row for row in result["requirements"]}
        for row in baseline["requirements"]:
            name = row["requirement_id"]
            if row["verdict"] != "unknown" and name not in authored.get("requirements", {}):
                continue
            reviewed = requirements[name]
            refs = reviewed["evidence"]
            if not refs:
                refs = [index for index, event in enumerate(trace["events"])
                        if event["kind"] in {"delivery", "sql_result", "planner_record"}]
            actual = [{"event": ref, "turn": trace["events"][ref]["turn"], "kind": trace["events"][ref]["kind"]}
                      for ref in refs]
            submitted = authored.get("requirements", {}).get(name)
            output.append({
                "task_id": baseline["task_id"], "variant": baseline["variant"], "run_id": run_id,
                "requirement_id": name, "automatic_status": row["verdict"],
                "review_reasons": row["reason_codes"], "evidence": actual,
                "reviewer": authors.get(run_id), "human_conclusion": reviewed["verdict"] if submitted else None,
                "review_note": submitted.get("reason") if submitted else None,
                "final_status": reviewed["verdict"],
            })
        if baseline["task_status"] == "unknown" or authored.get("checks"):
            output.append({
                "task_id": baseline["task_id"], "variant": baseline["variant"], "run_id": run_id,
                "requirement_id": "__task__", "automatic_status": baseline["task_status"],
                "review_reasons": [name for name, check in baseline["dimensions"].items()
                                   if check["status"] == "unknown"],
                "evidence": [{"event": index, "turn": event["turn"], "kind": event["kind"]}
                             for index, event in enumerate(trace["events"])
                             if event["kind"] in {"delivery", "planner_record"}],
                "reviewer": authors.get(run_id), "human_conclusion": result["task_status"] if authored else None,
                "review_note": {name: item.get("reason") for name, item in authored.get("checks", {}).items()} or None,
                "final_status": result["task_status"],
            })
    return output


def _observed_execution(trace):
    if trace is None:
        return None
    routes = [e["data"] for e in trace["events"] if e["kind"] == "route"]
    planner = [e["data"] for e in trace["events"] if e["kind"] == "planner_record"]
    def observed_flag(name):
        flags = [step.get(name) for step in planner]
        if True in flags:
            return True
        return False if flags and all(flag is False for flag in flags) else None

    return {
        "status": trace["status"], "planner_requested": trace["config"]["planner"],
        "routes": [route["handler"] for route in routes],
        "planner_participated": any(route["planner_participated"] for route in routes) if routes else None,
        "replanning_observed": observed_flag("replanning_observed"),
        "replan_applied": observed_flag("replan_applied"),
        "model_usage": trace["model_usage"], "tool_attempts": trace["tool_attempts"],
        "sql_attempts": trace["sql_attempts"], "elapsed_seconds": trace["elapsed_seconds"],
        "code_revision": trace["code_revision"], "dataset_sha256": trace["dataset_sha256"],
        "config": trace["config"],
    }


def _data_correctness(scores):
    verdicts = Counter()
    for score in scores:
        for row in score["requirements"]:
            if row["expected"]["rows"] is None:
                continue
            checks = [check["status"] for name, check in row["checks"].items() if name != "fidelity"]
            if "fail" in checks:
                verdicts["fail"] += 1
            elif "unknown" in checks:
                verdicts["unknown"] += 1
            else:
                verdicts["pass"] += 1
    return rate(verdicts["pass"], sum(verdicts.values()), unknown=verdicts["unknown"],
                scope="all planned numeric requirements with result values and business scope")


def validation_results(cases, traces, human_reviews=None):
    human_reviews = human_reviews or {}
    accepted, authors = _review_input(human_reviews, traces)
    automatic = score_batch(cases, traces)
    final = score_batch(cases, traces, accepted) if accepted else automatic
    ledger = review_records(automatic, final, traces, authors, accepted)
    indexed = {key(t): t for t in traces}
    variants = []
    for score in final["scores"]:
        execution = _observed_execution(indexed.get(key(score)))
        variants.append({
            "task_id": score["task_id"], "variant": score["variant"], "run_id": score["run_id"],
            "business_status": score["task_status"], "expected_behavior": score["expected_behavior"],
            "failure_stages": score["failure_stages"], "requirements": score["coverage"], "execution": execution,
        })
    observed = [item["execution"] for item in variants if item["execution"]]
    route_counts = Counter(route for row in observed for route in row["routes"])
    status = Counter(item["business_status"] for item in variants)
    summary = final["summary"]
    count = len(variants)
    unknown = status["unknown"] + status["not_run"]
    timings = [e["elapsed_seconds"] for e in observed if e["elapsed_seconds"] is not None]
    answer_checks = [(score["expected_behavior"], score["dimensions"]["final_fidelity"]["status"])
                     for score in final["scores"]]
    report = {
        "report_version": "2.3.1", "mode": "offline_mock_development",
        "planned": count, "ran": len(observed), "not_run": count - len(observed),
        "partial_completion": rate(status["partial_success"], count, unknown=unknown, scope="all planned variants"),
        "reasonable_refusal": rate(status["reasonable_refusal"], count, unknown=unknown, scope="all planned variants"),
        "data_correctness": _data_correctness(final["scores"]),
        "final_answer_correctness": rate(
            sum(pair == ("pass", "pass") for pair in answer_checks), count,
            unknown=sum("unknown" in pair and "fail" not in pair for pair in answer_checks),
            scope="all planned answers, expected behavior and fidelity both required"),
        "route_event_counts": dict(route_counts), "planner_requested": sum(e["planner_requested"] for e in observed),
        "planner_participated": sum(e["planner_participated"] is True for e in observed),
        "planner_participation_unknown": sum(e["planner_participated"] is None for e in observed),
        "replanning_observed": sum(e["replanning_observed"] is True for e in observed),
        "replan_applied": sum(e["replan_applied"] is True for e in observed),
        "replanning_unknown_or_not_applicable": sum(e["replanning_observed"] is None for e in observed),
        "model_requests": sum(e["model_usage"]["requests"] for e in observed),
        "tool_attempts": sum(e["tool_attempts"] for e in observed),
        "sql_attempts": sum(e["sql_attempts"] for e in observed),
        "usage_unknown_runs": sum(e["model_usage"]["total_tokens"] is None for e in observed),
        "elapsed_seconds": {"samples": len(timings), "sum": sum(timings),
                            "median": median(timings) if timings else None},
        "human_reviewed_runs": len(authors), "summary": summary, "automatic_summary": automatic["summary"],
        "variants": variants,
    }
    return automatic, ledger, final, report


def render_markdown(report):
    runtime = report["summary"]["runtime_counts"]
    duration = report["elapsed_seconds"]
    lines = ["# V1.6 Phase 2.3 离线评估结果", "",
             f"计划 {report['planned']} 问，运行 {report['ran']} 问，未运行 {report['not_run']} 问。",
             f"模型替身请求 {report['model_requests']} 次，注册工具 {report['tool_attempts']} 次，SQL 尝试 {report['sql_attempts']} 次。",
             f"请求 Planner {report['planner_requested']} 问，实际参与 {report['planner_participated']} 问。",
             f"观察到重规划 {report['replanning_observed']} 问，采用替换计划 {report['replan_applied']} 问。",
             f"框架异常 {runtime['framework_error']} 问，工具异常 {runtime['tool_error']} 问，超时 {runtime['timeout']} 问。",
             f"{duration['samples']} 条耗时记录合计 {duration['sum']:.2f} 秒。",
             f"Token 用量未知 {report['usage_unknown_runs']} 问。",
             f"人工签署复核 {report['human_reviewed_runs']} 问。", "",
             "|指标|通过／分母|未知|", "|---|---:|---:|"]
    metrics = {**report["summary"], **report}
    for name, label in (
        ("full_success_all", "完整任务"), ("partial_completion", "部分完成"),
        ("reasonable_refusal", "合理拒答"), ("requirement_coverage", "必要需求覆盖"),
        ("data_correctness", "数据与统计口径正确"), ("final_answer_correctness", "最终回答正确"),
        ("final_fidelity", "最终回答证据一致"),
        ("expected_behavior", "预期行为"), ("automatic_coverage", "自动评分覆盖"),
        ("manual_review_ratio", "人工复核需求"), ("strict_group_success", "两问均完整成功"),
    ):
        value = metrics[name]
        lines.append(f"|{label}|{value['numerator']}／{value['denominator']}|{value['unknown']}|")
    lines.extend(["", "|任务|问法|运行状态|综合判定|实际路径|失败阶段|", "|---|---:|---|---|---|---|"])
    for item in report["variants"]:
        execution = item["execution"] or {}
        route = " → ".join(execution.get("routes", [])) or "—"
        failures = "、".join(item["failure_stages"]) or "—"
        lines.append(f"|{item['task_id']}|{item['variant']}|{execution.get('status', 'not_run')}|"
                     f"{item['business_status']}|{route}|{failures}|")
    lines.extend(["", "|任务组|两问组合判定|", "|---|---|"])
    for group, result in report["summary"]["groups"].items():
        lines.append(f"|{group}|{result['status']}|")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", action="append", required=True)
    parser.add_argument("--traces", type=Path, required=True)
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--human-reviews", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    def read(directory):
        files = sorted(directory.glob("*.json"))
        return [json.loads(p.read_bytes()) for p in files], {p.name: sha256(p.read_bytes()) for p in files}

    traces, hashes = read(args.traces)
    reviews = json.loads(args.human_reviews.read_bytes()) if args.human_reviews else None
    automatic, ledger, final, report = validation_results(select_tasks(args.task), traces, reviews)
    report["trace_sha256"] = hashes
    if args.compare:
        other, other_hashes = read(args.compare)
        report["reproducibility"] = compare_batches(traces, other)
        report["comparison_trace_sha256"] = other_hashes
    args.output.mkdir(parents=True, exist_ok=False)
    for name, obj in (("automatic", automatic), ("human-review-ledger", ledger),
                      ("final", final), ("report", report)):
        (args.output / f"{name}.json").write_bytes(canonical(obj))
    (args.output / "report.md").write_text(render_markdown(report), encoding="utf-8")


if __name__ == "__main__":
    main()
