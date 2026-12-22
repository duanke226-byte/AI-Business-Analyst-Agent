"""Execute the published holdout schedule once with a persistent paid ledger."""
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path
from statistics import mean, median
from uuid import uuid4

from dotenv import get_key

from . import deepseek_benchmark_transport as transport
from .build import ROOT, canonical, prepare_input, sha256
from .execution_trace import ExecutionTrace, Status
from .runner import REPO, RunConfig, _execute
from .score_batch import summarize
from .scorer import score_trace

VERSION = "phase5-v1"
BASELINE = "70a9b2ff507c7cebe991f0ce07943340b19d555a"
CANDIDATE = "a00b45d4f30899b07cc90101e6ea85357dbfe712"
PLAN = "docs/reviews/V1.6_PHASE_5_HOLDOUT_PLAN.json"
FIXTURES = ROOT / "fixtures" / "holdout"
OUTPUT = REPO / "outputs" / "v16-phase5-holdout"
WORKER_FILES = ("holdout_worker.py", "eval_worker.py", "core_adapter.py", "execution_trace.py")
RUNNER_FILES = (*WORKER_FILES, "runner.py", "phase5_holdout.py", "build.py", "synthetic.py",
                "deepseek_benchmark_transport.py", "scoring.py", "scorer.py", "score_batch.py")


def git(*args):
    return subprocess.check_output(("git", *args), cwd=REPO)


def normalized(path):
    return path.read_bytes().replace(b"\r\n", b"\n")


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    pending = path.with_suffix(".tmp")
    with pending.open("wb") as stream:
        stream.write(canonical(value))
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(path)


def frozen():
    blob = git("show", f"{BASELINE}:{PLAN}")
    if normalized(REPO / PLAN) != blob:
        raise ValueError("Published holdout plan changed")
    plan = json.loads(blob)
    critical = ("app.py", "src", "start_agent.pyw", "requirements.txt", "evaluation/business_v1/fixtures",
                "evaluation/business_v1/frozen_tasks.py", "evaluation/business_v1/scoring_protocol.json",
                "evaluation/business_v1/scoring.py", "evaluation/business_v1/scorer.py")
    if (git("diff", "--name-only", CANDIDATE, "--", *critical)
            or git("ls-files", "--others", "--exclude-standard", "--", "src")):
        raise ValueError("Production or frozen scoring inputs differ from candidate")
    if plan["candidate_commit"] != CANDIDATE:
        raise ValueError("Wrong production candidate")
    manifest = (FIXTURES / "manifest.json").read_bytes()
    if (sha256(manifest) != plan["fixtures"]["holdout_manifest_sha256"]
            or json.loads(manifest)["artifact_sha256"] != plan["fixtures"]["holdout_artifact_sha256"]
            or sha256(normalized(ROOT / "scoring_protocol.json")) != plan["scoring"]["protocol_sha256"]):
        raise ValueError("Frozen manifest or scoring digest changed")
    for name, expected in plan["fixtures"]["holdout_artifact_sha256"].items():
        if sha256((FIXTURES / name).read_bytes()) != expected:
            raise ValueError("Frozen asset changed")
    cases = {item["task_id"]: item for item in read(FIXTURES / "ground_truth.json")}
    keys = [(arm["task_id"], arm["variant"], arm["planner_enabled"]) for arm in plan["holdout_slots"]]
    if (len(cases) != 16 or len(keys) != 64 or set(keys) !=
            {(task, variant, enabled) for task in cases for variant in (0, 1) for enabled in (False, True)}):
        raise ValueError("Invalid frozen slot allocation")
    model = plan["model"]
    budget = plan["holdout_budget"]
    if ((model["name"], model["documented_version"], model["input_token_reservation"],
         model["output_token_limit"], model["uncached_input_microyuan_per_token"],
         model["peak_output_microyuan_per_token"], model["http_request_body_max_bytes"],
         model["thinking"]) != (transport.MODEL, transport.VERSION, transport.MAX_INPUT,
         transport.MAX_OUTPUT, transport.INPUT_RATE, transport.OUTPUT_RATE, transport.MAX_BODY_BYTES,
         transport.THINKING["type"]) or budget["logical_requests"] != 192
            or budget["http_attempts"] != 192 or budget["cost_ceiling_microyuan"] != 10_000_000):
        raise ValueError("Transport constants differ from frozen plan")
    identity = {"runner_version": VERSION, "candidate": CANDIDATE, "plan_commit": BASELINE,
                "plan_sha256": sha256(blob), "code_sha256": {name: sha256(normalized(ROOT / name))
                                                            for name in RUNNER_FILES},
                "runtime": {"python": sys.version, "sqlite": sqlite3.sqlite_version,
                            **{name: version(name) for name in ("openai", "httpx2", "streamlit", "pandas")}}}
    identity["fingerprint"] = sha256(canonical(identity))
    return plan, cases, identity


def stage_code(stage):
    (stage / "src").mkdir(parents=True)
    packages = stage / "evaluation" / "business_v1"
    packages.mkdir(parents=True)
    for path in (REPO / "src").glob("*.py"):
        shutil.copyfile(path, stage / "src" / path.name)
    for name in WORKER_FILES:
        shutil.copyfile(ROOT / name, packages / name)


def isolation_probe(stage, private, task):
    public = task / "input-canary.txt"
    public.write_text("allowed input", encoding="utf-8")
    private.write_text("scorer-only canary", encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if key.upper() in
           {"SYSTEMROOT", "WINDIR", "PATH", "SYSTEMDRIVE"}}
    env.update(PYTHONPATH=str(stage), PYTHONNOUSERSITE="1", PYTHONIOENCODING="utf-8")
    observed = subprocess.check_output(
        [sys.executable, "-B", "-P", "-m", "evaluation.business_v1.holdout_worker", str(public), str(private)],
        cwd=task, env=env, timeout=30)
    proof = json.loads(observed)
    proof["controller_can_read"] = private.read_text(encoding="utf-8") == "scorer-only canary"
    if not all(proof.values()):
        raise ValueError("Worker isolation probe failed")
    return {**proof, "strict_os_identity_isolation": False,
            "method": "allowlisted runtime copy, task-only files, Python audit boundary and no direct egress"}


@contextmanager
def run_lock(path):
    # Windows releases the byte-range lock when a controller exits.
    import msvcrt

    with path.open("a+b") as handle:
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        yield


def validate_state(plan, states, calls, output):
    if [{k: s[k] for k in arm} for arm, s in zip(plan["holdout_slots"], states, strict=True)] != plan["holdout_slots"]:
        raise ValueError("Checkpoint slots differ from frozen schedule")
    ids = [s["run_id"] for s in states if s.get("run_id")]
    if len(set(ids)) != len(ids) or {r["run_id"] for r in calls} - set(ids):
        raise ValueError("Unbound or duplicate checkpoint run")
    tail = False
    for slot in states:
        state = slot["state"]
        if tail and state != "not_run":
            raise ValueError("Checkpoint has a gap")
        if state == "not_run":
            if slot.get("run_id"):
                raise ValueError("Unstarted slot has a run ID")
            tail = True
        elif state == "started":
            # An in-flight request may have reached the provider. Never replay this slot.
            raise ValueError("Interrupted slot needs evidence review before resuming")
        elif state != "finished" or sha256((output / slot["trace"]).read_bytes()) != slot["sha256"]:
            raise ValueError("Checkpoint trace missing or changed")


def execute_slot(slot, case, stage, task, broker, fingerprint, *, fixtures=FIXTURES):
    config = RunConfig(planner=slot["planner_enabled"], timeout_seconds=45,
                       model_adapter="controller:deepseek-flash")
    source = case["data_source"]
    trace = ExecutionTrace(slot["run_id"], slot["task_id"], slot["variant"], source["version"],
                           source["sha256"], CANDIDATE + "+" + fingerprint, asdict(config))
    prepare_input(fixtures, trace.task_id, trace.variant, task)
    question = read(task / "request.json")
    if question != {"question": case["request_variants"][trace.variant]}:
        raise ValueError("Model-facing question contains unexpected material")
    with closing(sqlite3.connect((task / "source.sqlite").as_uri() + "?mode=ro", uri=True)) as conn:
        catalog = conn.execute("SELECT type,name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
    if set(catalog) != {("table", name) for name in source["authorized_tables"]}:
        raise ValueError("Unexpected Worker schema or extra scoring material")
    if {p.name for p in task.iterdir()} != {"request.json", "source.sqlite"}:
        raise ValueError("Worker input contains extra files")
    input_sha = {p.name: sha256(p.read_bytes()) for p in task.iterdir()}
    _execute(trace, task, case["simulated_confirmation"], broker, worker_root=stage)
    return {**asdict(trace), "input_sha256": input_sha, "model_usage": trace.model_usage,
            "tool_attempts": sum(e.kind == "tool_attempt" for e in trace.events),
            "sql_attempts": sum(e.kind == "sql_attempt" for e in trace.events)}


def reconcile(trace, rows):
    events = trace["events"]
    if trace["status"] in {Status.FRAMEWORK_ERROR, Status.INTERRUPTED, Status.TIMEOUT}:
        return trace["stop_reason"] or trace["status"]
    if len(rows) != trace["model_usage"]["requests"] or any(not r["attempted"] or "total_tokens" not in r for r in rows):
        return "UNRECONCILED_REQUESTS"
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        if trace["model_usage"][key] != sum(row[key] for row in rows):
            return "UNRECONCILED_TOKENS"
    if not any(event["kind"] == "route" for event in events):
        return "NO_ROUTE_RECORDED"
    if "HOLDOUT_WORKER_" in str([e for e in events if e["kind"] in {"tool_error", "worker_error"}]):
        return "WORKER_BOUNDARY_EXCEPTION"
    return None


def run_batch(stage, private_root, plan, cases, identity, states, broker, output):
    for slot in states:
        if slot["state"] == "finished":
            if slot.get("stop"):
                return slot["stop"]
            continue
        slot.update(state="started", run_id=uuid4().hex)
        write(output / "slots.json", states)
        with tempfile.TemporaryDirectory(dir=private_root) as work:
            trace = execute_slot(slot, cases[slot["task_id"]], stage, Path(work) / "task", broker,
                                 identity["fingerprint"])
        file = f"slot-{slot['slot']:02d}.json"
        write(output / file, trace)
        rows = [r for r in broker.ledger.calls if r["run_id"] == slot["run_id"]]
        stop = reconcile(trace, rows)
        fingerprints = {row["system_fingerprint"] for row in broker.ledger.calls if row.get("system_fingerprint")}
        if len(fingerprints) > 1:
            stop = "PROVIDER_FINGERPRINT_DRIFT"
        if slot["slot"] == 2:
            first = read(output / states[0]["trace"])
            if first["input_sha256"] != trace["input_sha256"]:
                stop = "PAIR_INPUT_MISMATCH"
            elif not any(r.get("response_id") for r in broker.ledger.calls):
                stop = "PILOT_WITHOUT_VERIFIABLE_API_USAGE"
        slot.update(state="finished", trace=file, sha256=sha256((output / file).read_bytes()), stop=stop)
        write(output / "slots.json", states)
        print(slot["slot"], slot["task_id"], slot["variant"], slot["planner_enabled"],
              trace["status"], len(rows), stop or "", flush=True)
        if stop:
            return stop
    return None


def observations(trace, rows):
    events = trace["events"]
    routes = [e["data"] for e in events if e["kind"] == "route"]
    deliveries = [e["data"] for e in events if e["kind"] == "delivery"]
    records = [e["data"]["record"] for e in events if e["kind"] == "planner_record"]
    return {"routes": routes, "planner_actual": any(r["planner_participated"] for r in routes) if routes else None,
            "handoff": any(r["handler"] == "planner_nl2sql_handoff" for r in routes),
            "planner_rejection": any(r.get("planning_rejections") for r in records),
            "replanned": any(r.get("replanning") for r in records),
            "deliveries": deliveries, "elapsed_seconds": trace["elapsed_seconds"],
            "logical_requests": len(rows), "http_attempts": sum(r["attempted"] for r in rows),
            "cost_bound_microyuan": sum(r.get("cost_bound_microyuan", 0) for r in rows),
            "tokens": trace["model_usage"], "tool_attempts": trace["tool_attempts"],
            "sql_attempts": trace["sql_attempts"], "run_status": trace["status"], "reason": trace["stop_reason"]}


def score_holdout(case, trace, variant):
    if case["partition"] != "holdout":
        raise ValueError("Expected a verified holdout case")
    # The frozen Scorer has a Phase 2 development-only entry gate. Translate
    # only that routing flag in memory, after partition and hash verification.
    # Requirements, protocol, gold, Trace and comparisons are untouched.
    return score_trace({**case, "partition": "dev"}, trace, variant=variant)


def report_batch(output, cases, states, ledger, stop):
    arms = []
    for slot in states:
        trace = read(output / slot["trace"]) if slot["state"] == "finished" else None
        rows = [r for r in ledger if r["run_id"] == slot.get("run_id")]
        case = cases[slot["task_id"]]
        score = score_holdout(case, trace, slot["variant"])
        arms.append({**slot, "domain": case["domain"], "automatic": score,
                     "observed": observations(trace, rows) if trace else None})
    switches = {label: summarize([a["automatic"] for a in arms if a["planner_enabled"] == enabled])
                for label, enabled in (("off", False), ("on", True))}
    domains = {domain: dict(Counter(a["automatic"]["task_status"] for a in arms if a["domain"] == domain))
               for domain in sorted({a["domain"] for a in arms})}
    measurements = [a["observed"] for a in arms if a["observed"]]
    latency = sorted(item["elapsed_seconds"] for item in measurements)
    pair_counts = Counter()
    for first, second in zip(arms[::2], arms[1::2], strict=True):
        off, on = (second, first) if first["planner_enabled"] else (first, second)
        before, after = (a["automatic"]["task_status"] for a in (off, on))
        pair_counts[(before, after)] += 1
    return {"stop": stop, "arms": arms, "domains": domains, "switches": switches,
            "states": dict(Counter(a["automatic"]["task_status"] for a in arms)),
            "route_counts": dict(Counter(" → ".join(r["handler"] for r in o["routes"]) for o in measurements)),
            "pair_states": [{"off": k[0], "on": k[1], "pairs": n} for k, n in sorted(pair_counts.items())],
            "metered": len(measurements), "ledger_entries": len(ledger),
            "http_attempts": sum(row["attempted"] for row in ledger),
            "token_totals": {key: sum(row.get(key, 0) for row in ledger)
                             for key in ("prompt_tokens", "completion_tokens", "total_tokens")},
            "attempts_missing_usage": sum(r["attempted"] and "total_tokens" not in r for r in ledger),
            "cost_bound_microyuan": sum(row.get("cost_bound_microyuan", 0) for row in ledger),
            "latency": {"mean": mean(latency), "median": median(latency),
                        "p95": latency[(95 * len(latency) + 99) // 100 - 1]} if latency else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    plan, cases, identity = frozen()
    print("Execution fingerprint", identity["fingerprint"], flush=True)
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        stage = root / "worker"
        stage_code(stage)
        task = root / "probe-input"
        task.mkdir()
        proof = isolation_probe(stage, root / "scoring-canary.txt", task)
        print("Isolation probe", json.dumps(proof, sort_keys=True), flush=True)
        if not args.execute:
            return
        key = os.environ.get("DEEPSEEK_API_KEY") or get_key(REPO / ".env", "DEEPSEEK_API_KEY")
        if not key:
            raise ValueError("DeepSeek credentials unavailable")
        OUTPUT.mkdir(parents=True, exist_ok=True)
        with run_lock(OUTPUT / "controller.lock"):
            manifest = OUTPUT / "execution.json"
            state_file = OUTPUT / "slots.json"
            ledger_file = OUTPUT / "ledger.json"
            startup = {"identity": identity, "isolation": proof, "budget": plan["holdout_budget"]}
            resume = manifest.exists()
            if resume and read(manifest) != startup:
                raise ValueError("Frozen execution runtime changed")
            if not resume and (state_file.exists() or ledger_file.exists() or list(OUTPUT.glob("slot-*.json"))):
                raise ValueError("Unexpected pre-existing execution artifacts")
            ledger = transport.Ledger(ledger_file, request_limit=192, resume=resume, holdout=True)
            if not resume:
                write(manifest, startup)
                write(state_file, [{**s, "state": "not_run"} for s in plan["holdout_slots"]])
            states = read(state_file)
            validate_state(plan, states, ledger.calls, OUTPUT)
            with closing(transport.DeepSeekBroker(key, ledger)) as broker:
                stop = run_batch(stage, root, plan, cases, identity, states, broker, OUTPUT)
            report = report_batch(OUTPUT, cases, states, ledger.calls, stop)
            write(OUTPUT / "results.json", report)
            print("Batch", stop or "finished", report["states"], "HTTP", report["http_attempts"], flush=True)


if __name__ == "__main__":
    main()
