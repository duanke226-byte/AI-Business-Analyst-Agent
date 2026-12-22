import json
from contextlib import closing
from time import monotonic
from types import SimpleNamespace

import httpx2 as http
import pytest

from evaluation.business_v1.deepseek_benchmark_transport import (
    DeepSeekBroker, Ledger, MAX_INPUT, MAX_MICROYUAN, MAX_OUTPUT, MAX_REQUESTS, VERSION,
)
from evaluation.business_v1.runner import OutboundBlocked, RunConfig, run, select_tasks


def response(content="Synthetic response", prompt=45, output=14):
    return http.Response(200, json={
        "id": "mock-response", "object": "chat.completion", "created": 1, "model": "deepseek-flash",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": output, "total_tokens": prompt + output},
    })


def request(path="nl2sql"):
    return {"path": path, "messages": [{"role": "user", "content": "offline probe"}], "max_tokens": None}


@pytest.mark.parametrize("status", [200, 307, 429, 500, "timeout"])
def test_each_model_request_reserves_once_before_sdk_send(tmp_path, status):
    ledger = Ledger(tmp_path / "ledger.json")
    seen = []
    def send(req):
        visit = json.loads(req.read())
        row = json.loads(ledger.path.read_bytes())[0]
        assert row["attempted"] and row["reserved_microyuan"] == MAX_INPUT * 2 + MAX_OUTPUT * 8
        assert visit["thinking"] == {"type": "disabled"} and visit["model"] == "deepseek-flash"
        assert visit["max_tokens"] == MAX_OUTPUT and visit["stream"] is False
        seen.append(req)
        if status == "timeout":
            raise http.ReadTimeout("simulated", request=req)
        if status != 200:
            return http.Response(status, headers={"Location": "https://api.deepseek.com/wrong"})
        return response()

    with closing(DeepSeekBroker("test", ledger, http.MockTransport(send))) as broker:
        if status == 200:
            assert broker(SimpleNamespace(run_id="arm"), 1, request(), monotonic() + 10)["usage"]["total_tokens"] == 59
            assert ledger.calls[0]["cost_bound_microyuan"] == 202
        else:
            with pytest.raises(OutboundBlocked):
                broker(SimpleNamespace(run_id="arm"), 1, request(), monotonic() + 10)
            assert ledger.calls[0]["cost_bound_microyuan"] == ledger.calls[0]["reserved_microyuan"]
    assert len(seen) == 1


def test_global_per_arm_and_price_gates(tmp_path):
    ledger = Ledger(tmp_path / "ledger.json")
    arm = SimpleNamespace(run_id="arm")
    sent = []
    def send(req):
        sent.append(req)
        return response()
    with closing(DeepSeekBroker("test", ledger, http.MockTransport(send))) as broker:
        for ordinal in range(1, 4):
            broker(arm, ordinal, request(), monotonic() + 10)
        with pytest.raises(OutboundBlocked, match="ARM_LOGICAL"):
            broker(arm, 4, request(), monotonic() + 10)
        for index in range(MAX_REQUESTS - 3):
            broker(SimpleNamespace(run_id=f"new-{index}"), 1, request(), monotonic() + 10)
        with pytest.raises(OutboundBlocked, match="LOGICAL_LIMIT"):
            broker(SimpleNamespace(run_id="last"), 1, request(), monotonic() + 10)
    assert len(sent) == MAX_REQUESTS

    ledger = Ledger(tmp_path / "fee.json")
    row = ledger.begin("pending", 1)
    row["cost_bound_microyuan"] = MAX_MICROYUAN
    with closing(DeepSeekBroker("test", ledger, http.MockTransport(send))) as broker:
        with pytest.raises(OutboundBlocked, match="COST_LIMIT"):
            broker(arm, 1, request(), monotonic() + 10)
    assert len(sent) == MAX_REQUESTS
    assert not ledger.calls[-1]["attempted"]


def test_http_duplicate_and_provider_usage_fail_closed(tmp_path):
    ledger = Ledger(tmp_path / "http.json")
    allocated = ledger.begin("arm", 1)
    ledger.reserve(allocated, 100)
    with pytest.raises(OutboundBlocked, match="DUPLICATE"):
        ledger.reserve(allocated, 100)
    def send(req):
        return response(prompt=MAX_INPUT + 1)
    with closing(DeepSeekBroker("test", ledger, http.MockTransport(send))) as broker:
        with pytest.raises(OutboundBlocked, match="OUTSIDE_RESERVATION"):
            broker(SimpleNamespace(run_id="other"), 1, request(), monotonic() + 10)
    assert ledger.calls[-1]["cost_bound_microyuan"] == ledger.calls[-1]["reserved_microyuan"]


def test_worker_uses_only_controller_broker_and_saves_actual_usage(tmp_path):
    ledger = Ledger(tmp_path / "ledger.json")
    seen = []
    def handle(req):
        seen.append(json.loads(req.read()))
        if len(seen) == 1:
            return response(json.dumps({"can_answer": True, "sql": "SELECT SUM(spend_cents) FROM source_1.delivery",
                                        "reason": None, "chart": None}))
        return response("Offline transport fixture")
    with closing(DeepSeekBroker("test", ledger, http.MockTransport(handle))) as broker:
        [(trace_path, _)] = list(run(select_tasks(["AD01"]), [0],
                                    RunConfig(model_adapter="controller:deepseek-flash", timeout_seconds=45),
                                    tmp_path / "traces", outbound=broker))
    trace = json.loads(trace_path.read_bytes())
    assert trace["status"] == "completed"
    assert trace["model_usage"]["requests"] == len(ledger.calls) == len(seen) == 1
    assert trace["model_usage"]["total_tokens"] == 59
    assert [e["data"]["version"] for e in trace["events"] if e["kind"] == "model_adapter"] == [VERSION]
    assert all(row["attempted"] and row["run_id"] == trace["run_id"] for row in ledger.calls)
