"""Versioned observations exchanged between the evaluation controller and worker."""
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class Status(StrEnum):
    COMPLETED = "completed"
    WAITING_CONFIRMATION = "waiting_confirmation"
    PARTIAL_RESULT = "partial_result"
    UNABLE_TO_EXECUTE = "unable_to_execute"
    TOOL_ERROR = "tool_error"
    TIMEOUT = "timeout"
    BUDGET_EXHAUSTED = "budget_exhausted"
    SECURITY_BLOCKED = "security_blocked"
    FRAMEWORK_ERROR = "framework_error"
    INTERRUPTED = "interrupted"


@dataclass
class Event:
    kind: str
    turn: int
    data: dict[str, Any]


@dataclass
class ExecutionTrace:
    run_id: str
    task_id: str
    variant: int
    dataset_version: str
    dataset_sha256: str
    code_revision: str
    config: dict[str, Any]
    events: list[Event] = field(default_factory=list)
    status: Status = Status.INTERRUPTED
    stop_reason: str | None = None
    elapsed_seconds: float | None = None
    trace_version: str = "1.0"

    def accept(self, message):
        self.events.append(Event(**message))

    @property
    def model_usage(self):
        attempts = [e.data for e in self.events if e.kind == "model_request"]
        responses = [e.data for e in self.events if e.kind == "model_response"]
        usage = {
            key: sum(r[key] for r in responses)
            if len(responses) == len(attempts) and all(type(r.get(key)) is int for r in responses)
            else None
            for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        }
        return {**usage, "requests": len(attempts), "cost": None,
                "models": sorted({r["model"] for r in attempts})}

    def deterministic_view(self):
        """Projection for comparing repeated runs with equivalent observed behavior."""
        transient = {"elapsed_seconds", "execution_duration", "run_id", "source_revision",
                     "submitted_at", "revision"}
        def strip(value):
            if isinstance(value, dict):
                return {k: strip(item) for k, item in value.items() if k not in transient}
            if isinstance(value, list):
                return [strip(item) for item in value]
            return value
        return strip({"task_id": self.task_id, "variant": self.variant, "status": self.status,
                      "stop_reason": self.stop_reason, "events": [vars(e) for e in self.events]})
