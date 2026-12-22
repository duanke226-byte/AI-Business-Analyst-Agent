import hashlib
import logging
from pathlib import Path
import re

import altair as alt
import pandas as pd
import streamlit as st

from src.agent import analyze_multi_source_with_chart
from src.analysis_report import has_report_evidence
from src.audit_ui import render_audits
from src.business_agent_ui import (can_handoff_query, handoff_query, render_business_agent,
                                    resume_business_confirmation, submit_business_question)
from src.business_profile_ui import render_business_profiles, render_month_comparison
from src.chat_intent import QUERY_ROUTING_REVISION, history_sql, route_question
from src.charting import validate_chart_spec
from src.exceptions import (AgentResponseError, APIError, DataSourceError, ProductScopeError,
                            QueryExecutionError, QueryRejectedError, friendly_message)
from src.query_engine import TRUNCATION_NOTICE, source_metadata
from src.query_presentation import followup_presentation
from src.query_reliability import query_diagnostic
from src.query_confirmation import route_query_task
from src.product_confirmation_ui import render_product_confirmation
from src.product_workflow import active_task, apply_reply, finish, remember_task, save_resume, start_task
from src.report_ui import render_report
from src.result_status import REASON_LABELS, result_status
from src.chat_db import (
    create_analysis_report,
    create_conversation,
    delete_conversation,
    get_conversation,
    get_conversation_data_sources,
    get_messages,
    link_conversation_data_source,
    list_agent_runs,
    list_analysis_reports,
    list_conversations,
    list_data_sources,
    save_message,
    set_conversation_archived,
    set_conversation_pinned,
    unlink_conversation_data_source,
    update_conversation_title,
)
from src.data_source_manager import (
    SALES_DB_PATH,
    register_sales_db_source,
    register_uploaded_data_source,
)
from src.conversation_list import conversation_list
from src.init_chat_db import init_db
from src.workbook_ui import discard_draft, workbook_upload
from src.ui_state import next_active_conversation_id_after_delete

APP_TITLE = "AI Business Analyst Agent"
LOGO_PATH = Path(__file__).resolve().parent / "assets" / "logo.png"

st.set_page_config(page_title=APP_TITLE, page_icon=str(LOGO_PATH.with_name("favicon.png")))
st.sidebar.caption(QUERY_ROUTING_REVISION)


@st.cache_resource
def _initialize_metadata():
    init_db()


_initialize_metadata()


def _render_chart_payload(chart_payload):
    """渲染 chart_payload；结构非法、验证失败或渲染异常时静默降级（跳过图表）。"""
    try:
        if not isinstance(chart_payload, dict):
            return
        if chart_payload.get("version") != 1:
            return
        spec = chart_payload.get("spec")
        columns = chart_payload.get("columns")
        data = chart_payload.get("data")
        if not isinstance(spec, dict) or not isinstance(columns, list) or not isinstance(data, list):
            return

        valid, reason = validate_chart_spec(spec, columns, data)
        if not valid:
            logging.warning("历史图表 payload 验证失败，跳过: %s", reason)
            return

        df = pd.DataFrame(data, columns=columns)
        chart_type = spec["type"]
        x = spec["x"]
        y = spec["y"]
        title = spec.get("title")

        # 从真实数据提取 X 字段的首次出现顺序，保证图表严格遵循 SQL 返回顺序，
        # 不按字母/数值重新排序、不修改原 DataFrame。
        x_order = list(dict.fromkeys(df[x].tolist()))

        if chart_type == "bar":
            chart = alt.Chart(df).mark_bar().encode(
                x=alt.X(x, type="nominal", sort=x_order),
                y=alt.Y(y, type="quantitative"),
            ).properties(title=title or "")
        elif chart_type == "line":
            chart = alt.Chart(df).mark_line().encode(
                x=alt.X(x, type="nominal", sort=x_order),
                y=alt.Y(y, type="quantitative"),
            ).properties(title=title or "")
        elif chart_type == "pie":
            chart = alt.Chart(df).mark_arc().encode(
                theta=alt.Theta(field=y, type="quantitative"),
                color=alt.Color(field=x, type="nominal", sort=x_order),
                tooltip=[x, y],
            ).properties(title=title or "")
        else:
            return

        st.altair_chart(chart, width="stretch")
    except Exception:
        logging.warning("图表渲染失败，跳过", exc_info=True)


# ============ 会话管理动作与对话框 ============

@st.dialog("重命名会话")
def rename_dialog(conversation_id):
    conv = get_conversation(conversation_id)
    if conv is None:
        st.error("会话不存在")
        return
    new_title = st.text_input("会话标题", value=conv["title"] or "")
    col1, col2 = st.columns(2)
    with col1:
        if st.button("保存", type="primary", width="stretch"):
            if new_title.strip():
                update_conversation_title(conversation_id, new_title.strip())
            st.rerun()
    with col2:
        if st.button("取消", width="stretch"):
            st.rerun()


@st.dialog("删除会话")
def delete_dialog(conversation_id):
    conv = get_conversation(conversation_id)
    if conv is None:
        st.error("会话不存在")
        return
    st.write(f"确定删除会话「{conv['title']}」？")
    st.caption("将删除该会话的消息与数据源关联，但不会删除共享的数据源文件。")
    col1, col2 = st.columns(2)
    with col1:
        if st.button("确认删除", type="primary", width="stretch"):
            delete_conversation(conversation_id)
            if conversation_id == st.session_state.active_conversation_id:
                st.session_state.active_conversation_id = next_active_conversation_id_after_delete(
                    conversation_id, list_conversations()
                )
            st.rerun()
    with col2:
        if st.button("取消", width="stretch"):
            st.rerun()


def handle_conversation_action(action):
    """处理右键菜单动作（后端校验会话存在后再操作）。"""
    action_type = action.get("type")
    cid = action.get("id")
    if not cid or not action_type:
        return
    if get_conversation(cid) is None:
        return  # 会话不存在，忽略

    if action_type == "switch":
        st.session_state.active_conversation_id = cid
        st.rerun()
    elif action_type in ("pin", "unpin"):
        set_conversation_pinned(cid, action_type == "pin")
        st.rerun()
    elif action_type in ("archive", "unarchive"):
        set_conversation_archived(cid, action_type == "archive")
        if cid == st.session_state.active_conversation_id:
            st.session_state.active_conversation_id = next_active_conversation_id_after_delete(
                cid, list_conversations()
            )
        st.rerun()
    elif action_type == "rename":
        st.session_state.rename_conversation_id = cid
        st.rerun()
    elif action_type == "delete":
        st.session_state.delete_conversation_id = cid
        st.rerun()


# ============ session_state 初始化 ============
if "active_conversation_id" not in st.session_state:
    st.session_state.active_conversation_id = None
if "processed_upload_hash" not in st.session_state:
    # 记录最近一次已处理上传的内容 hash，避免 st.rerun 导致重复导入
    st.session_state.processed_upload_hash = None
if "rename_conversation_id" not in st.session_state:
    st.session_state.rename_conversation_id = None
if "delete_conversation_id" not in st.session_state:
    st.session_state.delete_conversation_id = None


# ============ 侧栏 ============
with st.sidebar:
    logo_column, name_column = st.columns([1, 4], vertical_alignment="center")
    logo_column.image(LOGO_PATH, width=40, output_format="PNG", alt="AI Business Analyst Logo")
    name_column.markdown(f"**{APP_TITLE}**")

    if st.button("＋ 新建对话", use_container_width=True):
        st.session_state.active_conversation_id = create_conversation("新对话")

    st.divider()
    st.caption("历史会话")

    convs_for_ui = []
    for c in list_conversations():
        convs_for_ui.append({"id": c["conversation_id"], "title": c["title"],
                             "pinned": c["is_pinned"], "archived": 0})
    for c in list_conversations(archived=True):
        convs_for_ui.append({"id": c["conversation_id"], "title": c["title"],
                             "pinned": c["is_pinned"], "archived": 1})

    action = conversation_list(convs_for_ui, st.session_state.active_conversation_id)


# 处理右键菜单动作
if action:
    handle_conversation_action(action)

# 弹出重命名 / 删除确认对话框
if st.session_state.get("rename_conversation_id"):
    rename_dialog(st.session_state.pop("rename_conversation_id"))
if st.session_state.get("delete_conversation_id"):
    delete_dialog(st.session_state.pop("delete_conversation_id"))


# ============ 主体 ============
active_cid = st.session_state.active_conversation_id

if active_cid is None:
    st.title(APP_TITLE)
    st.info("请在左侧点击「＋ 新建对话」开始，或选择一个历史会话。")
    st.stop()

# 幂等注册内置 sales.db 数据源（不自动关联到会话）
if SALES_DB_PATH.is_file():
    register_sales_db_source()

current_conv = get_conversation(active_cid)
st.title(APP_TITLE)
st.caption(f"当前会话：{current_conv['title'] if current_conv else '未命名'}")

# ============ 数据源管理 ============
sources = get_conversation_data_sources(active_cid)

with st.expander("数据源管理", expanded=(len(sources) == 0)):
    # 当前会话已关联的数据源
    st.write("**当前会话已关联的数据源：**")
    if sources:
        for s in sources:
            c1, c2 = st.columns([5, 1])
            c1.write(f"• {s['name']}（类型：{s['source_type']}）")
            if s.get("manifest"):
                c1.caption("工作表 · " + "、".join(t["original_name"] for t in s["manifest"]))
            if c2.button("解除", key=f"unlink_{active_cid}_{s['data_source_id']}"):
                unlink_conversation_data_source(active_cid, s["data_source_id"])
                draft = st.session_state.get("workbook_draft")
                if draft and draft["receipt"] and draft["receipt"][1] == s["data_source_id"]:
                    draft["receipt"] = None
                st.rerun()
    else:
        st.write("（无）")

    st.divider()

    # 上传新文件
    st.write("**上传数据文件** · CSV、XLSX、XLSB")
    uploaded_file = st.file_uploader(
        "选择文件",
        type=["csv", "xlsx", "xlsb"],
        key=f"upload_{active_cid}",
    )
    if uploaded_file is None:
        discard_draft()
    elif Path(uploaded_file.name).suffix.lower() in {".xlsx", ".xlsb"}:
        workbook_upload(uploaded_file, active_cid)
    else:
        discard_draft()
        data = uploaded_file.getbuffer()
        content_hash = hashlib.sha256(data).hexdigest()
        upload_sig = f"{active_cid}:{content_hash}"

        if st.session_state.processed_upload_hash == upload_sig:
            st.success(f"文件「{uploaded_file.name}」已上传并关联到当前会话。")
        else:
            try:
                dsid, meta = register_uploaded_data_source(
                    data, uploaded_file.name, active_cid
                )
                st.session_state.processed_upload_hash = upload_sig
                st.success(
                    f"上传成功：{meta['name']}，{meta['row_count']} 行，"
                    f"{len(meta['columns'])} 列（数据源 ID {dsid}）"
                )
                st.rerun()
            except Exception as exc:
                st.error("CSV 上传失败，请检查文件内容后重试。")

    st.divider()

    # 从历史数据源选择并关联
    st.write("**从历史数据源关联**")
    linked_ids = {s["data_source_id"] for s in sources}
    unlinked = [s for s in list_data_sources() if s["data_source_id"] not in linked_ids
                and (s["source_type"] != "sales_db" or Path(s["file_path"]).is_file())]
    if unlinked:
        option_map = {
            f"{s['name']}（{s['source_type']}，ID {s['data_source_id']}）": s["data_source_id"]
            for s in unlinked
        }
        chosen = st.selectbox(
            "选择要关联的数据源",
            list(option_map.keys()),
            key=f"link_select_{active_cid}",
        )
        if st.button("关联到当前会话", key=f"link_btn_{active_cid}"):
            link_conversation_data_source(active_cid, option_map[chosen])
            st.rerun()
    else:
        st.write("（没有可关联的未关联数据源）")


# ============ 授权数据源展示 ============
sources = get_conversation_data_sources(active_cid)

if len(sources) == 0:
    st.warning("当前会话未关联任何数据源，请在「数据源管理」中上传文件或选择历史数据源。")
else:
    names = "、".join(s["name"] for s in sources)
    st.caption(f"当前会话授权访问的数据源：{names}")

# ============ 消息展示 ============
render_audits(active_cid, sources)
if render_business_profiles(active_cid, sources):
    st.rerun()
render_month_comparison(active_cid, sources)

messages = get_messages(active_cid)
latest_execution = next((m["message_id"] for m in reversed(messages) if m.get("sql")), None)
product_pending_id, product_pending = active_task(messages)
for msg in messages:
    with st.chat_message(msg["role"]):
        st.write(msg["content"])
        if msg["role"] == "assistant" and msg["sql"]:
            with st.expander("查看SQL"):
                st.code(msg["sql"], language="sql")
                if params := (msg.get("chart_payload") or {}).get("sql_parameters"):
                    st.json(params, expanded=False)
        if msg.get("truncated"):
            st.caption(TRUNCATION_NOTICE)
        if msg["role"] == "assistant" and msg.get("chart_payload"):
            payload = msg["chart_payload"]
            for item in payload.get("source_metadata", ()):
                st.text(item["sql_table"])
                if payload.get("metadata_view") == "fields":
                    original = item["original_columns"]
                    st.table(pd.DataFrame(
                        [(index, original.get(name, name), kind or "未声明")
                         for index, (name, kind) in enumerate(item["columns"], 1)],
                        columns=["序号", "字段名", "数据类型"],
                    ), hide_index=True, alt="授权表字段清单")
                else:
                    st.table(pd.DataFrame([
                        ("文件名", item["filename"]), ("文件格式", item["format"]),
                        ("原始 Sheet", item["sheet"]), ("SQL 表名", item["sql_table"]),
                        ("行数", f'{item["row_count"]:,}'), ("字段数量", str(len(item["columns"]))),
                    ], columns=["项目", "内容"]), hide_index=True, alt="授权表概况")
            _render_chart_payload(payload)
            if outcome := payload.get("result_status"):
                if outcome["matches"] == "EMPTY":
                    st.caption(REASON_LABELS["NO_MATCHING_RECORDS"])
                with st.expander("查看执行与结果状态"):
                    st.json(outcome, expanded=False)
            if details := payload.get("query_diagnostic"):
                with st.expander("查看查询阶段及校验"):
                    st.json(details, expanded=False)
                    if failed_query := payload.get("failed_query"):
                        st.caption("执行失败的 SQL")
                        st.code(failed_query["sql"], language="sql")
                        st.json(failed_query["parameters"], expanded=False)
            if metric := payload.get("query_metric"):
                st.metric(metric["label"], str(metric["value"]))
            if evidence := payload.get("product_evidence"):
                with st.expander("查看产品匹配及金额口径"):
                    st.json(evidence, expanded=False)
                    if verification := payload.get("verification_sql"):
                        st.caption("同口径独立汇总 SQL")
                        st.code(verification["sql"], language="sql")
                        st.json(verification["parameters"], expanded=False)
                if payload.get("product_scope") and msg["message_id"] == latest_execution and not product_pending and st.button(
                        "更正产品映射", key=f"product.correct.{msg['message_id']}"):
                    correction = start_task("更正产品映射", sources, messages)
                    answer, sql, truncated, details = finish(correction, sources)
                    save_message(active_cid, "assistant", answer, sql, truncated, details)
                    st.rerun()
            if table := payload.get("query_table"):
                frame = pd.DataFrame(table["rows"])
                if frame.empty:
                    frame = pd.DataFrame(columns=range(len(table["columns"])))
                display_names = list(table["columns"])
                used = set()
                for i, name in enumerate(display_names):
                    while name in used:
                        name += " ·"
                    display_names[i] = name
                    used.add(name)
                frame.columns = display_names
                ratios = {name: st.column_config.NumberColumn(format="percent")
                          for name in display_names if payload.get("product_evidence") and name.endswith("占比")}
                st.dataframe(frame, column_config=ratios or None, hide_index=True, alt="查询结果表格")
            if statements := payload.get("history_sql"):
                with st.expander("查看上一轮 SQL", expanded=True):
                    for statement in statements:
                        st.code(statement["sql"], language="sql")
                        if statement["parameters"]:
                            st.json(statement["parameters"], expanded=False)
            if run_id := payload.get("report_run_id"):
                report = list_analysis_reports(active_cid).get(run_id)
                if report:
                    render_report({"run_id": run_id}, report, key_prefix=f"chat.report.{msg['message_id']}")

if product_pending:
    render_product_confirmation(active_cid, product_pending_id, product_pending)

# ============ 输入 ============
planner_enabled, business_context = render_business_agent(active_cid)
if planner_enabled:
    question = st.chat_input("描述要计算、对比或核对的业务问题",
                             key=f"planner.question.{active_cid}", max_chars=2000)
else:
    question = st.chat_input("请输入你的问题")

if question:
    # 1. 读取 question 之前的历史（只传 role + content，不含 SQL）
    history = [
        {"role": m["role"], "content": m["content"]}
        for m in messages
    ]

    # 2. 保存 user 消息
    save_message(active_cid, "user", question)

    sql, truncated, chart_payload = None, False, None
    intent = route_question(question, planner_enabled)
    try:
        product_response = None
        if sources and not planner_enabled and intent == "query":
            if (not product_pending and len(messages) >= 2 and messages[-2]["role"] == "user"
                    and messages[-2]["content"].strip() == question.strip()
                    and (messages[-1].get("chart_payload") or {}).get("product_scope")
                    and re.match(r"(?:我|请)?(?:确认|选择|使用|用|按|记住|仅本次|接受|自定义)", question)):
                product_response = ("该确认已执行，结果见上一条回复。", None, False, None)
            product_cancel = bool(product_pending and re.fullmatch(r"取消(?:这次|当前)?(?:分析|查询|任务)?[。！\s]*", question))
            if product_pending and (product_cancel or apply_reply(product_pending, question)):
                save_resume(active_cid, product_pending_id, product_pending, cancel=product_cancel)
                st.rerun()
            if not product_response and (product_task := start_task(question, sources, messages)):
                if "error" in product_task:
                    product_response = (product_task["error"], None, False,
                                        {"query_diagnostic": {"stage": "业务请求解析失败", "retries": 0},
                                         "result_status": result_status("NOT_RUN", reason="INVALID_REQUEST")})
                else:
                    product_response = finish(product_task, sources)
                    if product_response[1] and product_response[3].get("product_scope"):
                        remember_task(active_cid, product_task)
        response = product_response or (route_query_task(active_cid, question, intent, sources, messages, history)
                                        if sources else None)
        resumed = resume_business_confirmation(active_cid, question, sources) if sources and not response else None
        if response:
            answer, sql, truncated, chart_payload = response
        elif resumed:
            answer = resumed
        elif intent == "history_sql":
            answer, chart_payload = history_sql(messages, list_agent_runs(active_cid), planner_enabled)
        elif intent == "present":
            runs = list_agent_runs(active_cid)
            answer, truncated, chart_payload = followup_presentation(messages, sources, question,
                                                                    runs[0] if runs else None)
        elif intent == "report":
            run = next((r for r in list_agent_runs(active_cid) if has_report_evidence(r)), None)
            if run:
                create_analysis_report(active_cid, run["run_id"])
                answer, chart_payload = "已使用当前会话最新具备报告证据的分析。可在下方预览和下载。", {"report_run_id": run["run_id"]}
            else:
                answer = "当前会话没有可生成报告的分析证据。请先完成一次业务分析或审计。"
        elif not sources:
            answer = "当前会话未关联数据源，请先在「数据源管理」中添加数据源。"
        elif intent in {"overview", "fields"}:
            tables = source_metadata(sources, include_counts=intent == "overview")
            answer = f"当前会话关联 {len(sources)} 个数据源，共 {len(tables)} 张授权表。"
            if intent == "fields":
                answer += f" 共 {sum(len(t['columns']) for t in tables)} 个字段，类型为 SQLite 声明类型。"
            chart_payload = {"metadata_view": intent, "source_metadata": tables}
        elif intent == "audit":
            record = submit_business_question(active_cid, question, business_context)
            if record and can_handoff_query(record):
                answer, sql, truncated, chart_payload = handoff_query(record, sources, history)
            elif record:
                if current_conv and current_conv["title"] == "新对话":
                    update_conversation_title(active_cid, question[:30])
                st.rerun()
            else:
                answer = "当前数据源暂不可用于业务审计，请检查数据源关联。"
        else:
            answer, sql, truncated, chart_payload = analyze_multi_source_with_chart(
                question, sources, history, retain_rows=True
            )
    except (QueryExecutionError, QueryRejectedError) as exc:
        details = dict(getattr(exc, "diagnostic", None) or query_diagnostic(exc))
        answer = details["stage"] + "。" + details["action"]
        chart_payload = {"result_status": details.pop("result_status"), "query_diagnostic": details}
        if failed_query := getattr(exc, "failed_query", None):
            chart_payload["failed_query"] = failed_query
    except (AgentResponseError, APIError) as exc:
        stage = getattr(exc, "query_stage", "模型处理失败")
        answer = stage + "。" + friendly_message(exc)
        if executed := getattr(exc, "query_evidence", None):
            sql, truncated, chart_payload, diagnostic = executed
            chart_payload = {**(chart_payload or {}), "query_diagnostic": {**diagnostic, "stage": stage}}
        else:
            chart_payload = {"query_diagnostic": {"stage": stage, "retries": 0},
                             "result_status": result_status("NOT_RUN", reason="MODEL_FAILED")}
    except DataSourceError as exc:
        answer = friendly_message(exc)
        chart_payload = {"query_diagnostic": {"stage": "授权数据源不可用", "retries": 0},
                         "result_status": result_status("NOT_RUN", reason="SOURCE_UNAVAILABLE")}
    except ProductScopeError as exc:
        answer = str(exc)
        chart_payload = {"query_diagnostic": {"stage": "业务范围校验失败", "retries": 0},
                         "result_status": result_status("NOT_RUN", reason="SCOPE_REJECTED")}
    except Exception as exc:
        logging.warning("聊天处理失败 (%s)", type(exc).__name__)
        answer = friendly_message(exc)

    # 4. 保存 assistant 消息（含 SQL、截断状态与图表）
    save_message(active_cid, "assistant", answer, sql, truncated=truncated,
                 chart_payload=chart_payload)

    # 5. 首次提问时更新标题（仅当仍为「新对话」，不覆盖已生成的标题）
    if current_conv and current_conv["title"] == "新对话":
        update_conversation_title(active_cid, question[:30] or "新对话")

    # 6. 重新渲染，从数据库加载最新消息（chat_input 已重置，不会重复保存）
    st.rerun()
