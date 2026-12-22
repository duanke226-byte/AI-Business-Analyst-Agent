"""Budgeted DeepSeek transport for the paired development benchmarks."""
import json
import os
from time import monotonic

import httpx2 as http
from openai import APIError, OpenAI

from .build import canonical
from .runner import OutboundBlocked

MODEL = "deepseek-flash"
VERSION = "DeepSeek-V4.1-Flash-1214"
HOST = "https://api.deepseek.com"
THINKING = {"type": "disabled"}
MAX_REQUESTS = 30
MAX_REGRESSION_REQUESTS = 54
MAX_HOLDOUT_REQUESTS = 192
MAX_PER_ARM = 3
MAX_MICROYUAN = 10_000_000
# Reserve the whole published context ceiling (binary interpretation of 1M).
MAX_INPUT = 1_048_576
MAX_OUTPUT = 2400
MAX_BODY_BYTES = 96 * 1024
INPUT_RATE = 2
OUTPUT_RATE = 8


class Ledger:
    """Persist an attempted send and its worst-case charge before transmitting."""
    def __init__(self, path, *, request_limit=MAX_REQUESTS, cost_limit=MAX_MICROYUAN, resume=False,
                 holdout=False):
        ceiling = MAX_HOLDOUT_REQUESTS if holdout else MAX_REGRESSION_REQUESTS
        if type(request_limit) is not int or not 1 <= request_limit <= ceiling:
            raise ValueError("Invalid benchmark request limit")
        if type(cost_limit) is not int or not 1 <= cost_limit <= MAX_MICROYUAN:
            raise ValueError("Invalid benchmark cost limit")
        self.path = path
        self.request_limit = request_limit
        self.cost_limit = cost_limit
        if resume:
            self.calls = json.loads(path.read_bytes())
            self._validate_history()
        else:
            self.calls = []
            self._write(path, "xb")

    @property
    def committed(self):
        return sum(row.get("cost_bound_microyuan", 0) for row in self.calls)

    def _validate_history(self):
        if not isinstance(self.calls, list) or len(self.calls) > self.request_limit:
            raise ValueError("Invalid persisted request count")
        ordinals = {}
        for row in self.calls:
            run_id, ordinal = row["run_id"], row["ordinal"]
            if (not isinstance(run_id, str) or not run_id or type(ordinal) is not int
                    or not 1 <= ordinal <= MAX_PER_ARM or ordinal != ordinals.get(run_id, 0) + 1
                    or type(row["attempted"]) is not bool):
                raise ValueError("Invalid persisted request sequence")
            ordinals[run_id] = ordinal
            if not row["attempted"]:
                if any(k in row for k in ("reserved_microyuan", "cost_bound_microyuan", "total_tokens")):
                    raise ValueError("Unexpected charge for unsent request")
                continue
            cap = row["output_cap"]
            if type(cap) is not int or not 1 <= cap <= MAX_OUTPUT:
                raise ValueError("Invalid persisted output limit")
            reserved = MAX_INPUT * INPUT_RATE + cap * OUTPUT_RATE
            if row["reserved_microyuan"] != reserved:
                raise ValueError("Invalid persisted reservation")
            cost = reserved
            if "total_tokens" in row:
                prompt, output = row["prompt_tokens"], row["completion_tokens"]
                if (type(prompt) is not int or type(output) is not int
                        or not 0 <= prompt <= MAX_INPUT or not 0 <= output <= cap
                        or row["total_tokens"] != prompt + output):
                    raise ValueError("Invalid persisted usage")
                cost = prompt * INPUT_RATE + output * OUTPUT_RATE
            if row["cost_bound_microyuan"] != cost:
                raise ValueError("Invalid persisted charge")
        if self.committed > self.cost_limit:
            raise ValueError("Persisted charges exceed budget")

    def _write(self, path, mode):
        with path.open(mode) as stream:
            stream.write(canonical(self.calls))
            stream.flush()
            os.fsync(stream.fileno())

    def save(self):
        pending = self.path.with_suffix(".tmp")
        self._write(pending, "wb")
        pending.replace(self.path)

    def begin(self, run_id, ordinal):
        if len(self.calls) >= self.request_limit:
            raise OutboundBlocked("LOGICAL_LIMIT")
        prior = sum(row["run_id"] == run_id for row in self.calls)
        if ordinal != prior + 1 or ordinal > MAX_PER_ARM:
            raise OutboundBlocked("ARM_LOGICAL_LIMIT_OR_SEQUENCE")
        row = {"run_id": run_id, "ordinal": ordinal, "attempted": False}
        self.calls.append(row)
        self.save()
        return row

    def reserve(self, row, output_cap):
        if row["attempted"] or sum(item["attempted"] for item in self.calls) >= self.request_limit:
            raise OutboundBlocked("HTTP_LIMIT_OR_DUPLICATE")
        reserve = MAX_INPUT * INPUT_RATE + output_cap * OUTPUT_RATE
        if self.committed + reserve > self.cost_limit:
            raise OutboundBlocked("COST_LIMIT")
        row.update(attempted=True, output_cap=output_cap, reserved_microyuan=reserve,
                   cost_bound_microyuan=reserve)
        self.save()

    def settle(self, row, response):
        if response.model.lower() not in {MODEL, VERSION.lower()}:
            raise OutboundBlocked("UNEXPECTED_RESPONSE_MODEL")
        if len(response.choices) != 1 or response.choices[0].message.content is None:
            raise OutboundBlocked("RESPONSE_WITHOUT_CONTENT")
        usage = response.usage
        if usage is None:
            raise OutboundBlocked("MISSING_USAGE")
        counts = {key: getattr(usage, key, None) for key in ("prompt_tokens", "completion_tokens", "total_tokens")}
        prompt, output, total = counts.values()
        if (not row["attempted"] or any(type(value) is not int for value in counts.values())
                or not 0 <= prompt <= MAX_INPUT or not 0 <= output <= row["output_cap"]
                or prompt + output != total):
            raise OutboundBlocked("USAGE_OUTSIDE_RESERVATION")
        raw_usage = usage.model_dump()
        hit = raw_usage.get("prompt_cache_hit_tokens")
        if hit is None:
            hit = (raw_usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        miss = raw_usage.get("prompt_cache_miss_tokens")
        row.update(counts, cache_hit_tokens=hit, cache_miss_tokens=miss, response_model=response.model,
                   response_id=response.id, system_fingerprint=getattr(response, "system_fingerprint", None),
                   finish_reason=response.choices[0].finish_reason,
                   cost_bound_microyuan=prompt * INPUT_RATE + output * OUTPUT_RATE)
        self.save()
        return {"content": response.choices[0].message.content, "usage": counts}


class BudgetTransport(http.BaseTransport):
    def __init__(self, ledger, inner):
        self.ledger = ledger
        self.inner = inner
        self.active = None

    def handle_request(self, request):
        if not self.active:
            raise OutboundBlocked("UNBOUND_HTTP_REQUEST")
        row, output_cap = self.active
        raw = request.read()
        if request.method != "POST" or str(request.url) != HOST + "/chat/completions":
            raise OutboundBlocked("UNEXPECTED_ENDPOINT")
        if len(raw) > MAX_BODY_BYTES:
            raise OutboundBlocked("REQUEST_BODY_LIMIT")
        payload = json.loads(raw)
        if (payload.get("model") != MODEL or payload.get("thinking") != THINKING
                or payload.get("max_tokens") != output_cap or payload.get("stream") is not False
                or any(key in payload for key in ("tools", "functions", "web_search_options", "n"))):
            raise OutboundBlocked("MODEL_CONFIGURATION_DRIFT")
        self.ledger.reserve(row, output_cap)
        return self.inner.handle_request(request)

    def close(self):
        self.inner.close()


class DeepSeekBroker:
    def __init__(self, key, ledger, inner=None):
        self.ledger = ledger
        self.transport = BudgetTransport(ledger, http.HTTPTransport(retries=0) if inner is None else inner)
        client = http.Client(transport=self.transport, follow_redirects=False, trust_env=False)
        self.client = OpenAI(api_key=key, base_url=HOST, max_retries=0, http_client=client)

    def close(self):
        self.client.close()

    def __call__(self, trace, ordinal, request, deadline):
        messages = request["messages"]
        if (request["path"] not in {"planner", "nl2sql"} or not messages or
                any(set(item) != {"role", "content"} or item["role"] not in {"system", "user", "assistant"}
                    or not isinstance(item["content"], str) for item in messages)):
            raise OutboundBlocked("INVALID_TEXT_REQUEST")
        requested = request["max_tokens"]
        cap = MAX_OUTPUT if requested is None else requested
        if type(cap) is not int or not 0 < cap <= MAX_OUTPUT:
            raise OutboundBlocked("OUTPUT_TOKEN_LIMIT")
        remaining = deadline - monotonic()
        if remaining <= 1:
            raise OutboundBlocked("DEADLINE_BEFORE_REQUEST")
        row = self.ledger.begin(trace.run_id, ordinal)
        self.transport.active = row, cap
        try:
            options = {"response_format": {"type": "json_object"}} if request["path"] == "planner" else {}
            response = self.client.chat.completions.create(
                model=MODEL, messages=messages, max_tokens=cap, stream=False,
                temperature=0, extra_body={"thinking": THINKING},
                timeout=min(35, remaining - 0.5), **options,
            )
            return self.ledger.settle(row, response)
        except APIError as exc:
            # The SDK wraps transport exceptions. Recover the policy reason, never log the body or headers.
            cause = exc.__cause__
            code = str(cause) if isinstance(cause, OutboundBlocked) else type(exc).__name__
            row.update(error=code, http_status=getattr(exc, "status_code", None))
            self.ledger.save()
            raise OutboundBlocked(code) from None
        except OutboundBlocked as exc:
            row["error"] = str(exc)
            self.ledger.save()
            raise
        finally:
            self.transport.active = None
