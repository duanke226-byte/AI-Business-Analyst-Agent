from contextlib import closing
from time import monotonic
from types import SimpleNamespace

import httpx2 as http
import pytest

from evaluation.business_v1.deepseek_benchmark_transport import DeepSeekBroker, Ledger
from evaluation.business_v1.phase5_holdout import execute_slot, isolation_probe, reconcile, stage_code, validate_state
from evaluation.business_v1.runner import DEV, OutboundBlocked, select_tasks


def test_staged_worker_and_transport_use_only_authorized_inputs(tmp_path):
    stage = tmp_path / "runtime"
    stage_code(stage)
    probe = tmp_path / "probe"
    probe.mkdir()
    proof = isolation_probe(stage, tmp_path / "private-canary.txt", probe)
    assert proof["score_file_denied"] and proof["score_directory_denied"]
    observed = []
    ledger = Ledger(tmp_path / "ledger.json", request_limit=192, holdout=True)

    def send(req):
        observed.append(req.read())
        assert b"scorer-only canary" not in observed[-1]
        assert b"ground_truth" not in observed[-1]
        assert ledger.calls[-1]["attempted"]
        return http.Response(200, json={
            "id": "offline-model", "object": "chat.completion", "created": 1, "model": "deepseek-flash",
            "choices": [{"index": 0, "message": {"role": "assistant", "content":
                         '{"can_answer":true,"sql":"SELECT SUM(spend_cents) FROM source_1.delivery",'
                         '"reason":null,"chart":null}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 17, "completion_tokens": 11, "total_tokens": 28},
        })

    case, = select_tasks(["AD01"])
    slot = {"task_id": case["task_id"], "variant": 0, "planner_enabled": False, "run_id": "test"}
    with closing(DeepSeekBroker("offline", ledger, http.MockTransport(send))) as broker:
        trace = execute_slot(slot, case, stage, tmp_path / "input", broker, "test-probe", fixtures=DEV)
    assert trace["status"] == "completed", trace["events"]
    assert reconcile(trace, ledger.calls) is None
    assert trace["model_usage"]["total_tokens"] == 28
    assert ledger.committed == 122
    assert len(observed) == 1


def test_resume_keeps_attempts_and_unsettled_reservation(tmp_path):
    path = tmp_path / "ledger.json"
    ledger = Ledger(path, request_limit=6, cost_limit=5_000_000)
    first = ledger.begin("arm1", 1)
    ledger.reserve(first, 2400)
    resumed = Ledger(path, request_limit=6, cost_limit=5_000_000, resume=True)
    assert resumed.calls == ledger.calls and resumed.committed == 2_116_352
    with pytest.raises(OutboundBlocked, match="ARM_LOGICAL"):
        resumed.begin("arm1", 1)
    second = resumed.begin("arm2", 1)
    resumed.reserve(second, 2400)
    sent = []
    with closing(DeepSeekBroker("offline", resumed, http.MockTransport(sent.append))) as broker:
        with pytest.raises(OutboundBlocked, match="COST_LIMIT"):
            broker(SimpleNamespace(run_id="arm3"), 1,
                   {"path": "nl2sql", "messages": [{"role": "user", "content": "probe"}], "max_tokens": None},
                   monotonic() + 10)
    assert not sent
    end = Ledger(path, request_limit=6, cost_limit=5_000_000, resume=True)
    assert len(end.calls) == 3
    assert sum(row["attempted"] for row in end.calls) == 2
    assert end.committed == 4_232_704
    with pytest.raises(FileNotFoundError):
        Ledger(tmp_path / "missing.json", resume=True)


def test_interrupted_slot_is_not_executed_again(tmp_path):
    slot = {"slot": 1, "task_id": "example", "variant": 0, "planner_enabled": False}
    with pytest.raises(ValueError, match="Interrupted slot"):
        validate_state({"holdout_slots": [slot]}, [{**slot, "state": "started", "run_id": "previous"}],
                       [{"run_id": "previous", "attempted": True}], tmp_path)
