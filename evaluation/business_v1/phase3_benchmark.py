"""Execute the approved five-task DeepSeek comparison once."""
import argparse
import json
import os
from contextlib import closing
from pathlib import Path

from dotenv import get_key

from .build import ROOT, canonical, sha256
from .deepseek_benchmark_transport import DeepSeekBroker, Ledger, MODEL, VERSION
from .runner import REPO, RunConfig, _revision, run, select_tasks
from .score_batch import score_batch

TASKS = ("AD01", "AD03", "CO01", "IN03", "FI05")
CONFIG = {planner: RunConfig(planner=planner, timeout_seconds=45, model_adapter="controller:deepseek-flash")
          for planner in (False, True)}
STOP = {"framework_error", "interrupted", "timeout"}


def replay_report(output, cases, arms, ledger):
    evaluations = {}
    for planner in (False, True):
        traces = [json.loads((output / arm["trace"]).read_bytes()) for arm in arms
                  if arm["planner"] == planner and arm["trace"]]
        evaluations["on" if planner else "off"] = score_batch(list(cases.values()), traces, variants=(0,))
    data = {"model": MODEL, "documented_model_version": VERSION, "thinking": "disabled",
            "arms": arms, "automatic": evaluations, "ledger": ledger.calls}
    pending = output / "results.tmp"
    pending.write_bytes(canonical(data))
    pending.replace(output / "results.json")


def benchmark(output, broker, cases, arms, *, verify_pilot=False):
    ledger = broker.ledger
    replay_report(output, cases, arms, ledger)
    for index, arm in enumerate(arms):
        config = CONFIG[arm["planner"]]
        arm_dir = output / ("planner-on" if config.planner else "planner-off")
        filename, _ = next(run([cases[arm["task_id"]]], [0], config, arm_dir, resume=False, outbound=broker))
        trace = json.loads(filename.read_bytes())
        arm.update(trace=filename.relative_to(output).as_posix(), run_id=trace["run_id"],
                   status=trace["status"], stop_reason=trace["stop_reason"])
        rows = [row for row in ledger.calls if row["run_id"] == trace["run_id"]]
        arm["logical_requests"] = len(rows)
        arm["http_attempts"] = sum(row["attempted"] for row in rows)
        arm["tool_attempts"] = trace["tool_attempts"]
        recorded = trace["model_usage"]["requests"]
        if trace["status"] not in STOP and (
            len(rows) != recorded or any(not row["attempted"] or "total_tokens" not in row for row in rows)
        ):
            arm["benchmark_stop"] = "TRACE_LEDGER_MISMATCH"
        if index == 1 and not any(row.get("response_id") for row in ledger.calls):
            arm["benchmark_stop"] = "PILOT_WITHOUT_VALID_USAGE"
        if verify_pilot and trace["status"] not in STOP:
            usage = trace["model_usage"]
            counters = ("prompt_tokens", "completion_tokens", "total_tokens")
            if any(usage[key] != sum(row.get(key, 0) for row in rows) for key in counters):
                arm["benchmark_stop"] = "TRACE_LEDGER_USAGE_MISMATCH"
            elif index < 2 and not any(row.get("response_id") for row in rows):
                arm["benchmark_stop"] = "PILOT_ARM_WITHOUT_VALID_USAGE"
            elif len({row["system_fingerprint"] for row in ledger.calls if row.get("system_fingerprint")}) > 1:
                arm["benchmark_stop"] = "RESPONSE_FINGERPRINT_CHANGED"
        replay_report(output, cases, arms, ledger)
        print(arm["task_id"], "on" if config.planner else "off", arm["status"],
              arm["logical_requests"], arm["http_attempts"], arm["stop_reason"], flush=True)
        if trace["status"] in STOP or arm.get("benchmark_stop"):
            return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(REPO / "outputs"):
        parser.error("Benchmark artifacts must stay in the ignored outputs directory")
    key = os.environ.get("DEEPSEEK_API_KEY") or get_key(REPO / ".env", "DEEPSEEK_API_KEY")
    if not key:
        parser.error("DeepSeek credentials unavailable")
    cases = {case["task_id"]: case for case in select_tasks(TASKS)}
    arms = [dict(task_id=task, variant=0, planner=planner, status="not_run", trace=None)
            for index, task in enumerate(TASKS) for planner in ((False, True) if index % 2 == 0 else (True, False))]
    output.mkdir(parents=True, exist_ok=False)
    manifest = {"execution_revision": _revision(),
                "adapter_sha256": sha256((ROOT / "deepseek_benchmark_transport.py").read_bytes()),
                "benchmark_sha256": sha256(Path(__file__).read_bytes()),
                "development_manifest_sha256": sha256((ROOT / "fixtures" / "dev" / "manifest.json").read_bytes()),
                "scoring_protocol_sha256": sha256((ROOT / "scoring_protocol.json").read_bytes().replace(b"\r\n", b"\n")),
                "model": MODEL, "model_version_documented": VERSION, "thinking": "disabled",
                "arms": arms}
    (output / "plan.json").write_bytes(canonical(manifest))
    with closing(DeepSeekBroker(key, Ledger(output / "ledger.json"))) as broker:
        return benchmark(output, broker, cases, arms)


if __name__ == "__main__":
    raise SystemExit(main())
