"""Build and execute verified product investment scopes against source values."""
from contextlib import closing
from math import fsum, isclose, isfinite
import re
from time import monotonic

from src.business_semantics import match_field, normalize_column
from src.exceptions import ProductScopeError, QueryExecutionError, QueryRejectedError
from src.product_names import product_profile, product_tables, relation
from src.query_confirmation import _month_fields, source_revision
from src.query_engine import build_multi_source_connection, quote_identifier, read_query_cursor
from src.query_presentation import display_cell, inferred_chart
from src.query_reliability import QUERY_SECONDS, query_diagnostic
from src.result_status import metric_status, result_status


_FORMAT_MEANINGS = {
    "format": "源表声明的广告形式",
    "媒体点位": "媒体内的具体投放位置",
    "媒体点位类型": "点位的类型分类",
    "媒体点位子类": "点位类型下的细分分类",
    "落地页形式": "点击后到达页面的形式",
    "广告形式": "广告素材或展现形式",
    "广告格式": "广告素材或展现形式",
    "placement": "媒体内的具体投放位置",
    "placement type": "点位的类型分类",
    "placement subtype": "点位类型下的细分分类",
    "landing page format": "点击后到达页面的形式",
    "ad format": "广告素材或展现形式",
}


def set_deadline(conn):
    deadline = monotonic() + QUERY_SECONDS
    conn.set_progress_handler(lambda: monotonic() >= deadline, 2000)


def scope_metadata(conn, source, info, table, keys, fields, concept):
    month_fields = _month_fields(fields)
    if not month_fields:
        by_name = {field.normalized_column: field.actual_column for field in fields}
        month_fields = [by_name.get("cy") or by_name.get("year") or by_name.get("年份"),
                        by_name.get("mm") or by_name.get("month number") or by_name.get("月份编号"),
                        by_name.get("月份") or by_name.get("年月") or by_name.get("日期") or by_name.get("date")]
    fiscal = [f.actual_column for f in fields if f.normalized_column in {"fy", "财年", "fiscal year"}]
    profile = source.get("business_profiles", {}).get(table, {})
    amount = match_field(concept, fields)
    amounts = {f.actual_column: f.original_column for f in amount.candidates}
    approved = profile.get("amounts", {}).get(concept, {})
    columns = {f.actual_column: f.original_column for f in fields}
    if approved.get("column") in columns:
        amounts[approved["column"]] = columns[approved["column"]]
    if approved.get("column") not in amounts:
        approved = {}
    equivalent = None
    if len(amounts) == 2:
        base = [f for f, v in amounts.items() if normalize_column(v) == "spd"]
        thousands = [f for f, v in amounts.items() if normalize_column(v) == "spd'000"]
        if base and thousands:
            a, b = map(quote_identifier, (base[0], thousands[0]))
            total, matching = conn.execute(
                f"SELECT count(*), count(CASE WHEN typeof({a}) IN ('real','integer') "
                f"AND typeof({b}) IN ('real','integer') AND abs({a} - {b} * 1000) <= 0.0001 THEN 1 END) "
                f"FROM {relation(info, table)} WHERE {a} IS NOT NULL OR {b} IS NOT NULL"
            ).fetchone()
            if total > 0 and total == matching:
                equivalent = [base[0], thousands[0]]
    column = approved.get("column")
    format_details = {f.actual_column: {"label": f.original_column, "meaning": _FORMAT_MEANINGS[f.normalized_column]}
                      for f in fields if f.normalized_column in _FORMAT_MEANINGS}
    formats = list(format_details)
    declared_formats = [f.actual_column for f in fields if f.normalized_column == "format"]
    format_field = declared_formats[0] if len(declared_formats) == 1 else None
    revision = source_revision([source], [info])
    saved = product_profile(source, table, revision)
    saved_format = saved.get("product_format")
    if approved.get("column") is None:
        saved_amount = saved.get("product_amounts", {}).get(concept)
        column = (saved_amount if saved_amount in amounts else None) or (equivalent[0] if equivalent else amount.actual_column)
    basis = profile.get("month_basis")
    if not all(month_fields[:2]):
        basis = "full" if month_fields[2] else None
    elif not month_fields[2]:
        basis = "pair"
    elif basis not in {"pair", "full"}:
        # CY is explicitly the calendar-year dimension; a saved source declaration takes precedence.
        basis = "pair"
    dimensions = {c: match_field(c, fields).actual_column for c in ("media_type", "media")}
    return {"source_id": source["data_source_id"], "table": table, "source_name": info["name"], "metric": concept,
            "revision": revision, "columns": columns, "keys": keys,
            "month_fields": month_fields, "fiscal": fiscal[0] if len(fiscal) == 1 else None,
            "basis": basis, "amounts": amounts, "amount": column, "approved": approved,
            "equivalent": equivalent, "formats": formats, "format": format_field, "dimensions": dimensions,
            "format_details": format_details, "saved_periods": saved.get("product_periods", {}),
            "saved_format": saved_format if saved_format in formats else None}


def month_sql(scope, basis, prefix=""):
    year, number, full = scope["month_fields"]
    columns = (year, number) if basis == "pair" else (full,)
    if not all(columns):
        raise ProductScopeError("当前表没有可采用的年月字段。")
    return "business_month(" + ", ".join(prefix + quote_identifier(c) for c in columns) + ")"


def requested_months(period):
    if period is None or period["kind"] == "fy":
        return []
    start, end = period["start"], period["end"]
    if any(not re.fullmatch(r"(?:19|20)\d{2}-(?:0[1-9]|1[0-2])", v) for v in (start, end)):
        raise ProductScopeError("期间请使用 YYYY-MM。")
    y, m = map(int, start.split("-"))
    last_y, last_m = map(int, end.split("-"))
    months = (last_y - y) * 12 + last_m - m + 1
    if not 1 <= months <= 120:
        raise ProductScopeError("开始年月应早于或等于结束年月，范围最多 120 个月。")
    return [f"{y + (m - 1 + i) // 12:04}-{(m - 1 + i) % 12 + 1:02}" for i in range(months)]


def period_condition(scope, period, basis, prefix=""):
    if period["kind"] == "fy":
        if not scope["fiscal"]:
            raise ProductScopeError("当前表没有财年字段。")
        year = period["year"]
        fy = prefix + quote_identifier(scope["fiscal"])
        return f"lower(trim(cast({fy} AS TEXT))) IN (?, ?, ?, ?)", [str(year), f"{year}.0", f"fy{year}", f"fy{year % 100:02}"]
    requested_months(period)
    return month_sql(scope, basis, prefix) + " BETWEEN ? AND ?", [period["start"], period["end"]]


def coverage(conn, info, scope, period, basis):
    if not basis or (period["kind"] == "fy" and not scope["fiscal"]):
        return {"months": [], "records": 0, "available": False}
    predicate, params = period_condition(scope, period, basis)
    rows = conn.execute(f"SELECT {month_sql(scope, basis)}, count(*) FROM {relation(info, scope['table'])} "
                        f"WHERE {predicate} GROUP BY 1 ORDER BY 1", params).fetchall()
    months = [m for m, _ in rows if m]
    return {"months": months, "records": sum(n for _, n in rows), "available": True,
            "partial": (bool(months) and len(months) < 12 if period["kind"] == "fy"
                        else bool(months) and months != requested_months(period))}


def selected_pairs(group):
    return sorted({tuple(pair) for i in group["selected"] for pair in group["candidates"][i]["pairs"]})


def execute(task, sources):
    scope = task["scope"]
    conn, schema = build_multi_source_connection(sources, value_semantics=True)
    with closing(conn):
        set_deadline(conn)
        current = next(((s, info) for s, info, table, *_ in product_tables(sources, schema)
                        if (s["data_source_id"], table) == (scope["source_id"], scope["table"])), None)
        if not current or source_revision([current[0]], [current[1]]) != scope["revision"]:
            raise ProductScopeError("源表或授权已变化，请重新查询。")
        _, info = current
        pairs = [(i, brand, product) for i, group in enumerate(task["groups"])
                 for brand, product in selected_pairs(group)]
        if not pairs or len(pairs) > 100 or len({(b, p) for _, b, p in pairs}) != len(pairs):
            raise ProductScopeError("请选择有效且互不重叠的标准产品。")
        value = task["amount"]
        amount = "t." + quote_identifier(value)
        brand = "t." + quote_identifier(scope["keys"]["brand"])
        product = "t." + quote_identifier(scope["keys"]["product"])
        chosen = [scope["dimensions"].get(d) if d != "format" else task["format"] for d in task["dimensions"]]
        if any(c not in scope["columns"] for c in [value, *chosen]):
            raise ProductScopeError("已确认的金额或分组字段不再可用，请重新选择。")
        dims = [f"CASE WHEN trim(cast(t.{quote_identifier(c)} AS TEXT)) <> '' "
                f"THEN t.{quote_identifier(c)} END" for c in chosen]
        month = month_sql(scope, task["basis"], "t.")
        predicate, period_params = period_condition(scope, task["period"], task["basis"], "t.")
        approved = scope["approved"] if scope["approved"].get("column") == value else {}
        multiplier = approved.get("multiplier", 1000 if scope["equivalent"] and value == scope["equivalent"][1] else 1)
        if task.get("raw_amount"):
            multiplier = 1
        currency = approved.get("currency")
        nickname = scope["keys"]["product_nickname"]
        empty = f"NULLIF(trim(t.{quote_identifier(nickname)}), '') IS NULL" if nickname else "0"
        numeric = f"typeof({amount}) IN ('integer','real')"
        marks = ", ".join("(?, ?, ?)" for _ in pairs)
        cte = f"WITH chosen(id, brand, product) AS (VALUES {marks}) "
        source_relation = relation(info, scope["table"])
        amount_sql = (f"CASE WHEN count(CASE WHEN {numeric} THEN 1 END) = count(*) "
                      f"THEN sum(1.0 * {amount}) * ? END")
        sql = (cte +
               f"SELECT {', '.join(['c.id', *dims, month])}, count(*), "
               f"sum(CASE WHEN {empty} THEN 1 ELSE 0 END), "
               f"{amount_sql} FROM {source_relation} AS t JOIN chosen AS c "
               f"ON {brand} COLLATE BINARY = c.brand AND {product} COLLATE BINARY = c.product "
               f"WHERE {predicate} GROUP BY " + ", ".join(str(i) for i in range(1, len(dims) + 3)))
        # A semijoin yields one total per physical Brand/Product pair without multiplying source rows.
        total_sql = (cte + f"SELECT {brand}, {product}, count(*), {amount_sql} FROM {source_relation} AS t "
                     f"WHERE {predicate} AND ({brand} COLLATE BINARY, {product} COLLATE BINARY) "
                     "IN (SELECT brand, product FROM chosen) "
                     f"GROUP BY {brand} COLLATE BINARY, {product} COLLATE BINARY")
        params = [v for row in pairs for v in row] + [multiplier, *period_params]
        attempted = sql
        try:
            with read_query_cursor(conn, sql, params) as cursor:
                # Only internal monthly buckets can exceed the user-facing result cap.
                rows = cursor.fetchmany(12_001)
            if len(rows) > 12_000:
                raise ProductScopeError("组合超过计算预算，请缩小期间或减少分组。")
            attempted = total_sql
            with read_query_cursor(conn, total_sql, params) as cursor:
                independent = cursor.fetchmany(len(pairs) + 1)
        except (QueryExecutionError, QueryRejectedError) as error:
            error.diagnostic = query_diagnostic(error)
            if isinstance(error, QueryExecutionError):
                error.failed_query = {"sql": attempted, "parameters": params}
            raise
    pair_groups = {(brand, product): i for i, brand, product in pairs}
    checks = [(pair_groups[(brand, product)], count, amount) for brand, product, count, amount in independent]
    return format_result(task, rows, sql, params, chosen, multiplier, currency, checks, total_sql)


def format_result(task, rows, sql, params, dimensions, multiplier, currency, checks, total_sql):
    from collections import defaultdict
    from src.query_engine import MAX_RESULT_ROWS

    scope = task["scope"]
    labels = [" / ".join(p for _, p in selected_pairs(g)) for g in task["groups"]]
    if len(labels) != len(set(labels)):
        labels = [g["original"] for g in task["groups"]]
    accum = defaultdict(list)
    covered = set()
    counts = [0] * len(labels)
    blanks = [0] * len(labels)
    blank_dimensions = dict.fromkeys(dimensions, 0)
    for idx, *rest in rows:
        combination = tuple(rest[:len(dimensions)])
        month, records, empty, amount = rest[len(dimensions):]
        if month:
            covered.add(month)
        counts[idx] += records
        blanks[idx] += empty
        for field, value in zip(dimensions, combination):
            if value is None:
                blank_dimensions[field] += records
        accum[combination, idx].append(amount)

    def total(values):
        return fsum(values) if values and all(v is not None and isfinite(v) for v in values) else None

    totals = [total([v for (_, j), values in accum.items() if j == i for v in values])
              for i in range(len(labels))]
    combinations = sorted({k for k, _ in accum}, key=lambda k: tuple("" if v is None else str(v) for v in k))
    basis = task.get("share")
    data = []
    for k in combinations:
        amounts = [total(accum[k, i]) if (k, i) in accum else None for i in range(len(labels))]
        full_amounts = [value if (k, i) in accum else 0.0 for i, value in enumerate(amounts)]
        combo_total = total(full_amounts)
        row = [display_cell(v) if v is not None else "（未填写）" for v in k]
        for i, value in enumerate(amounts):
            row.append(value)
            if basis:
                denom = totals[i] if basis == "own" else combo_total
                numerator = value
                row.append(numerator / denom if numerator is not None and denom not in (None, 0) else None)
        data.append(row)
    columns = list(dimensions)
    for label in labels:
        columns.append(f"{label} 金额" if len(labels) > 1 else "金额")
        if basis:
            columns.append(f"{label} 占比" if len(labels) > 1 else "占比")
    denominator = {"own": "各产品同期总额", "combination": "该媒体组合内各产品合计"}.get(basis)
    grouped = [total([total(accum[k, i]) for k in combinations if (k, i) in accum])
               for i in range(len(labels))]
    independent_counts = [0] * len(labels)
    independent_amounts = [[] for _ in labels]
    for idx, count, amount in checks:
        independent_counts[idx] += count
        independent_amounts[idx].append(amount)
    independent_totals = list(map(total, independent_amounts))
    count_matches = [a == b for a, b in zip(counts, independent_counts)]
    amount_matches = [isclose(a, b, rel_tol=0, abs_tol=0.005) if a is not None and b is not None else None
                      for a, b in zip(grouped, independent_totals)]
    mismatched = not all(count_matches) or False in amount_matches
    if mismatched:
        data = []
    period = task["period"]
    natural_coverage = task.get("coverage_options", {}).get("natural", {})
    field_basis = []
    for role, field in zip(task["dimensions"], dimensions):
        field_reason = "源表语义字段匹配"
        if role == "format":
            field_reason = ("源表存在唯一 Format 字段" if field == scope["format"]
                            else "请求指定或用户确认的 Format 映射")
        field_basis.append({"role": role, "column": field, "original_name": scope["columns"][field], "basis": field_reason})
    field_basis.append({"role": "amount", "column": task["amount"], "original_name": scope["columns"][task["amount"]],
                        "basis": "已确认金额口径" if scope["approved"].get("column") == task["amount"]
                        else "当前请求采用的源表金额字段"})
    missing_months = sorted(set(requested_months(period)) - covered)
    partial = bool(missing_months or (natural_coverage.get("partial") and period["kind"] != "fy"))
    stage = ("分组对账失败" if mismatched else "无匹配记录" if not any(counts)
             else "期间覆盖不足" if partial
             else "执行成功")
    checks_status = {"row_counts_match": all(count_matches), "amounts_match": amount_matches,
                     "basis": "分组行数和未舍入金额与同口径独立汇总比较，金额绝对差须小于或等于 0.005"}
    evidence = {"products": [{"original": g["original"], "canonical": selected_pairs(g),
                              "matches": [g["candidates"][i]["basis"] for i in g["selected"]],
                              "matched_rows": counts[i], "empty_nickname_rows": blanks[i], "total": totals[i],
                              "grouped_total": grouped[i],
                              "independent_rows": independent_counts[i], "independent_total": independent_totals[i],
                              "reconciliation_delta": grouped[i] - independent_totals[i]
                              if grouped[i] is not None and independent_totals[i] is not None else None,
                              "share_sum": fsum(r[len(dimensions) + i * 2 + 1] for r in data
                                                if r[len(dimensions) + i * 2 + 1] is not None)
                              if basis == "own" and totals[i] not in (None, 0) else None}
                             for i, g in enumerate(task["groups"])],
                "coverage": sorted(covered), "missing_months": missing_months, "requested_period": period,
                "requested_year": task.get("year"), "source_period_coverage": task.get("coverage_options", {}),
                "month_columns": [scope["fiscal"]] if period["kind"] == "fy" else
                scope["month_fields"][:2] if task["basis"] == "pair" else scope["month_fields"][2:],
                "amount_column": task["amount"], "multiplier": multiplier, "raw_amount": task.get("raw_amount", False),
                "field_basis": field_basis,
                "blank_dimensions": blank_dimensions, "validation": checks_status,
                "currency": currency, "dimensions": dimensions, "denominator": denominator,
                "combinations": len(combinations), "source": [scope["source_id"], scope["table"]]}
    table = {"columns": columns, "rows": data[:MAX_RESULT_ROWS]}
    metrics = []
    for i, amount in enumerate(totals):
        reason = ("RECONCILIATION_FAILED" if mismatched else "NO_MATCHING_RECORDS" if not counts[i]
                  else "INCOMPLETE_NUMERIC_DATA" if amount is None else None)
        metrics.append(metric_status(scope["metric"], reason, product_index=i))
        if basis:
            if not reason and basis == "own" and amount == 0:
                reason = "ZERO_DENOMINATOR"
            if not reason and basis == "combination" and not any(
                row[len(dimensions) + 2 * i + 1] is not None for row in data
            ):
                reason = "NO_USABLE_VALUE"
            metrics.append(metric_status("share", reason, product_index=i))
    outcome = result_status("SUCCEEDED", sum(counts), metrics=metrics,
                            reason="RECONCILIATION_FAILED" if mismatched else "PARTIAL_COVERAGE" if partial and any(counts) else None)
    chart = (inferred_chart(columns, table["rows"], task["question"])
             if not task.get("table_only") and len(data) <= MAX_RESULT_ROWS else None)
    payload = {**(chart or {}), "query_table": table, "sql_parameters": params,
               "result_status": outcome,
               "product_evidence": evidence, "product_scope": task,
               "query_diagnostic": {"stage": stage, "retries": 0, "validation": checks_status},
               "verification_sql": {"sql": total_sql, "parameters": params},
               "query_snapshot": dict(table, source_ids=[scope["source_id"]], question=task["question"], chart=chart)}
    months = "、".join(sorted(covered)) or "无"
    answer = (f"实际覆盖月份 {months}。金额字段为 {task['amount']}，倍率 {multiplier:g}。"
              + (f"币种 {currency}。" if currency else "源表金额，币种未标注。"))
    if period["kind"] != "fy" and natural_coverage.get("partial"):
        observed_months = len(natural_coverage["months"])
        answer += (" 源表该自然年仅覆盖半年。" if observed_months == 6
                   else f" 源表该自然年仅覆盖 {observed_months} 个月。")
    if covered and missing_months:
        answer += " 所选产品在请求期间的其余月份无匹配行，未按零金额计入。"
    if mismatched:
        payload.pop("product_scope")
        payload.pop("query_snapshot")
        return "分组对账失败。分组行数或金额与同口径独立汇总不一致，请检查源表后重试。", sql, False, payload
    if denominator:
        answer += f" 占比分母为{denominator}。分母为零或不可用时占比留空。"
        answer += " 无匹配的金额和占比留空。实际零金额显示为 0，分母有效时对应占比为 0%。"
    for i, label in enumerate(labels):
        answer += (f"\n\n{label} · 匹配 {counts[i]:,} 行"
                   + (f"，合计 {totals[i]:,.2f}。" if totals[i] is not None else
                      "，无匹配记录。该产品在已确认的期间和筛选口径下没有源表记录。"
                      if not counts[i] else "，金额存在空值或非数值，无法完整汇总。"))
    return answer, sql, len(data) > MAX_RESULT_ROWS, payload
