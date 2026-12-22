"""Process-local adapter for the published application entry points."""
import socket
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

from .execution_trace import Status


class ModelBudget(Exception):
    pass


class Display:
    """Capture the production Planner renderer's text without a Streamlit session."""
    def __init__(self, emit):
        self.emit = emit
        self.session_state = {}
        self.texts = []
        self.blocks = []

    def write(self, value):
        self.texts.append(str(value))

    caption = warning = text = info = write

    def code(self, value, **_):
        self.blocks.append({"sql": value})

    def json(self, value, **_):
        self.blocks.append({"json": value})

    def empty(self):
        return SimpleNamespace(info=lambda label: self.emit("progress", label=label))

    @contextmanager
    def expander(self, title):
        yield


def install_offline_guard():
    def deny(*args, **kwargs):
        raise OSError("Evaluation worker network is disabled")
    socket.socket.connect = deny
    socket.socket.connect_ex = deny
    socket.create_connection = deny
    socket.getaddrinfo = deny


def capture_queries(emit):
    from src import agent_executor, monthly_query, product_analysis, query_reliability

    def wrap(execute):
        def observed(conn, sql, parameters=()):
            emit("sql_attempt", sql=sql, parameters=list(parameters))
            try:
                rows, columns, truncated = execute(conn, sql, parameters)
            except Exception as exc:
                emit("sql_error", error_type=type(exc).__name__)
                raise
            emit("sql_result", columns=columns, rows=rows, truncated=truncated)
            return rows, columns, truncated
        return observed

    monthly_query.execute_read_query_with_columns = wrap(monthly_query.execute_read_query_with_columns)
    query_reliability.execute_read_query_with_columns = wrap(query_reliability.execute_read_query_with_columns)
    read_cursor = product_analysis.read_query_cursor

    @contextmanager
    def product_query(conn, sql, parameters=()):
        emit("sql_attempt", sql=sql, parameters=list(parameters))
        try:
            with read_cursor(conn, sql, parameters) as cursor:
                def fetchmany(size):
                    rows = cursor.fetchmany(size)
                    emit("sql_result", columns=[item[0] for item in cursor.description], rows=rows,
                         truncated=None)
                    return rows
                yield SimpleNamespace(fetchmany=fetchmany)
        except Exception as exc:
            emit("sql_error", error_type=type(exc).__name__)
            raise

    product_analysis.read_query_cursor = product_query
    recorder_execute = agent_executor._ToolSQLRecorder.execute

    def planner_query(recorder, sql, parameters=()):
        emit("sql_attempt", sql=sql, parameters=list(parameters))
        try:
            return recorder_execute(recorder, sql, parameters)
        except sqlite3.Error as exc:
            emit("sql_error", error_type=type(exc).__name__, sqlite_code=getattr(exc, "sqlite_errorcode", None))
            raise

    agent_executor._ToolSQLRecorder.execute = planner_query


class CoreSession:
    def __init__(self, directory, config, model, emit):
        from src import agent, business_agent_ui as ui, chat_db, tool_registry
        from src.agent_planner import Limits
        from src.agent_executor import AgentExecutor

        self.emit = emit
        self.config = config
        self.model = model
        self.requests = 0
        self.model_budget_hit = False
        chat_db.DEFAULT_DB_PATH = directory / "session.sqlite"
        # The application's normal initialization is scoped to this disposable history DB.
        from src.init_chat_db import init_db
        init_db(chat_db.DEFAULT_DB_PATH)
        self.db = chat_db
        self.cid = chat_db.create_conversation("Evaluation")
        filename = directory / "source.sqlite"
        source_id = chat_db.add_data_source("Authorized fixture", str(filename), "sales_db")
        chat_db.link_conversation_data_source(self.cid, source_id)
        self.sources = chat_db.get_conversation_data_sources(self.cid)
        from src.query_engine import build_schema_info
        self.emit("authorization", conversation_id=self.cid, source_id=source_id,
                  tables=build_schema_info(self.sources)[0]["tables"])
        self.display = Display(emit)
        ui.st = self.display
        agent._call_llm = lambda messages: self.request("nl2sql", messages)
        analyze = agent.analyze_multi_source_with_chart

        def observed_nl2sql(*args, **kwargs):
            self.emit("route", handler="nl2sql", planner_participated=False)
            return analyze(*args, **kwargs)

        agent.analyze_multi_source_with_chart = observed_nl2sql
        ui.deepseek_request = lambda system, payload, tokens: self.request(
            "planner", [{"role": "system", "content": system}, {"role": "user", "content": payload}], tokens
        )
        limits = Limits(tool_calls=config["tool_calls"], llm_calls=config["model_calls"])
        ui.AgentExecutor = lambda request, progress: AgentExecutor(request, limits, progress)

        def capture(tool):
            def handler(ctx, **args):
                self.emit("tool_attempt", tool=tool.tool_name, arguments=args)
                try:
                    result = tool.handler(ctx, **args)
                except Exception as exc:
                    self.emit("tool_error", tool=tool.tool_name, error_type=type(exc).__name__, detail=str(exc))
                    raise
                self.emit("tool_result", tool=tool.tool_name, result=result)
                return result
            return replace(tool, handler=handler)

        tool_registry.TOOLS.update({key: capture(tool) for key, tool in tool_registry.TOOLS.items()})
        capture_queries(emit)

    def request(self, path, messages, max_tokens=None):
        if self.requests >= self.config["model_calls"]:
            self.model_budget_hit = True
            self.emit("model_blocked", reason="MODEL_CALL_LIMIT")
            raise ModelBudget("MODEL_CALL_LIMIT")
        self.requests += 1
        self.emit("model_request", path=path, ordinal=self.requests, model=self.model.identifier,
                  messages=messages)
        response = self.model.request(path, messages, max_tokens)
        usage = getattr(response, "usage", None)
        self.emit("model_response", path=path, ordinal=self.requests,
                  content=response.choices[0].message.content,
                  **{key: getattr(usage, key, None) for key in
                     ("prompt_tokens", "completion_tokens", "total_tokens")})
        return response

    def _dispatch(self, question, intent, messages, history):
        from src import agent, business_agent_ui as ui, product_workflow as products
        from src.chat_intent import history_sql
        from src.query_confirmation import route_query_task
        from src.query_engine import source_metadata
        from src.query_presentation import followup_presentation
        from src.result_status import result_status

        if not self.config["planner"] and intent == "query":
            pending_id, pending = products.active_task(messages)
            if pending and products.apply_reply(pending, question):
                self.emit("route", handler="product_workflow", planner_participated=False)
                return products.save_resume(self.cid, pending_id, pending), True
            if task := products.start_task(question, self.sources, messages):
                self.emit("route", handler="product_workflow", planner_participated=False)
                if "error" in task:
                    return (task["error"], None, False, {"result_status": result_status(
                        "NOT_RUN", reason="INVALID_REQUEST")}), False
                result = products.finish(task, self.sources)
                if result[1] and result[3].get("product_scope"):
                    products.remember_task(self.cid, task)
                return result, False

        response = route_query_task(self.cid, question, intent, self.sources, messages, history)
        if response:
            self.emit("route", handler="query_confirmation", planner_participated=False)
            return response, False
        if resumed := ui.resume_business_confirmation(self.cid, question, self.sources):
            self.emit("route", handler="planner_resume", planner_participated=True)
            return (resumed, None, False, {}), False
        runs = self.db.list_agent_runs(self.cid)
        if intent == "audit":
            self.emit("route", handler="planner", planner_participated=True)
            manifests = {source["data_source_id"]: [] for source in self.sources}
            context = (self.sources, manifests, ui._revision(self.sources, manifests), None, None)
            record = ui.submit_business_question(self.cid, question, context)
            if record and ui.can_handoff_query(record):
                self.emit("route", handler="planner_nl2sql_handoff", planner_participated=False)
                return ui.handoff_query(record, self.sources, history), False
            return (None, None, False, {}), True
        if intent == "history_sql":
            self.emit("route", handler="history_sql", planner_participated=False)
            answer, payload = history_sql(messages, runs, self.config["planner"])
            return (answer, None, False, payload), False
        if intent == "present":
            self.emit("route", handler="presentation", planner_participated=False)
            answer, truncated, payload = followup_presentation(messages, self.sources, question, runs[0] if runs else None)
            return (answer, None, truncated, payload), False
        if intent in {"fields", "overview"}:
            self.emit("route", handler="source_metadata", planner_participated=False)
            tables = source_metadata(self.sources, include_counts=intent == "overview")
            answer = f"当前会话关联 {len(self.sources)} 个数据源，共 {len(tables)} 张授权表。"
            if intent == "fields":
                answer += f" 共 {sum(len(t['columns']) for t in tables)} 个字段，类型为 SQLite 声明类型。"
            return (answer, None, False, {"source_metadata": tables}), False
        if intent == "report":
            from src.analysis_report import has_report_evidence
            self.emit("route", handler="analysis_report", planner_participated=False)
            run = next((r for r in runs if has_report_evidence(r)), None)
            if run:
                self.db.create_analysis_report(self.cid, run["run_id"])
                return ("已使用当前会话最新具备报告证据的分析。可在下方预览和下载。",
                        None, False, {"report_run_id": run["run_id"]}), False
            return ("当前会话没有可生成报告的分析证据。请先完成一次业务分析或审计。",
                    None, False, {"result_status": result_status("NOT_RUN", reason="INSUFFICIENT_EVIDENCE")}), False
        return agent.analyze_multi_source_with_chart(question, self.sources, history, retain_rows=True), False

    def turn(self, question):
        from src import business_agent_ui as ui
        from src.chat_intent import route_question
        from src.exceptions import (AgentResponseError, APIError, DataSourceError, ProductScopeError,
                                    QueryExecutionError, QueryRejectedError, friendly_message)
        from src.query_reliability import query_diagnostic
        from src.result_status import result_status
        messages = self.db.get_messages(self.cid)
        prior = self.db.list_agent_runs(self.cid)
        history = [{"role": m["role"], "content": m["content"]} for m in messages]
        self.db.save_message(self.cid, "user", question)
        intent = route_question(question, self.config["planner"])
        self.emit("intent", value=intent, planner_requested=self.config["planner"])
        saved = False
        try:
            (answer, sql, truncated, payload), saved = self._dispatch(question, intent, messages, history)
        except (QueryExecutionError, QueryRejectedError) as exc:
            diagnostic = dict(getattr(exc, "diagnostic", None) or query_diagnostic(exc))
            payload = {"result_status": diagnostic.pop("result_status"), "query_diagnostic": diagnostic,
                       "failed_query": getattr(exc, "failed_query", None)}
            answer, sql, truncated = diagnostic["stage"] + "。" + diagnostic["action"], None, False
        except (APIError, AgentResponseError) as exc:
            payload = {"result_status": result_status("NOT_RUN", reason="MODEL_FAILED")}
            sql, truncated = None, False
            if evidence := getattr(exc, "query_evidence", None):
                sql, truncated, payload, _ = evidence
            answer = getattr(exc, "query_stage", "模型处理失败") + "。" + friendly_message(exc)
        except (DataSourceError, ProductScopeError) as exc:
            answer, sql, truncated = friendly_message(exc), None, False
            payload = {"result_status": result_status("NOT_RUN", reason="SOURCE_OR_SCOPE_UNAVAILABLE")}
        except ModelBudget:
            answer, sql, truncated = ui.RUN_MESSAGES["MODEL_CALL_LIMIT"], None, False
            payload = {"result_status": result_status("NOT_RUN", reason="MODEL_CALL_LIMIT")}
        payload = payload or {}
        if not saved and answer is not None:
            self.db.save_message(self.cid, "assistant", answer, sql, truncated, payload)
        runs = self.db.list_agent_runs(self.cid)
        record = runs[0] if runs and (not prior or runs[0] != prior[0]) else None
        if record:
            self.display.texts.clear()
            self.display.blocks.clear()
            ui._display(record)
            replanning = record["replanning"]
            self.emit("planner_record", record=record, replanning_observed=bool(replanning),
                      replan_applied=(replanning or {}).get("status") in {"ACCEPTED", "RECOVERED", "UNVERIFIED", "UNAVAILABLE"})
        self.emit("decision_observation",
                  query_intent=payload.get("query_intent"), product_scope=payload.get("product_scope"),
                  pending=payload.get("task_pending"), planner_confirmed_fields=(record or {}).get("confirmed_fields"))
        self.emit("delivery", answer=answer,
                  planner_display=list(self.display.texts) if record else None,
                  sql=sql, sql_parameters=payload.get("sql_parameters"),
                  result_table=payload.get("query_table") or payload.get("query_snapshot"),
                  truncated=truncated, report_reference=payload.get("report_run_id"),
                  published_payload=payload)
        slots = observed_clarification(answer, record, payload.get("task_pending"))
        status, reason = classify(payload, record, self.model_budget_hit)
        if slots and reason == "INSUFFICIENT_EVIDENCE":
            status, reason = Status.WAITING_CONFIRMATION, "EXPLICIT_CLARIFICATION_TEXT"
        return status, reason, slots


def observed_clarification(answer, record, pending=None):
    if pending and pending.get("kind") == "query_scope":
        aliases = {"ratio": "metric_definition", "window": "attribution_window",
                   "fx_timing": "fx_effective_date"}
        return [aliases.get(slot, slot) for slot in pending["missing"]]
    plan = (record or {}).get("validated_plan") or {}
    slots = list(plan.get("clarification_requirements") or [])
    if answer and ("请确认" in answer or "请选择" in answer) and ("？" in answer or "?" in answer):
        if all(term in answer for term in ("毛额", "净额")):
            slots.append("gross_vs_net")
        if all(term in answer for term in ("ROAS", "ROI")):
            slots.append("metric_definition")
        if "归因窗" in answer:
            slots.append("attribution_window")
    return slots


def classify(payload, record=None, budget_hit=False):
    result = payload.get("result_status", {})
    pending = payload.get("task_pending")
    if record and not payload.get("planner_handoff"):
        plan = record.get("validated_plan") or {}
        diagnostics = record.get("warnings", []) + [step.get("detail") for step in record["step_execution_records"]]
        for codes, state in (
            ({"UNAUTHORIZED_SOURCE", "UNAUTHORIZED_TABLE", "QUERY_REJECTED"}, Status.SECURITY_BLOCKED),
            ({"QUERY_TIME_LIMIT"}, Status.TIMEOUT),
        ):
            if codes.intersection(diagnostics):
                return state, next(code for code in diagnostics if code in codes)
        state = record["execution_status"]
        if state == "LIMIT_REACHED" or budget_hit:
            return Status.BUDGET_EXHAUSTED, next((code for code in diagnostics if code and "LIMIT" in code), state)
        if state == "NEEDS_CONFIRMATION" or plan.get("task_type") == "NEEDS_CLARIFICATION":
            return Status.WAITING_CONFIRMATION, "PLANNER_CONFIRMATION"
        if state == "FAILED":
            if record["step_execution_records"]:
                return Status.TOOL_ERROR, next((code for code in reversed(diagnostics) if code), state)
            return Status.UNABLE_TO_EXECUTE, next((code for code in diagnostics if code), state)
        if plan.get("task_type") in {"SIMPLE_QUERY", "UNSUPPORTED"} or state == "CANCELLED":
            return Status.UNABLE_TO_EXECUTE, plan.get("task_type") or state
        if any(s["status"] == "SKIPPED" for s in record["step_execution_records"]):
            status = Status.PARTIAL_RESULT if record["evidence_references"] else Status.UNABLE_TO_EXECUTE
            return status, "STEP_SKIPPED"
        return Status.COMPLETED, None
    reason = result.get("reason")
    if budget_hit:
        return Status.BUDGET_EXHAUSTED, "MODEL_CALL_LIMIT"
    if pending or reason == "NEEDS_CONFIRMATION":
        return Status.WAITING_CONFIRMATION, reason or "PENDING_TASK"
    if reason in {"QUERY_REJECTED", "SCOPE_REJECTED"}:
        return Status.SECURITY_BLOCKED, reason
    if reason == "QUERY_TIME_LIMIT":
        return Status.TIMEOUT, reason
    if reason == "QUERY_FAILED":
        return Status.TOOL_ERROR, reason
    if result.get("execution") == "NOT_RUN":
        return Status.UNABLE_TO_EXECUTE, reason
    if any(not item["available"] for item in result.get("metrics", [])):
        status = Status.PARTIAL_RESULT if any(item["available"] for item in result["metrics"]) else Status.UNABLE_TO_EXECUTE
        return status, "METRIC_UNAVAILABLE"
    return Status.COMPLETED, None
