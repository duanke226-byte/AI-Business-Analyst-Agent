"""Run development tasks through isolated workers and persist observed traces."""
import argparse
import hashlib
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from time import monotonic
from uuid import uuid4

from .build import ROOT, canonical, prepare_input, sha256
from .execution_trace import Event, ExecutionTrace, Status

REPO = ROOT.parents[1]
DEV = ROOT / "fixtures" / "dev"
DEFAULT_ADAPTER = "evaluation.business_v1.offline_model:ScriptedModel"
RETRYABLE = {Status.FRAMEWORK_ERROR, Status.INTERRUPTED}


class OutboundBlocked(RuntimeError):
    pass


@dataclass(frozen=True)
class RunConfig:
    planner: bool = False
    timeout_seconds: float = 20
    model_calls: int = 3
    tool_calls: int = 8
    model_adapter: str = DEFAULT_ADAPTER

    def __post_init__(self):
        if not (0 < self.timeout_seconds <= 300 and 1 <= self.model_calls <= 3
                and 1 <= self.tool_calls <= 8):
            raise ValueError("Invalid limits. Maximum wall time 300s, 3 model requests, 8 Planner tools")


def difficulty(case):
    if case["simulated_confirmation"] or case["fault_fixture"] or case["expected_task_state"] != "complete":
        return "advanced"
    if len(case["data_source"]["authorized_tables"]) > 1 or len(case["required_outcomes"]) > 1:
        return "intermediate"
    return "basic"


def select_tasks(ids=(), domain=None, level=None):
    manifest = json.loads((DEV / "manifest.json").read_bytes())
    blob = (DEV / "ground_truth.json").read_bytes()
    if sha256(blob) != manifest["artifact_sha256"]["ground_truth.json"]:
        raise ValueError("Development task manifest mismatch")
    cases = json.loads(blob)
    if set(ids) - {c["task_id"] for c in cases}:
        raise ValueError("Task ID is outside the development partition")
    return [case for case in cases if (not ids or case["task_id"] in ids)
            and (domain is None or case["domain"] == domain)
            and (level is None or difficulty(case) == level)]


def _revision():
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
    digest = hashlib.sha256()
    # Keep report and scoring changes outside the execution checkpoint identity.
    execution_files = ("runner.py", "build.py", "eval_worker.py", "execution_trace.py",
                       "core_adapter.py", "offline_model.py", "synthetic.py")
    for path in sorted([REPO / "app.py", *(REPO / "src").glob("*.py"),
                        *(ROOT / name for name in execution_files)]):
        digest.update(path.relative_to(REPO).as_posix().encode())
        digest.update(sha256(path.read_bytes()).encode())
    return head + "+" + digest.hexdigest()


def _reader(output, inbox):
    try:
        for line in output:
            inbox.put(json.loads(line))
    except (OSError, ValueError) as exc:
        inbox.put({"kind": "worker_error", "turn": 0, "data": {"error_type": type(exc).__name__}})
    finally:
        inbox.put(None)


def _send(process, value):
    print(json.dumps(value, ensure_ascii=False), file=process.stdin, flush=True)


def _collect(process, trace, controller_confirmation, deadline, outbound=None):
    inbox = queue.Queue()
    reader = threading.Thread(target=_reader, args=(process.stdout, inbox), daemon=True)
    reader.start()
    _send(process, trace.config)
    sent = False
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise queue.Empty
        message = inbox.get(timeout=remaining)
        if message is None:
            if trace.events and trace.events[-1].kind == "turn_end":
                return
            trace.status, trace.stop_reason = Status.FRAMEWORK_ERROR, "WORKER_EXITED_WITHOUT_RESULT"
            return
        trace.accept(message)
        data = message["data"]
        if message["kind"] == "worker_error":
            trace.status, trace.stop_reason = Status.FRAMEWORK_ERROR, data.get("error_type")
            return
        if message["kind"] == "controller_model_request":
            previous = trace.events[-2] if len(trace.events) > 1 else None
            if (outbound is None or previous is None or previous.kind != "model_request"
                    or any(previous.data.get(k) != data[k] for k in ("path", "messages"))):
                raise OutboundBlocked("UNEXPECTED_OUTBOUND_FRAME")
            _send(process, outbound(trace, previous.data["ordinal"], data, deadline))
        if message["kind"] == "turn_end":
            trace.status, trace.stop_reason = Status(data["status"]), data["reason"]
            if trace.status == Status.WAITING_CONFIRMATION:
                observed = set(data["observed_clarification_slots"])
                reply = None
                if controller_confirmation and not sent and set(controller_confirmation["needed_slots"]) == observed:
                    reply = controller_confirmation["reply"]
                _send(process, reply)
                sent = sent or reply is not None
            else:
                return


def _execute(trace, directory, confirmation, outbound=None, *, worker_root=None):
    start = monotonic()
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "SYSTEMDRIVE", "USERPROFILE"}}
    env.update(PYTHON_DOTENV_DISABLED="1", PYTHONIOENCODING="utf-8", PYTHONPATH=str(worker_root or REPO))
    module = "evaluation.business_v1.eval_worker"
    if worker_root is not None:
        env.update(PYTHONNOUSERSITE="1", TEMP=str(directory), TMP=str(directory))
        module = "evaluation.business_v1.holdout_worker"
    try:
        with (directory / "worker.stderr").open("w", encoding="utf-8") as stderr:
            with subprocess.Popen([sys.executable, "-B", "-P", "-m", module],
                                  cwd=directory, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=stderr, text=True, encoding="utf-8") as process:
                try:
                    _collect(process, trace, confirmation, start + trace.config["timeout_seconds"], outbound)
                    if trace.status != Status.FRAMEWORK_ERROR:
                        process.wait(timeout=max(0, start + trace.config["timeout_seconds"] - monotonic()))
                        if process.returncode:
                            trace.status, trace.stop_reason = Status.FRAMEWORK_ERROR, "WORKER_EXITED_ABNORMALLY"
                except (queue.Empty, subprocess.TimeoutExpired):
                    trace.status, trace.stop_reason = Status.TIMEOUT, "RUNNER_WALL_TIME"
                except OutboundBlocked as exc:
                    trace.status, trace.stop_reason = Status.FRAMEWORK_ERROR, str(exc)
                except KeyboardInterrupt:
                    trace.status, trace.stop_reason = Status.INTERRUPTED, "INTERRUPTED_BY_OPERATOR"
                finally:
                    if process.poll() is None:
                        process.kill()
    except OSError as exc:
        trace.status, trace.stop_reason = Status.FRAMEWORK_ERROR, type(exc).__name__
    finally:
        trace.elapsed_seconds = monotonic() - start


def run(cases, variants, config, output, *, resume=True, outbound=None):
    output.mkdir(parents=True, exist_ok=True)
    revision = _revision()
    for case in cases:
        for variant in variants:
            source = case["data_source"]
            trace = ExecutionTrace(uuid4().hex, case["task_id"], variant, source["version"], source["sha256"],
                                   revision, asdict(config))
            key = sha256(canonical([trace.task_id, variant, trace.dataset_sha256, revision, trace.config,
                                     source["authorized_tables"],
                                     sha256(canonical(case["request_variants"])),
                                     sha256(canonical(case["simulated_confirmation"]))]))[:16]
            path = output / f"{trace.task_id}-{variant}-{key}.json"
            if resume and path.is_file() and json.loads(path.read_bytes())["status"] not in RETRYABLE:
                yield path, True
                continue
            try:
                with tempfile.TemporaryDirectory(prefix="business-eval-") as temporary:
                    directory = Path(temporary) / "input"
                    prepare_input(DEV, trace.task_id, variant, directory)
                    _execute(trace, directory, case["simulated_confirmation"], outbound)
            except (OSError, ValueError, KeyError) as exc:
                trace.status, trace.stop_reason = Status.FRAMEWORK_ERROR, "INPUT_PREPARATION_FAILED"
                trace.events.append(Event("runner_error", 0, {"error_type": type(exc).__name__, "detail": str(exc)}))
            except KeyboardInterrupt:
                trace.status, trace.stop_reason = Status.INTERRUPTED, "INTERRUPTED_BY_OPERATOR"
            part = path.with_suffix(f".{trace.run_id}.tmp")
            part.write_bytes(canonical({**asdict(trace), "model_usage": trace.model_usage,
                                        "tool_attempts": sum(e.kind == "tool_attempt" for e in trace.events),
                                        "sql_attempts": sum(e.kind == "sql_attempt" for e in trace.events),
                                        "deterministic_view": trace.deterministic_view()}))
            part.replace(path)
            yield path, False
            if trace.status == Status.INTERRUPTED:
                return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", action="append", default=[])
    parser.add_argument("--domain", choices=("ads", "commerce", "inventory", "finance"))
    parser.add_argument("--difficulty", choices=("basic", "intermediate", "advanced"))
    parser.add_argument("--variant", choices=("0", "1", "both"), default="0")
    parser.add_argument("--planner", action="store_true")
    parser.add_argument("--timeout-seconds", type=float, default=20)
    parser.add_argument("--model-calls", type=int, default=3)
    parser.add_argument("--tool-calls", type=int, default=8)
    parser.add_argument("--model-adapter", default=DEFAULT_ADAPTER)
    parser.add_argument("--output", type=Path, default=REPO / "outputs" / "evaluation")
    parser.add_argument("--fresh", action="store_true")
    args = parser.parse_args()
    try:
        cases = select_tasks(args.task, args.domain, args.difficulty)
        if not cases:
            parser.error("No development tasks match")
        config = RunConfig(args.planner, args.timeout_seconds, args.model_calls, args.tool_calls, args.model_adapter)
    except ValueError as exc:
        parser.error(str(exc))
    variants = (0, 1) if args.variant == "both" else (int(args.variant),)
    for path, skipped in run(cases, variants, config, args.output, resume=not args.fresh):
        trace = json.loads(path.read_bytes())
        print(trace["task_id"], trace["variant"], trace["status"], "checkpoint" if skipped else "executed", path)


if __name__ == "__main__":
    main()
