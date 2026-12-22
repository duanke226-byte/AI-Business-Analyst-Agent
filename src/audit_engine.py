"""Deterministic comparisons over immutable, session-authorized workbook caches."""
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from math import isfinite
from uuid import uuid4

from src.analysis_scope import selection, validate
from src.metric_engine import MetricResult, aggregate_ratio, compare_reported
from src.metric_registry import get_metric


@dataclass
class AuditResult:
    metric_id: str
    scope: dict
    tolerance: dict
    audit_id: str = field(default_factory=lambda: uuid4().hex)
    status: str = "UNVERIFIABLE"
    explanation_code: str = "UNKNOWN"
    calculated_value: float | None = None
    reported_value: float | None = None
    absolute_difference: float | None = None
    relative_difference: float | None = None
    source_provenance: dict = field(default_factory=dict)
    comparison_provenance: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)


@dataclass
class AuditRecord:
    timestamp: str
    analysis_scope: dict
    semantic_confirmations: list
    metric_result: dict
    audit_result: AuditResult

    def to_dict(self):
        return asdict(self)


def run_audit(conn, authorized, scope, confirmations, *, abs_tolerance=1e-9, rel_tolerance=1e-9):
    """authorized maps (source id, table) to TableScope for this connection only."""
    metric = get_metric(scope.metric)
    tolerance = dict(abs_tolerance=abs_tolerance, rel_tolerance=rel_tolerance)
    compare_reported(None, None, **tolerance)
    result = AuditResult(metric.metric_id, scope.to_dict(), tolerance, warnings=list(scope.warnings))
    record = AuditRecord(datetime.now(timezone.utc).isoformat(), scope.to_dict(),
                         [asdict(c) for c in confirmations], {}, result)

    def stop(code):
        result.explanation_code = code
        return record

    problem = validate(scope, authorized)
    if problem:
        return stop(problem)
    detail = authorized[scope.source_id, scope.tables[0]]
    summary = authorized[scope.comparison_source, scope.comparison_table]
    result.source_provenance = dict(source_id=detail.source_id, table=detail.table,
                                    filters=scope.dimension_filters, formula=metric.formula_description)
    result.comparison_provenance = dict(source_id=summary.source_id, table=summary.table,
                                        filters=scope.comparison_filters, column=scope.reported_column)
    bindings = []
    for concept in metric.required_concepts:
        choices = [c for c in confirmations if c.concept == concept and
                   (c.source_id, c.table_name) == (detail.source_id, detail.table)]
        if len(choices) != 1 or not choices[0].actual_column:
            return stop("MISSING_REQUIRED_FIELD" if not choices or not choices[0].candidates
                        else "FIELD_CONFIRMATION_REQUIRED")
        c = choices[0]
        if (c.actual_column, c.original_column) not in {
                (col.actual_column, col.original_column) for col in detail.columns}:
            return stop("MISSING_REQUIRED_FIELD")
        if c.unit_status != "confirmed" or not c.unit or not c.multiplier or not isfinite(c.multiplier) or c.multiplier <= 0:
            return stop("UNIT_CONFIRMATION_REQUIRED")
        if c.status not in {"USER_CONFIRMED", "AUTO_CONFIRMED"}:
            return stop("FIELD_CONFIRMATION_REQUIRED")
        bindings.append(c)
    first, second = bindings
    if first.actual_column == second.actual_column:
        return stop("FIELD_CONFIRMATION_REQUIRED")
    if metric.metric_id == "roi" and first.unit != second.unit:
        return stop("UNIT_MISMATCH")
    expected_unit = first.unit if metric.metric_id in {"cpm", "cpc"} else "ratio"
    if scope.reported_unit != expected_unit:
        return stop("UNIT_MISMATCH" if scope.reported_unit else "UNIT_CONFIRMATION_REQUIRED")
    for c in bindings:
        if c.concept in {"clicks", "impressions"} and c.unit != "count":
            return stop("UNIT_MISMATCH")
    sql, params = selection(detail, scope.dimension_filters, scope.date_field, scope.start_date, scope.end_date)
    ref_sql, ref_params = selection(summary, scope.comparison_filters, scope.comparison_date_field,
                                    scope.comparison_start, scope.comparison_end)
    operands = [detail.column_sql(c.actual_column) for c in bindings]
    calculation = MetricResult(metric.metric_id, metric.formula_description, metric.aggregation_rule,
                               [dict(source_id=detail.source_id, table=detail.table)],
                               scope.dimension_filters, metric.unit,
                               source_columns={c.concept: asdict(c) for c in bindings})
    scales = (first.multiplier, second.multiplier)
    aggregate_ratio(conn, metric, operands, sql, params, calculation, scales)
    record.metric_result = calculation.to_dict()
    result.source_provenance.update(rows=calculation.rows, numerator=calculation.numerator,
                                    denominator=calculation.denominator)
    if calculation.rows == 0:
        return stop("EMPTY_SCOPE")
    if calculation.value is None:
        if calculation.status == "undefined":
            return stop("ZERO_DENOMINATOR")
        n, d = operands
        nulls = conn.execute(f"SELECT count(CASE WHEN {n} IS NULL OR {d} IS NULL THEN 1 END)"
                             + sql, params).fetchone()[0]
        return stop("NULL_DATA_PRESENT" if nulls else "INVALID_NUMERIC_DATA")
    result.calculated_value = calculation.value
    # Block exact duplicate fact rows; a repeated channel alone can be legitimate.
    columns = ", ".join(detail.column_sql(c.actual_column) for c in detail.columns)
    duplicate = conn.execute("SELECT 1" + sql + f" GROUP BY {columns} HAVING count(*) > 1 LIMIT 1",
                             params).fetchone()
    if duplicate:
        return stop("DUPLICATE_ROWS")
    reported_col = summary.column_sql(scope.reported_column)
    count, reported = conn.execute(f"SELECT count(*), min({reported_col})" + ref_sql, ref_params).fetchone()
    result.comparison_provenance["rows"] = count
    if count != 1:
        return stop("EMPTY_COMPARISON" if count == 0 else "GRAIN_MISMATCH")
    difference = compare_reported(calculation.value, reported, **tolerance)
    result.reported_value = difference.reported
    result.absolute_difference = difference.absolute_difference
    result.relative_difference = difference.relative_difference
    result.status = difference.status
    record.metric_result["validation_status"] = difference.status
    record.metric_result["comparison"] = asdict(difference)
    if result.status == "UNVERIFIABLE":
        return stop("NULL_DATA_PRESENT" if reported is None else "INVALID_NUMERIC_DATA")
    if result.status == "MATCH":
        return stop("MATCH_WITHIN_TOLERANCE")
    if scope.channel_field and metric.metric_id == "cpm":
        group = detail.column_sql(scope.channel_field)
        n, d = operands
        grouped = (f"SELECT {group} AS channel_key, (sum(1.0*{n}) * ?) / "
                   f"nullif(sum(1.0*{d}) * ?, 0) * 1000 AS channel_cpm" + sql + f" GROUP BY {group}")
        groups, keys, ratios, mean = conn.execute(
            "SELECT count(*), count(channel_key), count(channel_cpm), avg(channel_cpm) FROM ("
            + grouped + ")", (*scales, *params)).fetchone()
        if groups == keys == ratios and groups >= 2 and compare_reported(mean, reported, **tolerance).status == "MATCH":
            result.source_provenance.update(channel_field=scope.channel_field,
                                            channel_count=groups, simple_average=mean)
            return stop("WEIGHTED_VS_SIMPLE_AVERAGE")
    return record
