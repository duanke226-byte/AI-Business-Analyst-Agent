import json
from contextlib import closing
from time import monotonic
from types import SimpleNamespace

import httpx2 as http
import pytest

from evaluation.business_v1 import phase44_benchmark as phase44
from evaluation.business_v1.deepseek_benchmark_transport import DeepSeekBroker, Ledger, MAX_REGRESSION_REQUESTS
from evaluation.business_v1.phase3_benchmark import benchmark
from evaluation.business_v1.runner import OutboundBlocked, select_tasks
from test_deepseek_benchmark_transport import request, response


def test_regression_request_limits_before_send(tmp_path):
    with pytest.raises(ValueError, match="request limit"):
        Ledger(tmp_path / "invalid.json", request_limit=55)
    ledger = Ledger(tmp_path / "ledger.json", request_limit=MAX_REGRESSION_REQUESTS)
    attempts = []

    def send(req):
        attempts.append(req)
        return response()

    with closing(DeepSeekBroker("test", ledger, http.MockTransport(send))) as broker:
        for ordinal in range(54):
            broker(SimpleNamespace(run_id=f"eval-{ordinal}"), 1, request(), monotonic() + 10)
        with pytest.raises(OutboundBlocked, match="LOGICAL_LIMIT"):
            broker(SimpleNamespace(run_id="blocked"), 1, request(), monotonic() + 10)
    assert len(attempts) == len(ledger.calls) == 54
    with pytest.raises(OutboundBlocked, match="HTTP_LIMIT"):
        ledger.reserve({"attempted": False}, 2400)


@pytest.mark.parametrize("valid_pilot", [True, False])
def test_paired_pilot_reconciles_usage_before_next_task(tmp_path, valid_pilot):
    tasks = select_tasks(("AD01", "CO02"))
    cases = {case["task_id"]: case for case in tasks}
    arms = [dict(task_id=task, planner=planner, variant=0, trace=None, status="not_run")
            for task, planner in (("AD01", False), ("AD01", True), ("CO02", False))]
    ledger = Ledger(tmp_path / "ledger.json", request_limit=MAX_REGRESSION_REQUESTS)
    requests = []

    def send(req):
        payload = json.loads(req.read())
        assert payload["thinking"] == {"type": "disabled"}
        requests.append(payload)
        if len(requests) == 2:
            if not valid_pilot:
                return response(prompt=1_048_577)
            plan = {"task_type": "UNSUPPORTED", "required_metrics": [], "source_ids": [], "steps": [],
                    "objective": "Mock business failure", "assumptions": [], "clarification_requirements": []}
            return response(json.dumps(plan))
        table = "delivery" if len(requests) == 1 else "order_header"
        return response(json.dumps({"can_answer": True, "sql": f"SELECT COUNT(*) FROM source_1.{table}",
                                    "reason": None, "chart": None}))

    with closing(DeepSeekBroker("test", ledger, http.MockTransport(send))) as broker:
        result = benchmark(tmp_path, broker, cases, arms, verify_pilot=True)
    assert result == (0 if valid_pilot else 1)
    assert len(requests) == (3 if valid_pilot else 2)
    assert arms[0]["status"] == "completed"
    assert arms[1]["status"] == ("unable_to_execute" if valid_pilot else "framework_error")
    assert arms[2]["status"] == ("completed" if valid_pilot else "not_run")


def test_preflight_never_requests_credentials_or_creates_outputs(tmp_path, monkeypatch):
    destination = tmp_path / "dry-run"
    frozen = tmp_path / "frozen.json"
    frozen.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(phase44, "FROZEN_PLAN", frozen)
    monkeypatch.setattr(phase44, "make_plan", lambda: {})
    monkeypatch.setattr("sys.argv", ["phase44", "--output", str(destination)])

    def unexpected(*args):
        pytest.fail("A dry-run attempted to load credentials or construct a transport")

    monkeypatch.setattr(phase44, "get_key", unexpected)
    monkeypatch.setattr(phase44, "DeepSeekBroker", unexpected)
    assert phase44.main() == 0 and not destination.exists()


def test_freeze_rejects_drift(tmp_path, monkeypatch):
    frozen = tmp_path / "frozen.json"
    frozen.write_text('{"model": "deepseek-flash"}', encoding="utf-8")
    monkeypatch.setattr(phase44, "FROZEN_PLAN", frozen)
    monkeypatch.setattr(phase44, "make_plan", lambda: {"model": "changed"})
    with pytest.raises(ValueError, match="does not match"):
        phase44.verify_plan()
