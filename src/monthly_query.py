"""Executable intents for schema-bound monthly monetary aggregates."""
from contextlib import closing
import re
from time import monotonic

from src.business_semantics import ALIASES, match_field
from src.query_engine import (build_multi_source_connection, execute_read_query_with_columns,
                              quote_identifier)
from src.query_presentation import display_cell, inferred_chart
from src.query_reliability import QUERY_SECONDS
from src.query_semantics import CATEGORY_CONCEPTS, semantic_columns
from src.result_status import metric_status, result_status

_COUNTS = dict(zip("一二三四五六七八九十", range(1, 11)))
_COUNTS.update({"两": 2, "十一": 11, "十二": 12})
_CONCEPT_LABELS = {"spend": "花费", "sales_amount": "销售额", "revenue": "收入"}


def count_value(text):
    if text.isascii() and text.isdecimal():
        return int(text)
    if text in _COUNTS:
        return _COUNTS[text]
    if text.count("十") == 1:
        tens, ones = text.split("十")
        return 10 * (_COUNTS.get(tens, 0) if tens else 1) + _COUNTS.get(ones, 0)
    return 0


def period_delta(question):
    """Parse replies that change only the time period."""
    match = re.fullmatch(
        r"\s*(?:那(?:么)?|改(?:成|为|看)|换(?:成|到|看)|再看|看看|请看|对比下)?\s*"
        r"(?:(19\d{2}|20\d{2})\s*年\s*)?"
        r"(?:(1[0-2]|0?[1-9]|十一|十二|[一二两三四五六七八九十])\s*月(?:份)?)?"
        r"\s*(?:呢|是怎样的|怎么样|的呢)?[？?。！!\s]*", question,
    )
    if match and (match[1] or match[2]):
        return {k: v for k, v in (("year", int(match[1]) if match[1] else None),
                                 ("month", count_value(match[2]) if match[2] else None)) if v}
    return None


def compile_intent(task, sources, schema):
    """Generate a typed intent only when every request fragment is accounted for."""
    from src.query_confirmation import FULL, MONTH, PAIR, named_fields, source_revision

    if not (task["month"] and task["concept"] and task["values"].get("column")
            and task["month_basis"] in {"pair", "full"}):
        return None
    source, info = next((s, i) for s, i in zip(sources, schema) if s["data_source_id"] == task["source_id"])
    fields = semantic_columns(source, task["table"], info["tables"][task["table"]])
    field_labels = {f.actual_column: f.original_column for f in fields}
    text = task["question"]
    filters = []
    for match in reversed(list(re.finditer(
            r"(?:其中|筛选|仅看|且)\s*([^=，。；]+?)\s*=\s*(?:'([^']+)'|“([^”]+)”|([^，。；\s]+))", text))):
        keys = named_fields(match[1].strip(), field_labels)
        if len(keys) != 1:
            return None
        column, = keys
        if match[1].strip().casefold() not in {column.casefold(), field_labels[column].casefold()}:
            return None
        filters.insert(0, {"column": column, "operator": "=", "value": match[2] or match[3] or match[4]})
        text = text[:match.start()] + text[match.end():]
    text = FULL.sub("", PAIR.sub("", MONTH.sub("", text)))
    matches = []
    for concept in CATEGORY_CONCEPTS:
        result = match_field(concept, fields)
        if result.actual_column is None:
            continue
        for label in {concept, *ALIASES[concept], result.actual_column, result.original_column}:
            for match in re.finditer(rf"(?:各个?|每个|按|分)\s*{re.escape(label)}(?![a-z0-9_])", text, re.I):
                matches.append((match.start(), match.end(), result.actual_column))
    dimensions = []
    if matches:
        start, end, column = max(matches, key=lambda hit: hit[1] - hit[0])
        text = text[:start] + text[end:]
        dimensions = [column]
    for word in sorted({task["concept"], *ALIASES[task["concept"]],
                        task["values"]["column"], field_labels.get(task["values"]["column"], ""),
                        source.get("name", ""), task["table"], f'{task["alias"]}.{task["table"]}'},
                       key=len, reverse=True):
        if word:
            text = re.sub(re.escape(word), "", text, flags=re.I)
    filler = (r"请问|帮我|查询|查看|统计|计算|分别|是多少|多少|排名|排行|排序|展示|显示|列出|完整|"
              r"结果|汇总|合计|总额|各自|广告|投放|口径|工作簿|数据源|数据表|从高到低|降序|"
              r"的|是|在|按|为|并|用|以|从|中|请|[\s，。！？、：,!?]")
    if re.sub(filler, "", text):
        return None
    year, month = map(int, task["month"].split("-"))
    values = task["values"]
    return {"version": 1, "source_id": task["source_id"], "table": task["table"],
            "source_revision": source_revision([source], [info]),
            "metric": task["concept"], "metric_column": values["column"], "dimensions": dimensions,
            "year": year, "month": month, "filters": filters, "month_basis": task["month_basis"],
            "month_fields": task["month_fields"], "currency": values.get("currency"),
            "multiplier": values.get("multiplier", 1)}


def inherited_intent(saved, change, sources, schema):
    from src.query_confirmation import source_revision
    match = next(((s, i) for s, i in zip(sources, schema) if s["data_source_id"] == saved["source_id"]
                  and saved["table"] in i["tables"]), None)
    if not match or source_revision([match[0]], [match[1]]) != saved["source_revision"]:
        return None
    scope = {**saved, **change}
    profile = match[0].get("business_profiles", {}).get(saved["table"], {})
    if basis := profile.get("month_basis"):
        scope["month_basis"] = basis
    if approved := profile.get("amounts", {}).get(saved["metric"]):
        scope.update(metric_column=approved["column"], currency=approved["currency"],
                     multiplier=approved["multiplier"])
    return scope


def execute_intent(intent, sources, question):
    """Run the validated intent through the application's readonly query engine."""
    conn, schema = build_multi_source_connection(sources, value_semantics=True)
    with closing(conn):
        info = next((i for s, i in zip(sources, schema) if s["data_source_id"] == intent["source_id"]), None)
        if not info or intent["table"] not in info["tables"]:
            return "原查询数据表已不在当前授权范围，请重新选择数据源。", None, False, {
                "result_status": result_status("NOT_RUN", reason="QUERY_REJECTED"),
            }
        required = {intent["metric_column"], *intent["dimensions"], *(v["column"] for v in intent["filters"])}
        basis = intent["month_basis"]
        year_col, mm_col, month_col = intent["month_fields"]
        date_cols = [year_col, mm_col] if basis == "pair" else [month_col]
        required.update(date_cols)
        if not required <= dict(info["tables"][intent["table"]]).keys():
            return "原查询字段已变化，请重新指定口径。", None, False, {
                "result_status": result_status("NOT_RUN", reason="MISSING_REQUIRED_FIELD",
                                               metrics=[metric_status(intent["metric"], "MISSING_REQUIRED_FIELD")]),
            }
        columns = list(map(quote_identifier, intent["dimensions"]))
        amount = quote_identifier(intent["metric_column"])
        month_expr = "business_month(" + ", ".join(map(quote_identifier, date_cols)) + ")"
        period = f'{intent["year"]:04}-{intent["month"]:02}'
        title = _CONCEPT_LABELS[intent["metric"]] + f' ({intent["currency"] or "原单位"})'
        number = f"CASE WHEN typeof({amount}) IN ('integer','real') THEN 1.0 * {amount} END"
        measure = f"CASE WHEN count({number}) = count(*) THEN sum({number}) * ? END"
        relation = f'{quote_identifier(info["alias"])}.{quote_identifier(intent["table"])}'
        conditions = [f"{month_expr} = ?", *(f'{quote_identifier(f["column"])} = ?' for f in intent["filters"])]
        sql = f'SELECT {", ".join([*columns, measure + " AS " + quote_identifier(title), "count(*)"])} FROM {relation}'
        sql += " WHERE " + " AND ".join(conditions)
        if columns:
            sql += " GROUP BY " + ", ".join(columns) + f" ORDER BY {len(columns) + 1} DESC, " + ", ".join(columns)
        params = (intent["multiplier"], period, *(f["value"] for f in intent["filters"]))
        deadline = monotonic() + QUERY_SECONDS
        conn.set_progress_handler(lambda: monotonic() >= deadline, 2000)
        rows, names, truncated = execute_read_query_with_columns(conn, sql, params)

    matched_rows = sum(row[-1] for row in rows)
    if not matched_rows:
        reason = "NO_MATCHING_RECORDS"
    else:
        reason = None if any(row[-2] is not None for row in rows) else "INCOMPLETE_NUMERIC_DATA"
    outcome = result_status("SUCCEEDED", matched_rows, metrics=[metric_status(intent["metric"], reason)],
                            basis="RETURNED_GROUP_SOURCE_ROWS" if truncated else "SOURCE_ROWS")
    names = names[:-1]
    rows = [[display_cell(value) for value in row[:-1]] for row in rows]
    chart = None if truncated else inferred_chart(names, rows, question)
    if not chart and columns and len(rows) > 20:
        chart = inferred_chart(names, rows[:20], question)
        if chart:
            chart["spec"]["title"] = f"{title}前 20 项"
    table = {"columns": names, "rows": rows}
    payload = {**(chart or {}), "query_intent": intent, "query_table": table,
               "result_status": outcome,
               "sql_parameters": list(params),
               "query_snapshot": dict(table, source_ids=[intent["source_id"]], question=question,
                                      chart=chart, ranked=bool(columns))}
    if not columns and rows and rows[0][0] is not None:
        payload["query_metric"] = {"label": title, "value": rows[0][0]}
    label = "CY/MM" if basis == "pair" else "月份字段"
    count = len(rows) if columns else int(bool(rows and rows[0][0] is not None))
    answer = f"{period} 按 {label} 口径查询，返回 {count:,} 项。指标字段为 {intent['metric_column']}，倍率 {intent['multiplier']:g}。"
    if not matched_rows:
        answer += " 当前筛选无匹配记录。"
    elif any(row[-1] is None for row in rows):
        answer += " 金额字段有空值或非数值的汇总项显示为空。"
    if chart and chart["spec"].get("title"):
        answer += " 图表展示排序前 20 项，表格保留可用的查询结果。"
    return answer, sql, truncated, payload
