"""Explicit business entry point alongside the default chat."""
from contextlib import closing
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re

import streamlit as st

from src.agent_executor import AgentExecutor, AgentRunRecord
from src.agent_planner import Limits, deepseek_request
from src.audit_ui import AUDIT_BLOCKERS, _mapping
from src.chat_db import (get_conversation_data_sources, list_agent_runs, list_analysis_reports, list_audit_records,
                         list_data_source_tables, save_agent_run)
from src.exceptions import DataSourceError
from src.metric_engine import TableScope
from src.metric_registry import METRICS
from src.query_engine import build_multi_source_connection, build_schema_info
from src.query_confirmation import apply_confirmation, confirmation_prompt, missing, save_task_profile
from src.report_ui import render_report
from src.result_status import REASON_LABELS
from src.semantic_confirmation import SemanticConfirmation, confirm, profile_confirmations, propose
from src.tool_registry import ToolContext


RUN_STATUS_LABELS = {
    "PLANNED": "待执行", "RUNNING": "执行中", "NEEDS_CONFIRMATION": "等待业务确认",
    "COMPLETED": "分析完成", "FAILED": "分析失败", "LIMIT_REACHED": "达到执行上限",
    "CANCELLED": "已取消", "SKIPPED": "已跳过",
}
RUN_MESSAGES = {
    "TOOL_STEP_LIMIT": "模型生成的计划仍超出工具步骤上限，本次未执行工具。可选定已确认的审计范围，或缩小问题范围。",
    "TOOL_CALL_LIMIT": "工具调用已达到本次上限，已完成的步骤和依据可在下方查看。",
    "MODEL_CALL_LIMIT": "模型请求已达到本次上限，请缩小问题范围后重试。",
    "MODEL_CONTEXT_LIMIT": "问题或数据范围超出模型输入限制，请缩小分析范围。",
    "CONFIRMED_AUDIT_REQUIRED": "请先完成手动审计并选择已确认的审计范围。",
    "MODEL_NOT_CONFIGURED": "尚未配置分析模型。",
    "MODEL_REQUEST_FAILED": "模型请求失败，请稍后重试。",
    "UNKNOWN_METRIC": "计划引用了未登记的指标。请确认业务口径，或使用普通聊天查询表里的原始字段。",
    "DETERMINISTIC_EXPLANATION": "已根据工具返回的证据直接展示结果。",
    "QUERY_TIME_LIMIT": "查询超时，已停止执行。",
    "QUERY_FAILED": "查询未完成，请检查数据源后重试。",
    "QUERY_REJECTED": "查询被安全校验拒绝，请核对授权表及查询范围。",
    "TOOL_INPUT_OR_DATA_INVALID": "工具参数或数据无效，请核对字段和筛选范围。",
    "SOURCE_OR_SCOPE_CHANGED": "数据源或已确认的范围已变更，请重新提交问题。",
    "CANCELLED_OR_SOURCE_CHANGED": "任务已取消或数据源已变更。",
    "CONVERSATION_CHANGED": "切换会话后，待确认任务已取消。",
    "CONFIRMATION_CHANGED": "业务口径已变更，请重新提交问题。",
    "GROUP_LIMIT_EXCEEDED": "分组数超出上限，请缩小筛选范围。",
    "REPLAN_NO_COMPATIBLE_SOURCE": "原指标缺少依据，当前会话没有可核验为同口径的授权备选来源。已保留取得的结果。",
    "REPLAN_SCOPE_FIXED": "原指标缺少依据，已按指定来源或统计口径保留查询范围。",
    "REPLAN_BUDGET_EXHAUSTED": "剩余预算不足以补查原指标。已保留取得的结果。",
    "REPLAN_REJECTED": "补查方案未通过校验或未能确认，已保留取得的结果。",
    "REPLAN_SCOPE_MISMATCH": "备用来源的行数、单位或共有指标无法与原查询对账，补查结果未采用。",
}
FIELD_LABELS = {"revenue": "成交金额／收入", "spend": "投放金额", "clicks": "点击量", "impressions": "曝光量"}


def _run_message(code, fallback):
    return RUN_MESSAGES.get(code) or AUDIT_BLOCKERS.get(code.split(" ", 1)[0]) or fallback


def _revision(sources, manifests):
    items = []
    for src in sources:
        path = Path(src.get("cache_path") or src["file_path"])
        stat = path.stat()
        sid = src["data_source_id"]
        items.append((sid, str(path), stat.st_size, stat.st_mtime_ns, src.get("file_hash"), manifests[sid],
                      src.get("business_profiles", {})))
    return sha256(json.dumps(items, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _display(record):
    st.write(record["user_question"])
    status = RUN_STATUS_LABELS.get(record["execution_status"], "状态未知")
    st.caption(f"{status} · LLM 请求 {record['llm_usage']['llm_call_count']}"
               f" · 工具调用 {record['tool_call_count']}")
    evidence = record["evidence_references"]
    steps = record["step_execution_records"]
    recovery = record.get("replanning")
    if recovery and recovery["status"] == "RECOVERED":
        args = recovery["replacement_step"]["arguments"]
        st.caption(f"{args['metric'].upper()} 已从同口径的授权表「{args['table']}」补查。")
    for step in steps:
        outcome = step.get("result_status")
        if step["status"] == "SKIPPED" and outcome:
            sid = step["step_id"]
            if outcome["reason"] == "MISSING_REQUIRED_FIELD":
                metric, = outcome["metrics"]
                field = FIELD_LABELS.get(metric["field"], metric["field"])
                st.info(f"已跳过 {metric['metric'].upper()} 原步骤 [{sid}] · 缺少必要字段「{field}」。")
            elif blockers := step.get("blocked_by"):
                reasons = "；".join(f"{item['step_id']} · {REASON_LABELS.get(item['reason'], '证据不足')}"
                                    for item in blockers)
                st.info(f"已跳过步骤 {sid} · {reasons}。")
        elif outcome and outcome["matches"] == "EMPTY" and not evidence.get(step["step_id"], {}).get("metrics"):
            st.caption(f"{REASON_LABELS['NO_MATCHING_RECORDS']} [{step['step_id']}]")
    order = list(dict.fromkeys([*record["explanation_order"], *evidence]))
    for key in order:
        item = evidence[key]
        if "row_count" in item:
            st.write(f"匹配记录 · {item['row_count']:,} 行 [{key}]")
        for metric in item.get("metrics", []):
            suffix = f" · {metric['filters']}" if metric["filters"] else ""
            value = (metric["value"] if metric["value"] is not None else
                     REASON_LABELS.get(metric.get("unavailable_reason"), "无法计算"))
            st.write(f"{metric['metric_id'].upper()}{suffix} · {value} [{key}]")
            if metric["metric_id"] in {"cpm", "cpc"} and metric["numerator"] is not None:
                unit = metric["source_columns"].get("spend", {}).get("unit")
                if unit:
                    st.caption(f"投放金额{suffix} · {metric['numerator']:,.2f} {unit} [{key}]")
        if "comparison" in item:
            comp = item["comparison"]
            st.write(f"{comp['status']} · {comp['expected']} / {comp['reported']} "
                     f"· 绝对差 {comp['absolute_difference']} [{key}]")
        if "audit" in item:
            audit = item["audit"]["audit_result"]
            st.write(f"{audit['metric_id'].upper()} · {audit['status']} · 复算 {audit['calculated_value']} "
                     f"· 填报 {audit['reported_value']} [{key}]")
            if audit["relative_difference"] is not None:
                st.write(f"相对差 {audit['relative_difference']:.2%}")
            if audit["explanation_code"] == "WEIGHTED_VS_SIMPLE_AVERAGE":
                st.info("填报值与渠道 CPM 的简单算术平均一致。这个数值关系有待与业务方的报表口径核实。")
            else:
                message = AUDIT_BLOCKERS.get(audit["explanation_code"])
                if message:
                    st.caption(message)
    plan = record["validated_plan"] or {}
    if plan.get("task_type") == "SIMPLE_QUERY":
        st.info("请选择普通聊天入口执行这个查询。")
    elif plan.get("task_type") == "UNSUPPORTED":
        st.info("当前业务工具无法执行此需求。")
    for warning in record["warnings"]:
        st.warning(_run_message(warning, "分析计划未通过校验，请调整问题或审计范围后重试。"))
    for step in steps[-1:]:
        if step["detail"] and step["status"] != "SKIPPED":
            detail = step["detail"]
            st.info(_run_message(detail, detail if any("\u4e00" <= c <= "\u9fff" for c in detail)
                                 else "此步骤无法继续，请查看执行记录并核对业务范围。"))
    if plan.get("clarification_requirements"):
        st.info("请确认业务口径：" + "；".join(plan["clarification_requirements"]))
    if steps:
        with st.expander("查看SQL与工具证据"):
            for step in steps:
                step_id = step["step_id"]
                st.text(f"{step_id} · {step['tool']} · {RUN_STATUS_LABELS.get(step['status'], step['status'])}")
                queries = step.get("sql_queries")
                if queries is None:
                    st.caption("该历史步骤未保存 SQL。")
                elif not queries:
                    st.caption("此步骤没有已执行的 SQL。")
                for query in queries or ():
                    st.code(query["sql"], language="sql")
                    if query["parameters"]:
                        st.caption("绑定参数（按顺序）")
                        st.json(query["parameters"], expanded=False)
                if step["status"] == "COMPLETED" and step_id in evidence:
                    st.caption("工具证据")
                    st.json(evidence[step_id], expanded=False)
    with st.expander("查看分析计划、步骤、依据与用量"):
        st.json(record, expanded=False)


def render_business_agent(cid):
    enabled = st.toggle("业务分析 Planner", key=f"planner.enabled.{cid}")
    if not enabled and not st.session_state.get(f"planner.routed.{cid}"):
        return False, None
    try:
        return enabled, _render(cid)
    except (ValueError, KeyError, OSError, DataSourceError):
        st.error("业务分析无法读取当前来源或确认记录，请检查当前会话关联。")
    return enabled, None


def _render(cid):
    sources = get_conversation_data_sources(cid)
    history = list_agent_runs(cid)
    reports = list_analysis_reports(cid)
    audit_history = list_audit_records(cid)
    manifest = {s["data_source_id"]: list_data_source_tables(s["data_source_id"])
                if s["source_type"] == "workbook" else [] for s in sources}
    try:
        revision = _revision(sources, manifest) if sources else None
    except OSError:
        revision = None
    if revision is None:
        st.info("请为当前会话关联可用的数据源以开始新的分析。")
        for item in history:
            _display(item)
            render_report(item, reports.get(item["run_id"]))
        return
    linked = {s["data_source_id"] for s in sources}
    audits = {a["audit_result"]["audit_id"]: a for a in audit_history
              if a["audit_result"]["status"] in {"MATCH", "MISMATCH"} and
              {a["analysis_scope"]["source_id"], a["analysis_scope"]["comparison_source"]} <= linked}
    selected = st.selectbox("已确认的审计范围（可选）", list(audits), index=0 if len(audits) == 1 else None,
                            format_func=lambda k: audits[k]["timestamp"] + " · " +
                            audits[k]["analysis_scope"]["metric"].upper(),
                            key=f"planner.confirmed_scope.{cid}")
    for item in history:
        _display(item)
        render_report(item, reports.get(item["run_id"]))
        if item["execution_status"] == "NEEDS_CONFIRMATION":
            _pending(cid, item, revision, sources, manifest, audits, selected)
    return sources, manifest, revision, selected, audits.get(selected)


def submit_business_question(cid, question, context):
    if context is None:
        if st.session_state.get(f"planner.enabled.{cid}") or st.session_state.get(f"planner.routed.{cid}"):
            return False
        st.session_state[f"planner.routed.{cid}"] = True
        context = _render(cid)
    if context is None:
        return False
    sources, manifest, revision, selected, audit = context
    record = AgentRunRecord(cid, question, revision, selected_audit_id=selected,
                            submitted_at=datetime.now().isoformat())
    _run(record, sources, manifest, audit)
    return record


def can_handoff_query(record):
    from src.chat_intent import route_question

    plan = record.validated_plan or {}
    question = record.user_question
    if (record.execution_status != "COMPLETED" or record.selected_audit_id or record.tool_call_count
            or record.step_execution_records or record.evidence_references or plan.get("steps")
            or not plan.get("source_ids") or plan.get("required_metrics") or plan.get("clarification_requirements")
            or record.llm_usage["llm_call_count"] >= Limits().llm_calls
            or route_question(question, False) != "query"):
        return False
    kind = plan.get("task_type")
    if kind == "SIMPLE_QUERY":
        return True
    # A single lookup or total can take the existing authorized SQL path once.
    return (kind == "UNSUPPORTED"
            and bool(re.search(r"是多少|多少[？?。]?$|\b(?:how many|how much)\b", question, re.I))
            and not re.search(r"分别|同时|以及|对比|预测|推断|compare|forecast|\band\b", question, re.I))


def handoff_query(record, sources, history):
    from src.agent import analyze_multi_source_with_chart

    allowed = set(record.validated_plan["source_ids"])
    authorized = [source for source in sources if source["data_source_id"] in allowed]
    answer, sql, truncated, payload = analyze_multi_source_with_chart(
        record.user_question, authorized, history, retain_rows=True)
    return ("已转入授权数据查询。\n\n" + answer, sql, truncated,
            {**(payload or {}), "planner_handoff": record.run_id})


def resume_business_confirmation(cid, question, sources):
    """Continue a saved calculate_metric step with the user's explicit declarations."""
    item = next((run for run in list_agent_runs(cid)
                 if run["execution_status"] == "NEEDS_CONFIRMATION"), None)
    if not item or not item.get("step_execution_records"):
        return None
    pause = item["step_execution_records"][-1]
    if pause["tool"] != "calculate_metric":
        return None
    step = next(s for s in item["validated_plan"]["steps"] if s["step_id"] == pause["step_id"])
    args = step["arguments"]
    draft = item.get("confirmation_draft")
    concept = draft["concept"] if draft else (pause.get("detail") or "").partition(" ")[0]
    if concept not in {"spend", "revenue"} or not any(
            token in question for token in ("确认", "字段", "倍率", "币种", "单位")):
        return None
    manifest = {s["data_source_id"]: list_data_source_tables(s["data_source_id"])
                if s["source_type"] == "workbook" else [] for s in sources}
    revision = _revision(sources, manifest)
    record = AgentRunRecord(**item)
    if revision != record.source_revision:
        return "数据源或业务范围已变化，请重新提交分析。"
    schema = build_schema_info(sources)
    table = _tables(sources, schema, manifest).get((args["source_id"], args["table"]))
    if table is None:
        return "原任务数据表已无授权，请重新关联后提交分析。"
    proposed = propose(table, concept)
    task = draft or dict(kind="query", concept=concept, source_id=table.source_id, table=table.table,
                         month=None, month_basis=None, month_fields=[],
                         fields={c.actual_column: c.original_column for c in table.columns},
                         needs_amount=True, values={"column": proposed.actual_column} if proposed.actual_column else {})
    if not apply_confirmation(task, question):
        return confirmation_prompt(task)
    if missing(task):
        record.confirmation_draft = task
        save_agent_run(record)
        return confirmation_prompt(task)
    audit = next((a for a in list_audit_records(cid)
                  if a["audit_result"]["audit_id"] == record.selected_audit_id), None)
    if record.selected_audit_id and audit is None:
        return "原任务的已确认审计范围不可用，请重新提交分析。"
    values = task["values"]
    decision = confirm(table, proposed, values["column"], values["currency"], values["multiplier"])
    record.confirmation_draft = None
    _run(record, sources, manifest, audit, resume=True, decisions=[decision])
    if record.execution_status != "CANCELLED":
        save_task_profile(cid, task)
        record.source_revision = _revision(get_conversation_data_sources(cid), manifest)
        save_agent_run(record)
    st.session_state[f"planner.routed.{cid}"] = True
    return "已确认字段和单位，并继续原 Planner 任务。详情与实际执行 SQL 见业务分析记录。"


def _pending(cid, item, revision, sources, manifest, audits, selected):
    record = AgentRunRecord(**item)
    key = "planner.run." + record.run_id
    if st.button("取消任务", key=key+".cancel") or revision != record.source_revision:
        record.execution_status = "CANCELLED"
        record.warnings.append("CANCELLED_OR_SOURCE_CHANGED")
        save_agent_run(record)
        st.rerun()
    if record.validated_plan["task_type"] == "NEEDS_CLARIFICATION":
        return
    last_step = record.step_execution_records[-1] if record.step_execution_records else None
    paused = next((s for s in record.validated_plan["steps"] if last_step and
                   last_step["status"] == "NEEDS_CONFIRMATION" and s["step_id"] == last_step["step_id"]), None)
    roi_confirmed = False
    decisions = []
    if paused and paused["tool_name"] in {"calculate_metric", "audit_reported_metric"}:
        args = paused["arguments"]
        metric = METRICS[args["metric"]]
        recovery = record.replanning
        is_recovery = bool(recovery and recovery["replacement_step_id"] == paused["step_id"])
        if metric.metric_id == "roi":
            if is_recovery:
                origin = recovery["original_step"]["arguments"]["table"]
                st.info(f"补查来源「{args['table']}」。继续前，请核实它与原表「{origin}」在本次筛选下的 ROI 归因口径。")
            roi_confirmed = st.checkbox("确认收入、花费与 ROI 归因范围一致", key=key+".roi")
        if paused["tool_name"] == "calculate_metric" and not is_recovery:
            with st.expander("确认待计算指标的字段和单位"):
                table = _tables(sources, build_schema_info(sources), manifest)[args["source_id"], args["table"]]
                decisions = _mapping(table, metric, key, [])
    if st.button("用已确认口径继续", key=key+".resume"):
        selected = record.selected_audit_id or selected
        if selected and selected not in audits:
            record.execution_status = "CANCELLED"
            record.warnings.append("SOURCE_OR_SCOPE_CHANGED")
            save_agent_run(record)
        else:
            record.selected_audit_id = selected
            _run(record, sources, manifest, audits.get(selected), resume=True,
                 decisions=decisions, roi_confirmed=roi_confirmed)
        st.rerun()


def _tables(sources, schema, manifest):
    return {(src["data_source_id"], table): TableScope.from_source(
                src, info, table, manifest=manifest[src["data_source_id"]])
            for src, info in zip(sources, schema) for table in info["tables"]}


def _run(record, sources, manifest, audit, *, resume=False, decisions=(), roi_confirmed=False):
    progress = st.empty()
    executor = AgentExecutor(deepseek_request, progress=progress.info)
    conn, schema = build_multi_source_connection(sources)
    with closing(conn):
        tables = _tables(sources, schema, manifest)
        scope = audit["analysis_scope"] if audit else None
        approved = [asdict(c) for source in sources
                    for name, profile in source.get("business_profiles", {}).items()
                    if (table := tables.get((source["data_source_id"], name)))
                    for c in profile_confirmations(table, profile)]
        saved = approved + (list(audit["semantic_confirmations"]) if audit else [])
        binding = {(c["source_id"], c["table_name"], c["concept"]): c
                   for c in saved + record.confirmed_fields}
        for c in decisions:
            if c.status == "USER_CONFIRMED":
                key = (c.source_id, c.table_name, c.concept)
                if key in binding and binding[key] != asdict(c) and record.scope_revision:
                    record.execution_status = "CANCELLED"
                    record.warnings.append("CONFIRMATION_CHANGED")
                    save_agent_run(record)
                    return
                binding[key] = asdict(c)
        record.confirmed_fields = list(binding.values())
        ctx = ToolContext(conn, tables, tuple(SemanticConfirmation(**c) for c in binding.values()),
                          scope, roi_confirmed, audit["audit_result"]["tolerance"] if audit else {},
                          source_names={source["data_source_id"]: source["name"] for source in sources})
        revision = record.selected_audit_id or ""
        if resume:
            executor.resume(record, ctx, conversation_id=record.conversation_id,
                            source_revision=_revision(sources, manifest), scope_revision=revision)
        else:
            executor.start(record, ctx, scope_revision=revision)
    save_agent_run(record)
