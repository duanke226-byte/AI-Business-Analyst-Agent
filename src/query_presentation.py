"""Presentation inferred from actual query rows, with no data transformations."""
import re
from math import isfinite

from src.charting import build_chart_payload, validate_chart_spec
from src.query_semantics import business_date


def display_cell(value):
    if isinstance(value, bytes):
        return "0x" + value.hex()
    if isinstance(value, float) and not isfinite(value):
        return str(value)
    return value


def factual_answer(columns, rows, truncated):
    """Render source values with their positions. A missing value stays missing."""
    def label(value):
        return str(display_cell(value)).replace("`", "'").replace("\n", " ").replace("\r", " ")[:160]

    summary = f"按授权数据计算，返回 {len(rows):,} 行。"
    if truncated:
        summary += "结果已截断。"
    if len(rows) > 6 or len(columns) > 10:
        return summary + " 请按结果表中的字段和值查看。"
    facts = []
    for row in rows:
        facts.append(" · ".join(f"`{label(column)}` = " + (
            "无可用值" if value is None else f"`{label(value)}`")
            for column, value in zip(columns, row, strict=True)))
    return summary + "\n\n" + "\n".join(f"- {item}" for item in facts)


def _numeric(value):
    return type(value) in (int, float) and isfinite(value)


def inferred_chart(columns, rows, question):
    if len(rows) < 2 or len(columns) != 2 or columns[0] == columns[1]:
        return None
    x, y = zip(*rows)
    if not all(isinstance(v, (str, int)) for v in x) or len(set(x)) != len(x):
        return None
    if not all(_numeric(v) for v in y):
        return None
    time_axis = (all(business_date(v) for v in x)
                 or all(re.fullmatch(r"\d{4}[-/](?:0?[1-9]|1[0-2])", str(v)) for v in x)
                 or bool(re.search(r"月份|年度|年份|^month$|^year$|^cy$|季度", columns[0], re.I)))
    share = bool(re.search(r"占比|份额|构成|share|proportion", question + " " + columns[1], re.I))
    whole = abs(sum(y) - 1) <= .01 or abs(sum(y) - 100) <= 1
    if time_axis:
        chart_type = "line"
    elif share and whole and min(y) >= 0:
        chart_type = "pie"
    elif all(isinstance(v, str) for v in x):
        chart_type = "bar"
    else:
        return None
    spec = {"type": chart_type, "x": columns[0], "y": columns[1]}
    valid, _ = validate_chart_spec(spec, columns, rows)
    return build_chart_payload(spec, columns, rows) if valid else None


def rank_limit(question):
    match = re.fullmatch(
        r"\s*(?:请|帮我)?\s*(?:只|仅)?\s*(?:展示|显示|列出|保留|看|取)?\s*"
        r"(?:前\s*([0-9]{1,4}|[一二两三四五六七八九十]{1,3})\s*(?:名|项|条)?|top\s*([0-9]{1,4}))"
        r"\s*(?:吧)?[。！!?？\s]*", question, re.I,
    )
    if not match:
        return None
    from src.monthly_query import count_value
    count = count_value(match[1] or match[2])
    return count if count > 0 else None


def followup_presentation(messages, sources, question, planner_run=None):
    prior = next((m for m in reversed(messages) if m.get("sql")), None)
    if prior and planner_run and (planner_run.get("submitted_at") or "") > prior["created_at"]:
        return "最近一轮是 Planner 分析。可查看该轮工具证据，请明确要展示的查询结果。", False, None
    snapshot = (prior.get("chart_payload") or {}).get("query_snapshot") if prior else None
    if not snapshot:
        return "上一轮没有保存可复用的查询结果。请明确要展示哪项查询。", False, None
    if not set(snapshot["source_ids"]) <= {s["data_source_id"] for s in sources}:
        return "上一轮使用的数据源已解除关联。请重新关联后再展示结果。", False, None
    table = {key: snapshot[key] for key in ("columns", "rows")}
    limit = rank_limit(question)
    if limit is not None:
        if not snapshot.get("ranked"):
            rows = table["rows"]
            descending = len(table["columns"]) == 2 and bool(rows) and all(_numeric(r[1]) for r in rows)
            if not descending or prior["truncated"] or any(a[1] < b[1] for a, b in zip(rows, rows[1:])):
                return "请先明确排名指标及顺序，再从查询结果中选取前几项。", False, None
        table["rows"] = table["rows"][:limit]
        note = f"显示已执行查询排序后的前 {len(table['rows'])} 项。"
        if limit > len(table["rows"]) and (prior["truncated"] or snapshot.get("query_limited")):
            note += " 原查询范围有限，其余名次未验证。"
        return note, prior["truncated"] and limit > len(table["rows"]), {
            "query_table": table, "query_view": {"query_message_id": prior["message_id"], "limit": limit},
        }
    if re.search(r"画|绘图|图表", question):
        view = next(((m.get("chart_payload") or {}).get("query_view")
                     for m in reversed(messages) if m.get("message_id", 0) > prior["message_id"]
                     and (m.get("chart_payload") or {}).get("query_view")), None)
        narrowed = view and view["query_message_id"] == prior["message_id"]
        if narrowed:
            table["rows"] = table["rows"][:view["limit"]]
        chart = (None if narrowed else snapshot.get("chart")) or inferred_chart(
            table["columns"], table["rows"], snapshot["question"])
        if (not chart or (prior["truncated"] and not narrowed)
                or ((narrowed or snapshot.get("query_limited")) and chart["spec"]["type"] == "pie")):
            return "已复用上一轮结果。当前结果的字段或范围不足以生成可靠图表，先显示原结果表。", prior["truncated"], {"query_table": table}
        return ("图表使用已选的排名范围。" if narrowed else "图表使用上一轮保存的查询结果。"), False, chart
    notice = "已复用上一轮保存的查询结果。"
    if snapshot.get("query_limited"):
        notice += "上一轮 SQL 包含行数限制，表格只覆盖当时查询到的范围。"
    return notice, prior["truncated"], {"query_table": table}
