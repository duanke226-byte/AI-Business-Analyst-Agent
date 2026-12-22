"""Serializable execution, match and metric states for the existing result payloads."""
from math import isfinite


def metric_status(metric, reason=None, **scope):
    return {"metric": metric, "available": reason is None, "reason": reason, **scope}


def result_status(execution, matched_rows=None, *, metrics=(), reason=None, basis="SOURCE_ROWS"):
    matches = "UNKNOWN" if matched_rows is None else "MATCHED" if matched_rows else "EMPTY"
    return {
        "execution": execution, "matches": matches, "matched_rows": matched_rows,
        "match_basis": basis, "metrics": list(metrics), "reason": reason,
    }


def query_output_status(columns, rows):
    # Arbitrary SQL may aggregate, filter or limit its output. Its returned row count
    # does not prove the number of input rows, including for COUNT(*) and SUM(...).
    return result_status("SUCCEEDED", len(rows), basis="RETURNED_ROWS", metrics=(
        metric_status(column, None if any(
            row[index] is not None and (type(row[index]) is not float or isfinite(row[index]))
            for row in rows
        ) else "NO_USABLE_VALUE" if rows else "NO_MATCHING_RECORDS", column_index=index)
        for index, column in enumerate(columns)
    ))


REASON_LABELS = {
    "NO_MATCHING_RECORDS": "无匹配记录",
    "NO_USABLE_VALUE": "没有可用数值",
    "INCOMPLETE_NUMERIC_DATA": "金额或计算字段有空值、非数值或超出可计算范围",
    "ZERO_DENOMINATOR": "分母为零",
    "MISSING_REQUIRED_FIELD": "缺少必要字段",
    "DEPENDENCY_UNAVAILABLE": "前序步骤没有提供所需证据",
    "DEPENDENCY_SKIPPED": "所依赖的步骤已跳过",
    "METRIC_REFERENCE_NOT_FOUND": "前序结果没有这个指标项",
    "INSUFFICIENT_EVIDENCE": "现有证据不足",
    "RECONCILIATION_FAILED": "分组对账失败",
    "QUERY_FAILED": "SQL 执行失败",
    "QUERY_TIME_LIMIT": "执行超时",
    "QUERY_REJECTED": "安全校验拒绝",
}
