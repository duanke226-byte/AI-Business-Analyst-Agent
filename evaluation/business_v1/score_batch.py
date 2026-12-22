"""Read-only batch scoring and reporting for saved development traces."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

from .build import canonical
from .runner import select_tasks
from .scorer import Verdict, score_trace


def rate(numerator, denominator, *, unknown, scope):
    return {"numerator": numerator, "denominator": denominator,
            "value": numerator / denominator if denominator else None,
            "unknown": unknown, "scope": scope}


def summarize(scores):
    all_tasks = len(scores)
    statuses = Counter(score["task_status"] for score in scores)
    runs = Counter(score["run_status"] for score in scores)
    evidence_sufficient = all_tasks - statuses["unknown"] - statuses["not_run"]
    expected = Counter(score["expected_behavior"] for score in scores)
    automatic = Counter(score["automatic_status"] for score in scores)
    reviews = Counter(score["manual_review"] for score in scores)
    counts = Counter()
    dimensions = defaultdict(Counter)
    grouped = defaultdict(dict)
    for score in scores:
        for key, value in score["coverage"].items():
            counts[key] += value
        for name, check in score["dimensions"].items():
            dimensions[name][check["status"]] += 1
        grouped[score["task_group"]][score["variant"]] = score["task_status"]
    groups = {}
    for group, variants in grouped.items():
        successes = sum(value == "full_success" for value in variants.values())
        unresolved = len(variants) != 2 or any(value in {"not_run", "unknown"} for value in variants.values())
        if successes == 2:
            status = "strict_full_success"
        elif successes == 1:
            status = "one_success_with_unknown" if unresolved else "one_success"
        else:
            status = "unknown" if unresolved else "no_success"
        groups[group] = {"status": status, "variants": variants}
    fidelity = dimensions["final_fidelity"]
    unknown_tasks = statuses["unknown"] + statuses["not_run"]
    return {
        "planned": all_tasks, "run_statuses": dict(runs), "task_statuses": dict(statuses),
        "runtime_counts": {k: runs[k] for k in ("framework_error", "tool_error", "timeout", "interrupted", "not_run")},
        "full_success_all": rate(statuses["full_success"], all_tasks,
                                 unknown=unknown_tasks, scope="all planned variants"),
        "full_success_sufficient": rate(statuses["full_success"], evidence_sufficient,
                                        unknown=unknown_tasks, scope="variants with decisive business outcome"),
        "automatic_coverage": rate(automatic["resolved"], all_tasks,
                                   unknown=automatic["pending_review"] + runs["not_run"],
                                   scope="all planned variants including unrun"),
        "manual_review_ratio": rate(reviews["pending"] + reviews["reviewed"], all_tasks,
                                    unknown=runs["not_run"], scope="planned variants pending or received review"),
        "manual_review_counts": dict(reviews),
        "requirement_coverage": rate(counts["passed"], counts["required"], unknown=counts["unknown"],
                                     scope="all original required outcomes"),
        "final_fidelity": rate(fidelity[Verdict.PASS], all_tasks - fidelity[Verdict.NA],
                               unknown=fidelity[Verdict.UNKNOWN], scope="applicable planned variants"),
        "expected_behavior": rate(expected[Verdict.PASS], all_tasks, unknown=expected[Verdict.UNKNOWN],
                                  scope="all planned variants with their expected task behavior"),
        "dimension_counts": {name: {key: values[key] for key in Verdict} for name, values in dimensions.items()},
        "dimension_rates": {name: rate(values[Verdict.PASS], all_tasks - values[Verdict.NA],
                                       unknown=values[Verdict.UNKNOWN], scope="applicable planned variants")
                            for name, values in dimensions.items()},
        "groups": groups,
        "strict_group_success": rate(
            sum(item["status"] == "strict_full_success" for item in groups.values()), len(groups),
            unknown=sum(item["status"] in {"unknown", "one_success_with_unknown"} for item in groups.values()),
            scope="all planned groups, both variants required"),
    }


def score_batch(cases, traces, reviews=None, *, variants=(0, 1)):
    planned = {(case["task_id"], variant): case for case in cases for variant in variants}
    received = {}
    for trace in traces:
        key = trace["task_id"], trace["variant"]
        if key not in planned or key in received:
            raise ValueError(f"Unplanned or duplicate trace: {key}")
        received[key] = trace
    reviews = reviews or {}
    if set(reviews) - {trace["run_id"] for trace in traces}:
        raise ValueError("Review references a trace outside this batch")
    scores = []
    for key, case in planned.items():
        trace = received.get(key)
        review = reviews.get(trace["run_id"]) if trace else None
        scores.append(score_trace(case, trace, review, variant=key[1]))
    return {"scores": scores, "summary": summarize(scores)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", action="append", required=True)
    parser.add_argument("--trace", action="append", type=Path, default=[])
    parser.add_argument("--review", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--variant", choices=("both", "0", "1"), default="both")
    args = parser.parse_args()
    traces = [json.loads(path.read_bytes()) for path in args.trace]
    reviews = json.loads(args.review.read_bytes()) if args.review else None
    variants = (0, 1) if args.variant == "both" else (int(args.variant),)
    report = score_batch(select_tasks(args.task), traces, reviews, variants=variants)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("xb") as output:
        output.write(canonical(report))


if __name__ == "__main__":
    main()
