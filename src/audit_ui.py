"""Streamlit business confirmation and local audit history."""
from contextlib import closing
from dataclasses import asdict, replace
import sqlite3

import streamlit as st

from src.analysis_scope import AnalysisScope
from src.audit_engine import run_audit
from src.business_semantics import FieldSemantic, normalize_column
from src.chat_db import (get_conversation_data_sources, list_audit_records, list_data_source_tables,
                         save_audit_record)
from src.metric_engine import TableScope
from src.metric_registry import METRICS
from src.exceptions import DataSourceError
from src.query_engine import build_multi_source_connection
from src.semantic_confirmation import confirm, infer_thousands, profile_confirmations, propose


AUDIT_BLOCKERS = {
    "UNIT_CONFIRMATION_REQUIRED": "请确认明细指标字段的基准单位和换算倍率，并填写对照指标的单位。",
    "UNIT_MISMATCH": "明细换算后的单位与对照指标单位不一致，请核对币种或比例口径。",
    "FIELD_CONFIRMATION_REQUIRED": "请确认指标所需的明细字段，分子和分母应使用不同的列。",
    "MISSING_REQUIRED_FIELD": "缺少审计所需字段，请核对字段映射和筛选列。",
    "GRAIN_MISMATCH": "请核对两侧粒度是否一致，并确保对照筛选只匹配一条汇总记录。",
    "DATE_RANGE_MISMATCH": "请填写有效且一致的明细和对照日期范围。",
    "FILTER_MISMATCH": "请核对两侧同名字段的筛选值是否一致。",
    "EMPTY_SCOPE": "明细筛选未匹配到数据，请检查筛选范围。",
    "EMPTY_COMPARISON": "对照筛选未匹配到汇总记录，请检查筛选值。",
    "NULL_DATA_PRESENT": "指标所需字段存在空值，请检查明细和填报值。",
    "INVALID_NUMERIC_DATA": "指标所需字段存在无效数值，请检查明细和填报值。",
    "ZERO_DENOMINATOR": "汇总后的分母为零，无法计算指标。",
    "DUPLICATE_ROWS": "明细范围存在重复行，请核实数据。",
    "UNAUTHORIZED_TABLE": "当前会话无权读取所选工作表，请核对数据源关联。",
    "SCOPE_UNCONFIRMED": "请确认双方使用可比较的业务范围。",
}


def _mapping(table, metric, key, history):
    decisions = []
    names = [c.actual_column for c in table.columns]
    for concept in metric.required_concepts:
        decision = propose(table, concept)
        found = next((c for record in history for c in record["semantic_confirmations"]
                      if c["status"] == "USER_CONFIRMED"
                      and (c["source_id"], c["table_name"], c["concept"]) ==
                      (table.source_id, table.table, concept)), None)
        if found and any(
                (col.actual_column, col.original_column) == (found["actual_column"], found["original_column"])
                for col in table.columns):
            decision = confirm(table, decision, found["actual_column"], found["unit"], found["multiplier"])
        prefix = f"{key}.{concept}"
        if decision.status == "NEEDS_CONFIRMATION" or st.checkbox(f"调整 {concept}", key=prefix):
            suggested = decision.actual_column if decision.confidence == "high" or found else None
            decision = replace(decision, status="NEEDS_CONFIRMATION")
            choice = st.selectbox(f"{concept} 对应字段", names,
                                  index=names.index(suggested) if suggested in names else None, key=prefix+".column",
                                  placeholder="选择字段或跳过")
            if choice:
                unit = "count"
                if concept in {"revenue", "spend"}:
                    unit = st.text_input(f"{concept} 基准货币单位", key=prefix+".unit")
                multiplier = st.number_input(f"{concept} 换算至基准单位的倍率", min_value=0.000000001,
                                             value=1.0, key=prefix+".scale")
                if unit.strip():
                    decision = confirm(table, decision, choice, unit, multiplier)
                else:
                    decision = replace(decision, warnings=(f"请填写 {concept} 基准货币单位并核对换算倍率。",))
            else:
                decision = replace(decision, actual_column=None, original_column=None,
                                   warnings=(f"请选择 {concept} 对应字段。",),
                                   status="REJECTED" if st.checkbox(f"跳过 {concept}", key=prefix+".skip")
                                   else "NEEDS_CONFIRMATION")
        decisions.append(decision)
    st.table([{"业务字段": c.concept, "物理列": c.actual_column, "匹配": c.match_method,
               "置信度": c.confidence, "单位": c.unit, "状态": c.status,
               "候选": ", ".join(c.candidates)} for c in decisions])
    return decisions


def mapping_blockers(decisions):
    blockers = [message for decision in decisions
                if decision.status not in {"AUTO_CONFIRMED", "USER_CONFIRMED"}
                for message in decision.warnings]
    columns = [d.actual_column for d in decisions if d.actual_column]
    if len(columns) != len(set(columns)):
        blockers.append("分子和分母应使用不同的列。")
    return blockers


def _bounds(label, names, key):
    fields = st.multiselect(label + "筛选字段", names, key=key+".filters")
    filters = {f: st.text_input(label + " · " + f + " 等于", key=key+".eq."+f) for f in fields}
    col = st.selectbox(label + "日期字段（可选）", names, index=None, key=key+".date")
    start = end = None
    if col:
        start = st.date_input(label + "开始日期", value=None, key=key+".start")
        end = st.date_input(label + "结束日期", value=None, key=key+".end")
    return filters, col, start.isoformat() if start else None, end.isoformat() if end else None


def _display(payload):
    result = payload["audit_result"]
    st.write(f"{result['metric_id'].upper()} · {result['status']}")
    st.write("复算值", result["calculated_value"], "填报值", result["reported_value"],
             "绝对差", result["absolute_difference"])
    relative = result["relative_difference"]
    if relative is not None:
        st.write(f"相对差 {relative:.2%}")
    code = result["explanation_code"]
    if code == "WEIGHTED_VS_SIMPLE_AVERAGE":
        st.info("已核实：填报值与渠道 CPM 的简单算术平均一致。整体 CPM 按总花费与总曝光复算。"
                "可能解释是汇总口径不同，报表的生成方式仍需业务方确认。")
    elif result["status"] == "MATCH":
        st.success("已核实：在确认范围与容差内一致。")
    elif result["status"] == "MISMATCH":
        st.warning("检测到差异，原因仍需业务方确认。")
    else:
        st.warning(AUDIT_BLOCKERS.get(code, "当前数据无法完成核对，请展开查看计算依据。"))
    with st.expander("查看计算依据"):
        st.json(payload, expanded=False)


def render_audits(cid, sources):
    if not st.toggle("业务审计与历史", key=f"audit.open.{cid}"):
        return
    books = {s["data_source_id"]: s for s in sources if s["source_type"] == "workbook"}
    sid = st.selectbox("审计工作簿", books.keys(), index=None, format_func=lambda k: books[k]["name"],
                       key=f"audit.book.{cid}")
    try:
        history = list_audit_records(cid)
        if sid is not None:
            if _configure(cid, books[sid], history):
                history = list_audit_records(cid)
        for record in history:
            st.caption(record["timestamp"])
            _display(record)
    except (ValueError, sqlite3.Error, KeyError, OSError, DataSourceError) as exc:
        st.error(f"审计未完成：{exc}")


def _configure(cid, source, history):
    sid = source["data_source_id"]
    prefix = f"audit.{cid}.{sid}"
    manifest = list_data_source_tables(sid)
    entries = {e["table_name"]: e for e in manifest}
    def sheet_name(table):
        return entries[table]["original_name"]
    raw = st.selectbox("明细 Sheet", entries.keys(), index=None, key=prefix+".raw", format_func=sheet_name)
    ref = st.selectbox("对照 Sheet", [k for k in entries if k != raw], index=None,
                       key=prefix+".ref", format_func=sheet_name)
    if not raw or not ref:
        st.info("请选择明细 Sheet 和对照 Sheet。")
        return
    metric_id = st.selectbox("指标", list(METRICS), format_func=str.upper, key=prefix+".metric")
    metric = METRICS[metric_id]
    prefix += f".{raw}.{ref}.{metric_id}"
    def fields(table):
        return tuple(FieldSemantic(c["sql_name"], c["original_name"]) for c in entries[table]["columns"])
    table = TableScope(sid, "source_1", raw, fields(raw))
    names = [c.actual_column for c in table.columns]
    ref_names = [c.actual_column for c in fields(ref)]
    approved = profile_confirmations(table, source.get("business_profiles", {}).get(raw, {}))
    decisions = _mapping(table, metric, prefix, [{"semantic_confirmations": [asdict(c) for c in approved]}, *history])
    base = [c for c in table.columns if normalize_column(c.original_column) == "spd"]
    scaled = [c for c in table.columns if normalize_column(c.original_column) == "spd'000"]
    check_scale = len(base) == len(scaled) == 1 and st.button("验证两列的千倍关系", key=prefix+".infer")
    reported = st.selectbox("填报指标列", ref_names, index=None, key=prefix+".reported")
    reported_unit = st.text_input("填报指标的基准货币单位" if metric_id in {"cpc", "cpm"}
                                  else "填报比例单位（小数比例填 ratio）", key=prefix+".reported_unit")
    group = st.selectbox("用于复算渠道均值的字段（可选）", names, index=None, key=prefix+".channel")
    grain_options = ["整体", "渠道", "Campaign", "月份"]
    grain = st.selectbox("明细汇总后粒度", grain_options, index=None, key=prefix+".grain")
    ref_grain = st.selectbox("对照行粒度", grain_options, index=None, key=prefix+".refgrain")
    filters, date_field, start, end = _bounds("明细", names, prefix+".detail")
    rf, rd, rs, re = _bounds("对照", ref_names, prefix+".reference")
    absolute = st.number_input("绝对容差", min_value=0.0, value=1e-9, format="%.9f", key=prefix+".tol")
    relative = st.number_input("相对容差", min_value=0.0, value=1e-9, format="%.9f", key=prefix+".rel")
    st.caption("执行前请核实双方日期覆盖、筛选对象、基准单位及倍率。对照筛选应定位一条汇总记录。")
    blockers = mapping_blockers(decisions)
    fields_ready = not blockers
    for value, label in (
        (reported, "填报指标列"), (grain, "明细汇总后粒度"), (ref_grain, "对照行粒度"),
        (reported_unit.strip(), "填报指标单位"),
    ):
        if not value:
            blockers.append(f"请填写或选择「{label}」。")
    if grain and ref_grain and grain != ref_grain:
        blockers.append("请选择相同的明细汇总后粒度和对照行粒度。")
    for label, column, lower, upper in (("明细", date_field, start, end), ("对照", rd, rs, re)):
        if column and (not lower or not upper or lower > upper):
            blockers.append(f"请填写有效的{label}开始日期和结束日期。")
    if (start, end) != (rs, re):
        blockers.append("请选择一致的明细和对照日期范围。")
    if reported_unit.strip() and fields_ready:
        expected = decisions[0].unit if metric_id in {"cpc", "cpm"} else "ratio"
        if reported_unit.strip() != expected:
            blockers.append(f"填报指标单位应与复算单位一致，请填写 {expected}。")
        if metric_id == "roi" and decisions[0].unit != decisions[1].unit:
            blockers.append("请将收入和花费换算为相同的基准货币单位。")
    if blockers:
        st.warning("\n".join(f"- {message}" for message in blockers))
    run = st.button("确认以上业务口径并执行审计", key=prefix+".run", disabled=bool(blockers))
    if not (check_scale or (run and not blockers)):
        return
    current = next((s for s in get_conversation_data_sources(cid) if s["data_source_id"] == sid), None)
    if current is None:
        raise ValueError("会话授权已变更")
    conn, (info,) = build_multi_source_connection([current])
    with closing(conn):
        tables = {(sid, t): TableScope.from_source(current, info, t, manifest=manifest) for t in (raw, ref)}
        if check_scale:
            inferred = infer_thousands(conn, tables[sid, raw], base[0].actual_column, scaled[0].actual_column)
            st.info("全表支持千倍关系（inferred），请人工确认单位和倍率。" if inferred
                    else "当前数据不足以确认千倍关系。")
            return
        scope = AnalysisScope(sid, (raw,), metric_id, sid, ref, reported, grain, ref_grain,
                              group, date_field, start, end, rd, rs, re, filters, rf, comparable=True,
                              reported_unit=reported_unit.strip())
        record = run_audit(conn, tables, scope, decisions, abs_tolerance=absolute, rel_tolerance=relative)
    save_audit_record(cid, record)
    return True
