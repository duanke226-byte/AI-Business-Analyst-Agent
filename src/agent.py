import json
import logging
import os
import re

from dotenv import load_dotenv
from openai import (
    APIConnectionError as OpenAIConnectionError,
    APITimeoutError as OpenAITimeoutError,
    APIError as OpenAIAPIError,
    APIStatusError as OpenAIAPIStatusError,
    AuthenticationError as OpenAIAuthenticationError,
    InternalServerError as OpenAIInternalServerError,
    OpenAI,
    RateLimitError as OpenAIRateLimitError,
)

from src.exceptions import (
    AgentResponseError,
    APIError,
    APIAuthenticationError,
    APIConnectionError,
    APIRateLimitError,
    APIServerError,
    APITimeoutError,
)
from src.charting import (
    ChartingError,
    build_chart_payload,
    is_chart_suitable,
    parse_chart_spec,
    validate_chart_spec,
)
from src.query_reliability import (amount_conflict, complete_sql, confirmed_task_matches,
                                   month_scope_needs_confirmation, query_intent_evidence,
                                   reusable_month_scope, run_query, sql_features)
from src.query_presentation import display_cell, factual_answer, inferred_chart
from src.query_semantics import field_guidance
from src.result_status import query_output_status, result_status

API_TIMEOUT_SECONDS = 60.0

load_dotenv()

api_key = os.getenv("DEEPSEEK_API_KEY")

client = OpenAI(
    api_key=api_key,
    base_url="https://api.deepseek.com",
    max_retries=0,
) if api_key else None


def deepseek_model_options():
    """Use process/.env overrides without rewriting the user's settings."""
    model = os.getenv("DEEPSEEK_MODEL", "").strip() or "deepseek-flash"
    mode = os.getenv("DEEPSEEK_THINKING", "").strip().lower()
    if mode and mode not in {"enabled", "disabled"}:
        raise APIError("DEEPSEEK_THINKING 仅支持 enabled 或 disabled")
    options = {"model": model}
    if mode or model.casefold() in {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro"}:
        options["extra_body"] = {"thinking": {"type": mode or "disabled"}}
    return options


def _call_llm(messages):
    """调用 DeepSeek，把 OpenAI SDK 异常转换为项目内部异常。"""
    if client is None:
        raise APIAuthenticationError("未配置 DEEPSEEK_API_KEY")
    try:
        return client.chat.completions.create(
            **deepseek_model_options(),
            messages=messages,
            timeout=API_TIMEOUT_SECONDS,
        )
    except OpenAITimeoutError as exc:
        raise APITimeoutError("AI 服务响应超时") from exc
    except OpenAIConnectionError as exc:
        raise APIConnectionError("无法连接 AI 服务") from exc
    except OpenAIAuthenticationError as exc:
        raise APIAuthenticationError("AI 服务认证失败") from exc
    except OpenAIRateLimitError as exc:
        raise APIRateLimitError("AI 服务请求过于频繁") from exc
    except OpenAIInternalServerError as exc:
        raise APIServerError("AI 服务内部错误") from exc
    except OpenAIAPIStatusError as exc:
        raise APIServerError(f"AI 服务返回错误（状态码 {exc.status_code}）") from exc
    except OpenAIAPIError as exc:
        raise APIServerError("AI 服务调用失败") from exc


def _format_history(history):
    """把历史消息列表格式化为纯文本，只取 role 和 content（不含 SQL）。"""
    if not history:
        return "（无）"
    lines = []
    for message in history:
        role = message.get("role", "")
        content = message.get("content", "")
        lines.append(f"{role}: {content}")
    return "\n".join(lines)


def _build_schema_prompt(schema_info):
    """根据 schema_info 生成给 LLM 的数据库结构提示（含字段类型）。"""
    lines = []
    for info in schema_info:
        lines.append(f"数据源 {info['alias']}（{info['name']}）：")
        for table_name, columns in info["tables"].items():
            cols = ", ".join(f"{name} {col_type}".strip() for name, col_type in columns)
            lines.append(f"- {table_name}({cols})")
    return "\n".join(lines)


def _build_value_hints_prompt(value_hints):
    """把 value_hints 格式化为 prompt 文本。"""
    if not value_hints:
        return "（无）"
    lines = []
    for alias, tables in value_hints.items():
        for table_name, cols in tables.items():
            for col_name, values in cols.items():
                lines.append(f"- {alias}.{table_name}.{col_name}: {', '.join(values)}")
    return "\n".join(lines)


def _parse_plan_response(raw):
    """解析 LLM 返回的计划 JSON，返回 (can_answer, sql, reason, chart_spec)。

    解析失败或格式无效时抛 AgentResponseError；调用方不得把非 SQL 文本传入查询引擎。
    chart_spec 为原始 chart 字典（可后续规范化），chart 为 null/缺失/非法时返回 None。
    """
    text = (raw or "").strip()
    text = text.replace("```json", "").replace("```", "").strip()

    data = None
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if match:
            try:
                data = json.loads(match.group(0))
            except (json.JSONDecodeError, ValueError):
                data = None

    if not isinstance(data, dict):
        raise AgentResponseError("AI 返回的计划格式无效，已安全停止")

    can_answer = data.get("can_answer")
    if can_answer in (True, "true", "True", 1, "1"):
        sql = data.get("sql")
        if not sql or not str(sql).strip():
            raise AgentResponseError("AI 返回的 SQL 为空")
        chart = data.get("chart")
        chart_spec = chart if isinstance(chart, dict) else None
        return True, str(sql).strip(), None, chart_spec

    reason = data.get("reason") or "当前数据源缺少回答问题所需的信息"
    return False, None, str(reason), None


def _build_chart_payload_or_none(chart_spec, columns, rows):
    """根据 chart_spec 与查询结果构建 chart_payload；任何失败都安全降级为 None。

    图表失败只代表图表附加能力失败，不影响 SQL 执行和文字回答。
    """
    if not chart_spec:
        return None
    try:
        if not is_chart_suitable(columns, rows):
            return None
        spec = parse_chart_spec(chart_spec)
        if spec is None:
            return None
        valid, reason = validate_chart_spec(spec, columns, rows)
        if not valid:
            logging.warning("图表验证失败，降级为无图表: %s", reason)
            return None
        return build_chart_payload(spec, columns, rows)
    except ChartingError:
        logging.warning("图表构建失败，降级为无图表", exc_info=True)
        return None
    except Exception:
        logging.warning("图表处理异常，降级为无图表", exc_info=True)
        return None


def _requests_complete_table(question):
    return bool(re.search(
        r"(?:全部|所有|完整)(?:的)?(?:结果|明细|行|记录|数据|表格)|(?:全部|完整)(?:列出|显示|展示)"
        r"|(?:列出|展示|显示)(?:全部|所有)|\b(?:all|every) (?:rows?|records?|results?)\b|\bfull (?:results?|table)\b",
        question, re.IGNORECASE,
    ) and not re.search(r"前\s*\d+|(?:top|limit|first)\s+\d+", question, re.IGNORECASE))


def _analyze_multi_source_internal(question, sources, history=None, *, retain_rows=False, confirmed_task=None,
                                   confirmed_scope=None):
    """核心分析实现，返回 (answer, sql, truncated, chart_payload)。"""
    from src.operational_scope import run_contract

    if operational := run_contract(question, sources):
        return operational
    from src.query_engine import (
        MAX_RESULT_ROWS,
        build_multi_source_connection,
        build_value_hints,
    )

    history_text = _format_history(history)

    full_table = _requests_complete_table(question)
    conn, schema_info = build_multi_source_connection(sources, value_semantics=True)
    model_stage = "SQL 生成失败"
    try:
        from src.query_scope import (confirmation_response, continued_period, inspect_scope, ratio_matches_scope,
                                     ratio_delivery_missing, scope_notice, scope_prompt, sql_matches_scope)
        scoped_question = continued_period(question, history)
        scope = inspect_scope(scoped_question, sources, schema_info, conn, confirmed_scope,
                              continued=scoped_question != question)
        if confirmed_scope and (not scope or confirmed_scope["revision"] != scope["revision"]):
            return "授权数据源已变化，请重新确认范围。", None, False, {"task_closed": True}
        if scope and scope["missing"]:
            return confirmation_response(scope)
        if scope and scope.get("fx_required"):
            return ("已记录期间和汇率说明。当前无法从授权数据验证各原币到目标币种的汇率及生效范围，"
                    "将保留原任务，未计算折算金额。可改查各原币金额。", None, False,
                    {"business_scope": scope, "task_closed": True,
                     "result_status": result_status("NOT_RUN", reason="FX_EVIDENCE_UNVERIFIED")})
        scoped_prompt = scope_prompt(scope) if scope else ""
        schema_prompt = _build_schema_prompt(schema_info)
        value_hints_prompt = _build_value_hints_prompt(build_value_hints(schema_info))
        field_prompt = field_guidance(sources, schema_info)
        completeness = "用户要求完整结果，不使用任意 LIMIT 或 OFFSET。" if full_table else ""

        response = _call_llm([
            {
                "role": "system",
                "content": f"""
你是一个数据分析 SQL 规划器。

【当前授权数据源 Schema —— 唯一有效的数据库结构依据】
{schema_prompt}

【当前授权数据源字段值参考 —— 用于匹配用户自然语言中的值】
{value_hints_prompt}

【业务字段识别】
{field_prompt}
花费、销售额和收入是独立指标。金额默认按原字段存储口径返回。
字段来源、币种或倍率不明确时说明待确认，禁止自行换算、混加或替换金额类型。
已确认口径优先使用其对应字段。按原始字段报告时标明原始单位；用户要求基准单位时，
只使用已确认的同币种倍率。没有经过确认的汇率时不可执行跨币种转换。
字段有歧义时请求确认，除非用户明确指定实际字段。
分类比较用 business_category(字段, '数据源别名', '表名', '字段名')，对筛选值使用同样的函数。
明确要求按规范分类汇总时可按该键分组，明细保留原始值，不推断实体别名。
要求精确匹配、区分大小写或空格时，按原始值匹配，不使用分类规范化。
用 business_date(字段) 将混合日期转成 ISO 日期比较，不能无歧义转换时返回 NULL。
整月比较使用 business_month(带年份的日期或月份列) 或 business_month(年份列, 月份编号列)。
同一表存在独立年月列和 CY/MM 两列时，必须确认采用哪一种业务口径；
两者不能 OR 合并，不能用缺失记录从另一口径补齐，不能把仅有月份编号的列当成年月。
{completeness}

【历史对话上下文 —— 用于恢复查询意图和省略内容，不代表当前数据库结构或数据】
{history_text}

请先判断【当前授权数据源 Schema】是否包含回答用户问题所需的字段与关联关系，然后返回 JSON：

1. 如果数据源足够回答，返回：
{{"can_answer": true, "sql": "单条 SELECT 或只读 WITH 查询", "reason": null, "chart": null}}

2. 如果数据源缺少必要字段或信息，无法回答，返回：
{{"can_answer": false, "sql": null, "reason": "用中文说明缺少什么信息"}}

【图表（可选）】chart 字段是可选附加输出，不是每次都必须生成：
- 只有图表能明显改善数据理解时才生成；单一数值、简单事实、单个排名结果通常不需要图表。
- 多类别数值比较适合 "bar"；按时间变化的趋势适合 "line"；类别构成与占比适合 "pie"。
- chart.x 和 chart.y 必须对应 SQL 最终 SELECT 输出的列名（使用 AS 别名时必须用最终别名，不能用原始字段名替代）。
- 无法确定合适的 X/Y 字段时，chart 必须为 null。
- 不得虚构不存在的列，不得生成 Python 绘图代码，不得因图表而改变原有 SQL 查询意图。
- 适合时返回：{{"chart": {{"type": "bar", "x": "product", "y": "total_sales", "title": "各产品销售额"}}}}

规则：
- 只有【当前授权数据源 Schema】中列出的表和字段才能用于 SQL。
- 历史对话中出现的任何表名、字段名、SQL 或查询结果都只是对话内容，不能作为当前数据库结构或数据的依据，不得据此虚构表或字段。
- 【查询意图继承】历史对话可以用于恢复用户尚未改变的分析意图：分析对象（如 product）、指标（如 sales）、筛选条件（如 region='Japan'）、排序规则（如 sales DESC）、分组方式、排名语义（第几名）、时间范围等。
- 处理省略式追问（如"第二名呢"、"第三名呢"、"那 China 呢"、"只看 Japan 呢"、"再下一名呢"）时：先恢复最近仍然有效的查询意图，再结合本轮新增或替换的条件生成完整 SQL。
- 条件替换：当用户用新值替换旧条件（如先问 Japan、再问"那 China 呢"）时，应替换旧值，不保留旧值。
- 条件新增：当用户新增条件（如先问所有产品、再问"只看 Japan 呢"）时，应保留原查询意图并新增该条件。
- 排名变化：连续排名（第一名→第二名→第三名）时，只改变排名（用 LIMIT/OFFSET 表达），保留排序规则和其它有效条件。
- 必须重新查询：即使历史回答已经给出结果，也必须生成新的 SQL 并重新查询数据库，不能从历史回答直接推导最终结果。
- 用户自然语言中的值（如"日本"）应尽量匹配【字段值参考】中的实际存储值（如"Japan"）；SQL 必须使用数据库实际存在的值，不允许自行翻译、编造或替换存储值。
- 如果无法确定自然语言与实际存储值的对应关系，应拒绝猜测并在 reason 中要求用户澄清。
- 只允许单条 SELECT 或只读 WITH ... SELECT 查询。
- 表名必须用数据库别名限定，例如 source_1.products、source_2.uploaded_data。
- 允许跨库 JOIN、GROUP BY、ORDER BY、聚合函数、子查询。
- 不要生成 ATTACH、DETACH、PRAGMA、INSERT、UPDATE、DELETE 或任何 DDL。
- 只返回 JSON，不要解释，不要用 markdown 代码块包裹。
"""
            },
            {"role": "user", "content": question + ("\n已核实范围：" + scoped_prompt if scoped_prompt else "")},
        ])

        raw_plan = response.choices[0].message.content
        can_answer, sql, reason, chart_spec = _parse_plan_response(raw_plan)

        if not can_answer:
            return reason, None, False, {
                "query_diagnostic": {"stage": "SQL 未生成", "retries": 0},
                "result_status": result_status("NOT_RUN", reason="INSUFFICIENT_EVIDENCE"),
            }
        if confirmed_task and not confirmed_task_matches(sql, confirmed_task):
            return ("生成的查询未准确采用已确认的表、字段或年月，已停止执行。请检查确认的范围。",
                    None, False, {"query_diagnostic": {"stage": "口径校验失败", "retries": 0},
                                  "result_status": result_status("NOT_RUN", reason="SCOPE_REJECTED")})

        if amount_conflict(question, sql, sources, schema_info):
            return ("查询选用的金额字段与问题口径不同。请明确要查询的是花费、销售额还是收入，以及对应字段或单位。",
                    None, False, {"query_diagnostic": {"stage": "业务口径待确认", "retries": 0},
                                  "result_status": result_status("NOT_RUN", reason="NEEDS_CONFIRMATION")})
        if month_scope_needs_confirmation(question, sql, sources, schema_info):
            return ("目标表有两种月份口径。请选择按 CY/MM 或按月份字段查询，"
                    "也可先使用「核对 CY/MM 与月份字段」查看覆盖及金额差异。", None, False,
                    {"query_diagnostic": {"stage": "业务口径待确认", "retries": 0},
                     "result_status": result_status("NOT_RUN", reason="NEEDS_CONFIRMATION")})
        if not sql_matches_scope(sql, scope):
            return "生成的查询无法核实已确认的业务范围，已停止执行。", None, False, {
                "query_diagnostic": {"stage": "业务范围校验失败", "retries": 0},
                "result_status": result_status("NOT_RUN", reason="SCOPE_REJECTED"),
                "business_scope": scope,
            }
        sql, query_limited = complete_sql(sql) if full_table else (sql, False)
        exact_values = bool(re.search(r"精确匹配|严格匹配|区分大小写|匹配原值|case.sensitive|exact match",
                                      question, re.IGNORECASE))
        diagnostic = {"stage": "执行成功"}
        lineage = {}
        proof = None
        if scope and (scope.get("ratio") or scope.get("registered_ratio")):
            from src.derived_scope import attest_ratio, compiled_result, monthly_result, verified_direct_rows

            proof = attest_ratio(sql, sources, schema_info, scope)
            if proof is None:
                return ("无法核实派生指标各项输入是否采用同一统计范围，未发布数值。"
                        "可明确同一来源范围后重新查询。", None, False,
                        {"query_diagnostic": {"stage": "派生指标范围证据不足", "retries": 0},
                         "business_scope": scope, "result_status": result_status(
                             "NOT_RUN", reason="DERIVED_SCOPE_UNVERIFIED")})
            sql = proof.sql
            lineage = {"sql_parameters": list(proof.parameters), "derived_lineage": {
                "sql": sql, "parameters": list(proof.parameters), "inputs": proof.inputs,
                "period": scope["period"], "brand": scope.get("brand_binding"),
                "window": scope["window"], "source_revision": scope["revision"],
                "method": "shared_monthly_cohort" if proof.monthly else "shared_cohort" if proof.compiled else "same_select"}}

        def validate_repair(candidate):
            return ((not confirmed_task or confirmed_task_matches(candidate, confirmed_task))
                    and not amount_conflict(question, candidate, sources, schema_info)
                    and not month_scope_needs_confirmation(question, candidate, sources, schema_info)
                    and sql_matches_scope(candidate, scope))

        sql, rows, columns, truncated, repaired = run_query(
            conn, sql, sources, schema_info, exact_values=exact_values or proof is not None,
            diagnostics=diagnostic, validate=(lambda _: False) if proof else validate_repair,
            parameters=proof.parameters if proof else ())
        if proof and proof.monthly:
            lineage["derived_lineage"]["monthly_span"] = scope["monthly_span"]
            lineage["derived_lineage"]["cohort_rows_by_month"] = {row[0]: row[3] for row in rows}
            lineage["derived_lineage"]["cohort_integrity"] = all(row[-1] for row in rows) if rows else None
            if lineage["derived_lineage"]["cohort_integrity"] is False:
                return ("无法核实维表关联的唯一性或完整性，未发布月度指标。", sql, False, {
                    **lineage, "business_scope": scope,
                    "query_diagnostic": {"stage": "派生指标范围证据不足", "retries": 0},
                    "result_status": result_status("NOT_RUN", reason="DERIVED_SCOPE_UNVERIFIED")})
            rows = monthly_result(scope, rows)
            columns = ["month", "metric_numerator", "metric_denominator", "metric_value"]
            chart_spec = {"type": "line", "x": "month", "y": "metric_value"}
        elif proof and proof.compiled:
            lineage["derived_lineage"]["cohort_rows"] = rows[0][0]
            lineage["derived_lineage"]["cohort_integrity"] = rows[0][0] == rows[0][1] and bool(rows[0][2])
            rows = compiled_result(scope, rows)
            columns = ["attributed_revenue", "ad_spend", "return_ratio"]
        elif proof:
            columns, rows = verified_direct_rows(scope, columns, rows)
        diagnostic["stage"] = "执行成功" if rows else "无匹配记录"
        diagnostic["validation"] = "通过授权表和 SQLite 只读检查"
        ratio_valid = ratio_matches_scope(scope, columns, rows)
        if not ratio_valid:
            diagnostic.update(stage="公式校验失败", action="已隐藏无法对账的派生指标，保留范围已核验的输入。")
            operands = set(proof.inputs)
            ratio_column = "return_ratio" if scope["ratio"] else "metric_value"
            safe_indices = [i for i, name in enumerate(columns)
                            if name.casefold() in operands and sum(c.casefold() == name.casefold() for c in columns) == 1]
            columns = [columns[i] for i in safe_indices] + [ratio_column]
            rows = [tuple(row[i] for i in safe_indices) + (None,) for row in rows]
            chart_spec = None
        date_notice = (" 不能解析或有歧义的日期未纳入匹配，可用月份核对工具检查覆盖。"
                       if re.search(r"\bbusiness_(?:date|month)\s*\(", sql, re.I) else "")
        chart_payload = _build_chart_payload_or_none(chart_spec, columns, rows)
        table = {"columns": columns, "rows": [[display_cell(v) for v in row] for row in rows]}
        if not ratio_valid:
            chart_payload = {**lineage, "query_diagnostic": diagnostic, "business_scope": scope, "task_closed": True,
                             "query_table": table, "result_status": query_output_status(columns, rows),
                             "answer_evidence": {"kind": "structured_query_result", "columns": columns}}
            return (diagnostic["action"] + "\n\n" + factual_answer(columns, rows, truncated) + scope_notice(scope),
                    sql, truncated, chart_payload)
        if ratio_delivery_missing(scope, sql, columns, rows, truncated):
            action = "缺少已核验的整体投产比。以下只保留查询实际返回的分项，未用分项比率代替总比率。"
            diagnostic.update(stage="部分完成", action=action)
            outcome = query_output_status(columns, rows)
            outcome["metrics"].append({"metric": "overall_return_ratio", "available": False,
                                       "reason": "INSUFFICIENT_EVIDENCE"})
            return (action + "\n\n" + factual_answer(columns, rows, truncated) + scope_notice(scope), sql, truncated,
                    {**lineage, "query_diagnostic": diagnostic, "business_scope": scope, "task_closed": True,
                     "query_table": table, "result_status": outcome})
        partial_notice = ""
        if proof and rows:
            value = "return_ratio" if scope["ratio"] else "metric_value"
            names = [column.casefold() for column in columns]
            i = names.index(value)
            inputs = [names.index(operand) for operand in proof.inputs]
            if any(row[i] is None and any(row[j] is not None for j in inputs) for row in rows):
                partial_notice = "部分完成。部分统计范围的输入缺失或分母为零，仅保留可核验的值。\n\n"
                diagnostic.update(stage="部分完成", action=partial_notice.strip())
        if proof and proof.monthly and rows and [row[0] for row in rows] != scope["monthly_span"]:
            partial_notice = "部分完成。查询未能核实所请求的全部月份，仅保留可核验的月份。\n\n" + partial_notice
            diagnostic.update(stage="部分完成", action=partial_notice.strip())
        if retain_rows or full_table:
            outcome = query_output_status(columns, rows)
        if retain_rows:
            limited = query_limited or "行数限制" in sql_features(sql)
            chart = inferred_chart(columns, rows, question) or chart_payload
            if truncated or (limited and chart and chart["spec"]["type"] == "pie"):
                chart = None
            chart_payload = dict(chart or {})
            chart_payload.update(lineage)
            chart_payload["query_diagnostic"] = diagnostic
            chart_payload["result_status"] = outcome
            chart_payload["query_intent"] = query_intent_evidence(sql, schema_info, sources, confirmed_task)
            if scope:
                chart_payload["business_scope"] = scope
                chart_payload["task_closed"] = True
            chart_payload["query_snapshot"] = dict(
                table, source_ids=[s["data_source_id"] for s in sources],
                question=question, query_limited=limited, chart=chart)
            if confirmed_task and confirmed_task["month"] and not limited and reusable_month_scope(sql, confirmed_task["month"]):
                chart_payload["reusable_month"] = {
                    key: confirmed_task[key] for key in ("source_id", "table", "month", "revision")
                }
            if len(rows) == 1 and len(columns) == 1 and rows[0][0] is not None:
                chart_payload["query_metric"] = {"label": columns[0], "value": table["rows"][0][0]}
            elif len(rows) > 1:
                chart_payload["query_table"] = table
        if full_table:
            payload = dict(chart_payload or {})
            payload.update(lineage)
            payload["query_table"] = table
            payload["result_status"] = outcome
            answer = partial_notice + f"查询返回 {len(rows):,} 行。"
            if query_limited:
                answer += "查询语句包含分页或子查询行数限制，表格可能只覆盖部分结果。"
            if repaired:
                answer += "已根据授权字段或存储格式修正一次查询。"
            return answer + date_notice, sql, truncated, payload
        if not rows:
            chart_payload = {**(chart_payload or {}), **lineage} if lineage else chart_payload
            return ("按当前筛选条件查询未返回记录。请核对实体名称、日期格式或筛选条件。"
                    "原筛选范围已保留。" + date_notice, sql, False, chart_payload)
        if len(rows) == 1 and all(value is None for value in rows[0]):
            if lineage:
                chart_payload = {**(chart_payload or {}), **lineage, "result_status": query_output_status(columns, rows),
                                 "query_table": table}
            return "查询未返回可用数值。请核对筛选范围及源字段是否有值。" + date_notice, sql, False, chart_payload

        if retain_rows or any(sum(type(value) in (int, float) or value is None for value in row) > 1 for row in rows):
            payload = dict(chart_payload or {})
            payload.update(lineage)
            if retain_rows or len(rows) == 1:
                payload["query_table"] = table
            payload["answer_evidence"] = {"kind": "structured_query_result", "columns": columns}
            return (partial_notice + factual_answer(columns, rows, truncated) + scope_notice(scope) + date_notice,
                    sql, truncated, payload)

        result_text = "字段顺序：" + ", ".join(columns) + "\n" + "\n".join(str(r) for r in rows)
        if len(result_text) > 16000:
            result_text = result_text[:16000] + "\n（向模型提供的查询摘要达到字符上限）"
        if truncated:
            result_text += f"\n（结果超过 {MAX_RESULT_ROWS} 行，已截断）"

        model_stage = "查询结果说明失败"
        answer_response = _call_llm([
            {
                "role": "system",
                "content": "请根据查询结果简洁回答。摘要截断时说明范围。"
                           "只使用可证实的金额单位和倍率，未知时说明按源字段的存储单位展示。"
            },
            {
                "role": "user",
                "content": f"""
用户问题：
{question}

数据库查询结果：
{result_text}
"""
            },
        ])

        answer = answer_response.choices[0].message.content
        if not answer or not answer.strip():
            raise AgentResponseError("AI 未返回有效的回答")

        if repaired:
            answer += "\n\n已根据授权字段或存储格式修正一次查询。"

        return answer + date_notice, sql, truncated, chart_payload
    except (AgentResponseError, APIError) as error:
        error.query_stage = model_stage
        if model_stage == "查询结果说明失败":
            error.query_evidence = (sql, truncated, chart_payload, diagnostic)
        raise
    finally:
        conn.close()


def analyze_multi_source(question, sources, history=None):
    """旧接口，返回 (answer, sql, truncated)。"""
    answer, sql, truncated, _chart_payload = _analyze_multi_source_internal(
        question, sources, history
    )
    return answer, sql, truncated


def analyze_multi_source_with_chart(question, sources, history=None, *, retain_rows=False, confirmed_task=None,
                                    confirmed_scope=None):
    """新接口，返回 (answer, sql, truncated, chart_payload)。"""
    return _analyze_multi_source_internal(question, sources, history, retain_rows=retain_rows,
                                          confirmed_task=confirmed_task, confirmed_scope=confirmed_scope)


def analyze_sqlite_source(question, source, history=None):
    """单数据源分析的兼容接口，内部复用多数据源查询引擎。"""
    return analyze_multi_source(question, [source], history)
