"""Compare two explicitly selected month representations on the same authorized rows."""
from contextlib import closing
import re
from time import monotonic

from src.query_engine import build_multi_source_connection, quote_identifier
from src.query_semantics import business_month


def compare_month(sources, alias, table, year_col, mm_col, month_col, amount_col, month,
                  filter_column=None, filter_value=None, *, include_sql=False):
    if not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", month) or business_month(month) != month:
        raise ValueError("月份请填写 YYYY-MM。")
    if len({year_col, mm_col, month_col}) != 3:
        raise ValueError("CY、MM 和完整月份必须是不同字段。")
    conn, schema = build_multi_source_connection(sources, value_semantics=True)
    with closing(conn):
        known = next((dict(info["tables"].get(table, ())) for info in schema if info["alias"] == alias), {})
        required = {year_col, mm_col, month_col, amount_col}
        if filter_column:
            required.add(filter_column)
        if not required <= known.keys():
            raise ValueError("请从同一张授权表选择字段。")
        relation = f"{quote_identifier(alias)}.{quote_identifier(table)}"
        year, mm, full, amount = map(quote_identifier, (year_col, mm_col, month_col, amount_col))
        condition = f" WHERE {quote_identifier(filter_column)} = ?" if filter_column else ""
        sql = f"""WITH keys AS (
            SELECT business_month({year}, {mm}) AS pair_key, business_month({full}) AS full_key,
                   {amount} AS amount FROM {relation}{condition}
        ), checks AS (
            SELECT pair_key IS ? AS a, full_key IS ? AS b, amount, pair_key, full_key FROM keys
        )
        SELECT count(*), count(CASE WHEN a THEN 1 END), count(CASE WHEN b THEN 1 END),
               count(CASE WHEN a AND NOT b THEN 1 END), count(CASE WHEN b AND NOT a THEN 1 END),
               count(CASE WHEN pair_key IS NULL THEN 1 END), count(CASE WHEN full_key IS NULL THEN 1 END),
               sum(CASE WHEN a AND typeof(amount) IN ('integer','real') THEN amount END),
               sum(CASE WHEN b AND typeof(amount) IN ('integer','real') THEN amount END),
               count(CASE WHEN a AND typeof(amount) IN ('integer','real') THEN 1 END),
               count(CASE WHEN b AND typeof(amount) IN ('integer','real') THEN 1 END)
        FROM checks"""
        params = (filter_value, month, month) if filter_column else (month, month)
        deadline = monotonic() + 8
        conn.set_progress_handler(lambda: monotonic() >= deadline, 2000)
        values = conn.execute(sql, params).fetchone()
    total, a, b, only_a, only_b, invalid_a, invalid_b, sum_a, sum_b, valid_a, valid_b = values
    result = {
        "scope_rows": total, "matched": [a, b], "exclusive": [only_a, only_b],
        "unparsed": [invalid_a, invalid_b], "totals": [sum_a, sum_b],
        "numeric_rows": [valid_a, valid_b],
        "difference": sum_a - sum_b if a == valid_a and b == valid_b and None not in (sum_a, sum_b) else None,
    }
    if include_sql:
        result["sql"] = sql
        result["parameters"] = list(params)
    return result
