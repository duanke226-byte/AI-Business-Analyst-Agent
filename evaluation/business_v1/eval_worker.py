"""Worker protocol. Only the question, authorized SQLite file and execution config enter here."""
import contextlib
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from .core_adapter import CoreSession, install_offline_guard
from .execution_trace import Status


class ControllerModel:
    identifier = "deepseek-flash"
    version = "DeepSeek-V4.1-Flash-1214"

    def __init__(self, emit):
        self.emit = emit

    def request(self, path, messages, max_tokens):
        self.emit("controller_model_request", path=path, messages=messages, max_tokens=max_tokens)
        reply = json.loads(sys.stdin.readline())
        message = SimpleNamespace(content=reply["content"])
        return SimpleNamespace(choices=[SimpleNamespace(message=message)],
                               usage=SimpleNamespace(**reply["usage"]))


def _json_value(value):
    if isinstance(value, bytes):
        return {"blob_hex": value.hex()}
    raise TypeError(f"Unsupported trace value: {type(value).__name__}")


def main():
    output = sys.stdout
    turn = 0

    def emit(kind, **data):
        print(json.dumps({"kind": kind, "turn": turn, "data": data}, ensure_ascii=False,
                         default=_json_value, allow_nan=False), file=output, flush=True)

    with contextlib.redirect_stdout(sys.stderr):
        try:
            install_offline_guard()
            config = json.loads(sys.stdin.readline())
            if config["model_adapter"] == "controller:deepseek-flash":
                model = ControllerModel(emit)
                transport = "controller"
            else:
                module, factory = config["model_adapter"].split(":")
                model = getattr(importlib.import_module(module), factory)()
                transport = "offline"
            emit("model_adapter", identifier=model.identifier, version=model.version,
                 transport=transport)
            directory = Path.cwd()
            session = CoreSession(directory, config, model, emit)
            question = json.loads((directory / "request.json").read_bytes())["question"]
            while question is not None:
                turn += 1
                emit("user", question=question, simulated_confirmation=turn > 1)
                status, reason, slots = session.turn(question)
                emit("turn_end", status=status, reason=reason, observed_clarification_slots=slots)
                question = json.loads(sys.stdin.readline()) if status == Status.WAITING_CONFIRMATION else None
        except Exception as exc:
            emit("worker_error", error_type=type(exc).__name__, detail=str(exc))


if __name__ == "__main__":
    main()
