"""Bind chat confirmations to a paused request and its authorized table."""
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re

from src.business_semantics import ALIASES, match_field
from src.query_engine import build_schema_info
from src.query_semantics import AMOUNT_CONCEPTS, semantic_columns

MONTH = re.compile(r"(?<!\d)(20\d{2}|19\d{2})\s*(?:[-/]|年)\s*(0?[1-9]|1[0-2])"
                   r"(?:月(?!\s*\d)|(?=[^\d月/-]|$))")
PAIR = re.compile(r"CY\s*[/+、与和]\s*MM", re.I)
FULL = re.compile(r"月份字段|月份列|年月字段|年月列|日期字段|日期列")
CURRENCY = {"人民币": "CNY", "美元": "USD", "港币": "HKD", "港元": "HKD", "欧元": "EUR",
            "日元": "JPY", "英镑": "GBP"}


def mentioned(text, label):
    return bool(re.search(rf"(?<![a-z0-9_]){re.escape(label)}(?![a-z0-9_])", text, re.I))


def named_fields(text, fields):
    hits = [(key, m.span()) for key, label in fields.items() for name in {key, label}
            for m in re.finditer(rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])", text, re.I)]
    return {key for key, span in hits if not any(
        key != other and outer[0] <= span[0] and span[1] <= outer[1] and outer != span
        for other, outer in hits)}


def amount_concept(question):
    matches = [concept for concept in AMOUNT_CONCEPTS
               if any(mentioned(question, label) for label in (concept, *ALIASES[concept]))]
    return matches[0] if len(matches) == 1 else None


def source_revision(sources, schema):
    revision = []
    for source, info in zip(sources, schema):
        stat = Path(info["db_path"]).stat()
        revision.append((source["data_source_id"], info["db_path"], stat.st_size, stat.st_mtime_ns,
                         source.get("file_hash"), info["tables"]))
    return sha256(json.dumps(revision, sort_keys=True).encode()).hexdigest()


def _month_fields(fields):
    def unique(labels):
        names = [f.actual_column for f in fields if f.normalized_column in labels]
        return names[0] if len(names) == 1 else None
    year = unique({"cy", "year", "年份"})
    number = unique({"mm", "month number", "月份编号"})
    full = unique({"月份", "年月", "month", "year month"}) or unique({"日期", "date"})
    return [year, number, full] if all((year, number, full)) else []


def _comparison_filter(question, source, table, fields, amount_fields):
    """Accept only an identifiable comparison scope, with one exact optional filter."""
    match = re.search(r"(?:筛选|其中|仅看)\s*([^=，。；]+?)\s*=\s*"
                      r"(?:'([^']+)'|“([^”]+)”|([^，。；\s]+))", question)
    filters = []
    if match:
        field = match[1].strip()
        names = {f.actual_column for f in fields}
        if field not in names:
            return None
        filters = [field, match[2] or match[3] or match[4]]
        question = question[:match.start()] + question[match.end():]
    question = MONTH.sub("", PAIR.sub("", question))
    for label in (source.get("name", ""), table, *sorted(amount_fields, key=lambda s: (-len(s), s)), *(f.original_column for f in fields
                   if f.normalized_column in {"cy", "mm", "月份", "年月", "日期"})):
        if label:
            question = re.sub(re.escape(label), "", question, flags=re.I)
    words = (
        r"请|帮我|核对|对比|比较|查看|计算|一下|这个|当前|全表|两种|各自|分别|之间|每种|实际|"
        r"口径|字段|列|匹配|记录|行数|条数|数量|共有|金额|花费|销售额|收入|汇总|合计|总额|"
        r"差异|差额|结果|显示|展示|生成|表格|和|与|按|的|在|及|为|以及|并|月份|年月|月|"
        r"工作簿|数据表|数据源|同一个|同一|用|中|看|统计|哪里|有什么|是否|一致"
    )
    remainder = re.sub(words + r"|[\s，。、：；？！,.:;!?（）()]", "", question)
    return filters if not remainder else None


def query_task(question, sources, *, compare=False, schema=None):
    """Determine blockers before a model request so a resumed task keeps its budget."""
    periods = {f"{m[1]}-{int(m[2]):02}" for m in MONTH.finditer(question)}
    concept = amount_concept(question)
    if not compare and not (periods or concept):
        return None
    schema = schema if schema is not None else build_schema_info(sources)
    choices = []
    for source, info in zip(sources, schema):
        for table, columns in info["tables"].items():
            fields = semantic_columns(source, table, columns)
            month_fields = _month_fields(fields)
            metric = concept or ("spend" if compare else None)
            match = match_field(metric, fields) if metric else None
            if (periods or compare) and month_fields or (not periods and match and len(match.candidates) > 1):
                choices.append((source, info, table, fields, month_fields, metric, match))
    named = [c for c in choices if mentioned(question, c[2]) or
             (c[1]["original_names"].get(c[2]) and mentioned(question, c[1]["original_names"][c[2]]))]
    choices = named or choices
    if len(choices) != 1:
        return {"error": "请明确要核对的一张授权表及目标年月，可使用月份核对表单指定范围。"} if compare else None
    source, info, table, fields, month_fields, metric, match = choices[0]
    if not compare and len(periods) > 1:
        return {"error": "当前有两种月份口径。请明确日期范围及采用 CY/MM 还是月份字段。"}
    amount_labels = {name for f in (match.candidates if match else ()) for name in (f.actual_column, f.original_column)}
    filters = _comparison_filter(question, source, table, fields, amount_labels) if compare else []
    if filters is None or (compare and len(periods) > 1):
        return {"error": "请用月份核对表单指定一个目标年月及共同筛选条件，确保两侧统计范围一致。"}
    profile = source.get("business_profiles", {}).get(table, {})
    candidates = {f.actual_column: f.original_column for f in match.candidates} if match else {}
    if compare and not candidates:
        return {"error": "没有找到可确认的金额列。请在月份核对表单中指定同一原金额列。"}
    approved = profile.get("amounts", {}).get(metric, {})
    if approved.get("column") not in {f.actual_column for f in fields}:
        approved = {}
    values = dict(approved)
    options = sorted(named_fields(question, candidates))
    if len(options) == 1 and options[0] != values.get("column"):
        values = {"column": options[0]}
    if not values.get("column") and len(candidates) == 1:
        values["column"] = next(iter(candidates))
    pair, full = bool(PAIR.search(question)), bool(FULL.search(question))
    representation = ("pair" if pair else "full") if pair != full else profile.get("month_basis")
    needs_amount = bool(metric and candidates and (compare or len(candidates) > 1))
    task = dict(kind="compare" if compare else "query", question=question,
                source_id=source["data_source_id"], alias=info["alias"], table=table,
                revision=source_revision(sources, schema), month=next(iter(periods), None),
                month_fields=month_fields, month_basis=representation, concept=metric,
                fields=candidates, values=values, needs_amount=needs_amount, filters=filters)
    return task


def missing(task):
    if task["kind"] == "compare":
        return [label for val, label in ((task["month"], "目标年月（YYYY-MM）"),
                                         (task["values"].get("column"), "对比使用的原金额列")) if not val]
    result = []
    if task["month"] and task["month_fields"] and task["month_basis"] not in {"pair", "full"}:
        result.append("月份口径（CY/MM 或月份字段）")
    if task["needs_amount"]:
        result.extend(label for key, label in (("column", "指标字段"), ("currency", "原始币种"),
                      ("multiplier", "倍率")) if key not in task["values"])
    return result


def apply_confirmation(task, text):
    """Parse explicit declarations only; retain verified values across partial replies."""
    if re.search(r"不确认|不同意|不是|不要|还是|或是|能否|是否|[?？]", text):
        return False
    old = json.dumps(task, sort_keys=True)
    values = task["values"]
    if task["kind"] != "compare" and task["month_fields"]:
        pair, full = bool(PAIR.search(text)), bool(FULL.search(text))
        if pair != full and (re.search(r"按|用|选择|确认|口径", text) or PAIR.fullmatch(text.strip())
                             or FULL.fullmatch(text.strip())):
            task["month_basis"] = "pair" if pair else "full"
    periods = {f"{m[1]}-{int(m[2]):02}" for m in MONTH.finditer(text)}
    if task["kind"] == "compare" and not task["month"] and len(periods) == 1:
        task["month"] = next(iter(periods))
    names = named_fields(text, task["fields"])
    if len(names) == 1 and (re.search(r"字段|列|按|用|确认|选择", text)
                            or any(text.strip() == n for n in (*task["fields"], *task["fields"].values()))):
        column = next(iter(names))
        if values.get("column") != column:
            if values.get("column"):
                values.clear()
            values["column"] = column
    if task["kind"] != "compare":
        currency = re.findall(r"(?:原始币种|原始货币|基准货币|币种|单位)\s*(?:改为|改成|为|是|[:：=])?\s*"
                              r"([A-Za-z]{3}\b|人民币|美元|港币|港元|欧元|日元|英镑)", text, re.I)
        if not currency and (re.search(r"确认|倍率", text) or re.fullmatch(r"[A-Z]{3}", text.strip())):
            currency = re.findall(r"\b(?:USD|CNY|HKD|EUR|JPY|GBP|CAD|AUD|SGD|TWD|KRW)\b", text, re.I | re.ASCII)
        codes = {CURRENCY.get(c, c.upper()) for c in currency}
        if len(codes) == 1 and re.fullmatch(r"[A-Z]{3}", next(iter(codes))):
            code = next(iter(codes))
            if values.get("currency") != code:
                values.pop("original_unit", None)
                values["currency"] = code
        scale = re.search(r"倍率\s*(?:改为|改成|为|是|[:：=])?\s*(\d+(?:\.\d+)?)(?![\d.\w])", text, re.ASCII)
        if scale and isfinite(float(scale[1])) and float(scale[1]) > 0:
            multiplier = float(scale[1])
            if values.get("multiplier") != multiplier:
                values.pop("original_unit", None)
                values["multiplier"] = multiplier
        original = re.search(r"原始(?:金额)?单位\s*(?:为|是|[:：=])?\s*([^，,。；;\s]+)", text)
        if original:
            values["original_unit"] = original[1]
    return old != json.dumps(task, sort_keys=True)


def confirmation_prompt(task):
    choices = "、".join(task["fields"])
    return "请确认" + "、".join(missing(task)) + "。" + (f" 可用指标字段为 {choices}。" if choices else "")


def profile_updates(task):
    amounts = {}
    values = dict(task["values"])
    if task["concept"] and {"column", "currency", "multiplier"} <= values.keys():
        values.setdefault("original_unit", values["currency"] if values["multiplier"] == 1
                          else f"原表每单位 = {values['multiplier']:g} {values['currency']}")
        amounts[task["concept"]] = values
    return amounts, task["month_basis"] if task["month_fields"] else None


def save_task_profile(cid, task):
    from src.chat_db import save_business_profile
    amounts, basis = profile_updates(task)
    updates = {"amounts": amounts} if amounts else {}
    if basis in {"pair", "full"}:
        updates["month_basis"] = basis
    if updates:
        save_business_profile(cid, task["source_id"], task["table"], updates, merge=True)


def task_prompt(task):
    """Give the planner the confirmed fields without replacing the original request."""
    basis = task["month_basis"]
    values = task["values"]
    scope = [f"已确认数据表为 {task['alias']}.{task['table']}。"]
    if basis in {"pair", "full"} and task["month_fields"] and task["month"]:
        year, number, full = task["month_fields"]
        clause = f"按 CY/MM 使用 business_month({year}, {number})" if basis == "pair" else f"按月份字段使用 business_month({full})"
        scope.append(f"{clause}，目标年月为 {task['month']}。")
    if values.get("column"):
        scope.append(f"指标字段已确认为 {values['column']}。")
    if values.get("currency") and values.get("multiplier"):
        scope.append(f"基准币种 {values['currency']}，同币种倍率 {values['multiplier']:g}。")
    return task["question"] + "\n" + " ".join(scope)


def comparison_response(task, sources):
    from src.month_comparison import compare_month
    result = compare_month(sources, task["alias"], task["table"], *task["month_fields"],
                           task["values"]["column"], task["month"], *task["filters"], include_sql=True)
    columns = ["口径", "匹配行数", "仅此口径匹配", "无法解析行数", "可汇总金额行数", "原单位金额"]
    rows = [[label, result["matched"][i], result["exclusive"][i], result["unparsed"][i],
             result["numeric_rows"][i], result["totals"][i]]
            for i, label in enumerate(("CY/MM", "月份字段"))]
    answer = (f"{task['month']} · {task['alias']}.{task['table']} · {task['values']['column']}。"
              f"共同范围 {result['scope_rows']:,} 行。")
    if result["difference"] is None:
        answer += " 至少一侧的可汇总金额不完整或无匹配数据，金额差待确认。"
    else:
        answer += f" 匹配行数差 {result['matched'][0] - result['matched'][1]:,}，"
        answer += f"原单位金额差 {result['difference']:,}（CY/MM 减月份字段）。"
    table = {"columns": columns, "rows": rows}
    return answer, result["sql"], False, {
        "sql_parameters": result["parameters"],
        "query_table": table,
        "query_snapshot": dict(table, source_ids=[task["source_id"]], question=task["question"]),
    }


def route_query_task(cid, question, intent, sources, messages, history):
    """Return a response for a recognized task or let the normal router proceed."""
    from src.monthly_query import compile_intent, execute_intent, inherited_intent, period_delta

    pending = None
    for message in reversed(messages):
        payload = message.get("chart_payload") or {}
        if payload.get("task_closed"):
            break
        if pending := payload.get("task_pending"):
            break
    if pending and pending.get("kind") == "product_analysis":
        pending = None
    if pending and re.fullmatch(r"(?:取消|放弃)(?:待确认|当前|上一次)?(?:分析|任务|查询)?[。！\s]*", question):
        return "已取消待确认任务。", None, False, {"task_closed": True}
    if intent in {"query", "audit"}:
        from src.operational_scope import run_contract
        operational_pending = pending if pending and pending.get("kind") == "operational_scope" else None
        if response := run_contract(question, sources, operational_pending):
            return response
    if pending and pending.get("kind") == "query_scope":
        from src.agent import analyze_multi_source_with_chart
        from src.query_scope import apply_scope_reply, confirmation_response
        if intent not in {"history_sql", "present", "report", "month_compare"}:
            if scope_reply := apply_scope_reply(pending, question):
                revised, previous = scope_reply
                return analyze_multi_source_with_chart(revised, sources, history, retain_rows=True,
                                                       confirmed_scope=previous)
            if re.match(r"^(?:我)?确认", question):
                return confirmation_response(pending)
        pending = None
    if intent == "query":
        for message in reversed(messages):
            prior_scope = (message.get("chart_payload") or {}).get("business_scope")
            if (message.get("sql") and prior_scope and prior_scope["base_question"] == question
                    and prior_scope["revision"] == source_revision(sources, build_schema_info(sources))):
                from src.agent import analyze_multi_source_with_chart
                return analyze_multi_source_with_chart(prior_scope["question"], sources, history,
                                                       retain_rows=True, confirmed_scope=prior_scope)
    reply = bool(pending and intent not in {"history_sql", "present", "report", "month_compare"}
                 and apply_confirmation(pending, question))
    if not reply and pending and re.match(r"(?:我)?确认(?:[：:,，\s]|$)", question):
        return confirmation_prompt(pending), None, False, {"task_pending": pending}
    profile_edit = (not reply and re.match(r"(?:我|请)?(?:以后|(?:确认)?(?:改用|改为|更新|调整))", question)
                    and re.search(r"口径|币种|倍率|字段|CY\s*/\s*MM", question, re.I)
                    and not re.search(r"查询|列出|显示|统计|计算|[?？]", question))
    if not reply and not profile_edit and intent not in {"query", "month_compare"}:
        return None
    delta = period_delta(question) if not reply and intent == "query" else None
    if not reply and not profile_edit and intent == "query" and not (delta or MONTH.search(question) or amount_concept(question)):
        return None
    schema = build_schema_info(sources)
    if delta or profile_edit:
        last = next((m for m in reversed(messages) if m.get("sql")), None)
        saved = (last.get("chart_payload") or {}).get("query_intent") if last else None
        if not saved or saved.get("version") != 1:
            if profile_edit:
                return None
            return "上一条查询没有可继承的年月口径，请补充年份及指标。", None, False, None
        scope = inherited_intent(saved, delta or {}, sources, schema)
        if scope is None:
            return "上一条查询的数据源授权或版本已变化，请重新指定范围。", None, False, None
        if profile_edit:
            source, info = next((s, i) for s, i in zip(sources, schema) if s["data_source_id"] == scope["source_id"])
            fields = semantic_columns(source, scope["table"], info["tables"][scope["table"]])
            task = dict(kind="profile", source_id=scope["source_id"], table=scope["table"],
                        concept=scope["metric"], month=None, month_fields=scope["month_fields"],
                        month_basis=scope["month_basis"], needs_amount=True,
                        values={"column": scope["metric_column"], "multiplier": scope["multiplier"]},
                        fields={c.actual_column: c.original_column for c in match_field(scope["metric"], fields).candidates},
                        revision=source_revision(sources, schema))
            if scope["currency"]:
                task["values"]["currency"] = scope["currency"]
            if not apply_confirmation(task, question):
                return None
            if missing(task):
                return confirmation_prompt(task), None, False, {"task_pending": task}
            save_task_profile(cid, task)
            return "已更新已确认口径，后续查询会使用新值。", None, False, {"task_closed": True}
        return execute_intent(scope, sources, question)
    if reply:
        if pending["revision"] != source_revision(sources, schema):
            return "授权数据源或缓存已变化，请重新提交原任务。", None, False, {"task_closed": True}
        task = pending
    else:
        task = query_task(question, sources, compare=intent == "month_compare", schema=schema)
        if task and task.get("kind") == "compare" and not task["month"] and not task["filters"]:
            prior = next((m for m in reversed(messages) if m.get("sql")), None)
            scope = (prior.get("chart_payload") or {}).get("reusable_month") if prior else None
            if scope and all(task[key] == scope[key] for key in ("source_id", "table", "revision")):
                task["month"] = scope["month"]
    if not task:
        return None
    if "error" in task:
        return task["error"], None, False, None
    if not reply and re.search(r"确认|原始币种|倍率", question):
        apply_confirmation(task, question)
    if missing(task):
        return confirmation_prompt(task), None, False, {"task_pending": task}
    if task["kind"] == "profile":
        save_task_profile(cid, task)
        return "已更新已确认口径，后续查询会使用新值。", None, False, {"task_closed": True}
    if task["kind"] == "compare":
        answer, sql, truncated, payload = comparison_response(task, sources)
    else:
        if reply or re.search(r"确认|原始币种|倍率", question):
            save_task_profile(cid, task)
        confirmed_intent = compile_intent(task, sources, schema)
        if confirmed_intent:
            answer, sql, truncated, payload = execute_intent(confirmed_intent, sources, task["question"])
            if task["month"] and not task["filters"] and not confirmed_intent["filters"] and not truncated:
                payload["reusable_month"] = {key: task[key] for key in ("source_id", "table", "month", "revision")}
        else:
            from src.agent import analyze_multi_source_with_chart
            answer, sql, truncated, payload = analyze_multi_source_with_chart(
                task_prompt(task), sources, history, retain_rows=True, confirmed_task=task,
            )
    if reply:
        return ("已采用确认口径继续。" + answer, sql, truncated,
                {**(payload or {}), "task_closed": True})
    return answer, sql, truncated, payload
