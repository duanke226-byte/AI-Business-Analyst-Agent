"""Local aggregate calculations on the caller's authorized V1.3 query connection."""
from dataclasses import asdict, dataclass, field
from math import isclose, isfinite
from pathlib import Path

from src.business_semantics import FieldSemantic, match_field, normalize_column
from src.query_engine import quote_identifier


@dataclass(frozen=True)
class TableScope:
    source_id: int | str
    schema: str
    table: str
    columns: tuple[FieldSemantic, ...]

    @classmethod
    def from_source(cls, source, schema_info, table, *, manifest=None):
        """For a workbook supply the full list_data_source_tables manifest."""
        path = source.get("cache_path") or source["file_path"]
        if Path(path).resolve() != Path(schema_info["db_path"]).resolve():
            raise ValueError("Source does not match attached database")
        physical = schema_info["tables"][table]
        entries = source.get("manifest", ()) if manifest is None else manifest
        entry = next((e for e in entries if e["table_name"] == table), {})
        original = {c["sql_name"]: c["original_name"] for c in entry.get("columns", ())}
        if source.get("source_type") == "workbook" and set(original) != {c for c, _ in physical}:
            raise ValueError("Complete workbook column manifest required")
        columns = tuple(FieldSemantic(name, original.get(name, name)) for name, _ in physical)
        return cls(source["data_source_id"], schema_info["alias"], table, columns)

    def column_sql(self, name):
        if name not in {c.actual_column for c in self.columns}:
            raise ValueError("Column outside table scope")
        return "t." + quote_identifier(name)

    def selection(self, filters):
        table = quote_identifier(self.schema) + "." + quote_identifier(self.table)
        clauses = [self.column_sql(name) + " IS ?" for name in filters]
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return f" FROM {table} AS t{where}", tuple(filters.values())


@dataclass(frozen=True)
class Difference:
    expected: float | None
    reported: float | None
    absolute_difference: float | None
    relative_difference: float | None
    status: str
    abs_tolerance: float
    rel_tolerance: float


def compare_reported(expected, reported, *, abs_tolerance=1e-9, rel_tolerance=1e-9):
    if not all(isfinite(t) and t >= 0 for t in (abs_tolerance, rel_tolerance)):
        raise ValueError("Tolerances must be finite and nonnegative")
    def finite_number(value):
        return value if type(value) in (int, float) and isfinite(value) else None

    expected, reported = finite_number(expected), finite_number(reported)
    delta = relative = None
    status = "UNVERIFIABLE"
    if expected is not None and reported is not None:
        delta = abs(reported - expected)
        relative = delta / abs(expected) if expected else None
        matched = isclose(expected, reported, abs_tol=abs_tolerance, rel_tol=rel_tolerance)
        status = "MATCH" if matched else "MISMATCH"
    return Difference(expected, reported, delta, relative, status, abs_tolerance, rel_tolerance)


@dataclass
class MetricResult:
    metric_id: str
    formula: str
    aggregation: str
    source_tables: list
    filters: dict
    unit: str
    source_columns: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    rows: int = 0
    value: float | None = None
    numerator: float | None = None
    denominator: float | None = None
    status: str = "unavailable"
    validation_status: str = "UNVERIFIABLE"
    reported_source: dict | None = None
    comparison: Difference | None = None
    unavailable_reason: str | None = None

    def to_dict(self):
        return asdict(self)


def aggregate_ratio(conn, metric, operands, selection, params, result, multipliers=(1, 1)):
    """Execute the complete-pair aggregate shared by calculations and confirmed audits."""
    aggregates = ["count(*)"]
    for col in operands:
        numeric = f"typeof({col}) IN ('integer','real')"
        aggregates.extend([f"count(CASE WHEN {numeric} THEN 1 END)",
                           f"sum(CASE WHEN {numeric} THEN 1.0 * {col} END)"])
    rows, n_count, n_sum, d_count, d_sum = conn.execute(
        "SELECT " + ", ".join(aggregates) + selection, params).fetchone()
    result.rows = rows
    if not rows or n_count != rows or d_count != rows:
        result.unavailable_reason = "INCOMPLETE_NUMERIC_DATA" if rows else "NO_MATCHING_RECORDS"
        result.warnings.append("Empty scope or incomplete numeric operands")
        return result
    if not all(isfinite(x) for x in (n_sum, d_sum) if x is not None) or None in (n_sum, d_sum):
        result.unavailable_reason = "INCOMPLETE_NUMERIC_DATA"
        result.warnings.append("Non-finite sum")
        return result
    n_sum *= multipliers[0]
    d_sum *= multipliers[1]
    if not isfinite(n_sum) or not isfinite(d_sum):
        result.unavailable_reason = "INCOMPLETE_NUMERIC_DATA"
        result.warnings.append("Non-finite scaled total")
        return result
    result.numerator, result.denominator = n_sum, d_sum
    if d_sum == 0:
        result.status = "undefined"
        result.unavailable_reason = "ZERO_DENOMINATOR"
        result.warnings.append("Zero denominator")
        return result
    value = n_sum / d_sum * metric.scale
    if not isfinite(value):
        result.unavailable_reason = "INCOMPLETE_NUMERIC_DATA"
        result.warnings.append("Non-finite ratio")
        return result
    result.value, result.status = value, "calculated"
    return result


def calculate_metric(conn, metric, scope, *, filters=None, reported_scope=None,
                     reported_filters=None, reported_column=None,
                     abs_tolerance=1e-9, rel_tolerance=1e-9):
    """Filters are exact SQLite column/value predicates. A comparator needs one row
    at the same business grain; the caller specifies that scope for a separate summary.
    """
    filters = dict(filters or {})
    selection, params = scope.selection(filters)
    result = MetricResult(metric.metric_id, metric.formula_description, metric.aggregation_rule,
                          [{"source_id": scope.source_id, "table": scope.table}], filters, metric.unit)
    operands = []
    monetary_units = set()
    for concept in metric.required_concepts:
        match = match_field(concept, scope.columns)
        result.source_columns[concept] = asdict(match)
        result.warnings.extend(match.warnings)
        if match.actual_column is None or match.warnings:
            continue
        col, = match.candidates
        if concept in {"spend", "revenue"} and col.unit_status != "confirmed":
            result.warnings.append(f"{concept}: monetary unit unconfirmed; using stored units")
        elif concept in {"spend", "revenue"}:
            monetary_units.add(col.unit)
        operands.append(scope.column_sql(col.actual_column))
    if len(operands) != 2:
        return result
    if len(monetary_units) > 1:
        result.warnings.append("Monetary units differ; conversion required")
        return result

    aggregate_ratio(conn, metric, operands, selection, params, result)
    if result.value is None:
        return result
    value = result.value

    reference = reported_scope or scope
    if reported_scope is not None and reported_filters is None and filters:
        raise ValueError("Provide matching filters for the reported scope")
    ref_filters = dict(filters if reported_filters is None else reported_filters)
    if reported_column is None:
        labels = {normalize_column(label) for label in
                  (metric.metric_id, f"reported {metric.metric_id}", *metric.aliases)}
        candidates = [c.actual_column for c in reference.columns if c.normalized_column in labels]
        if len(candidates) != 1:
            if candidates:
                result.warnings.append("Ambiguous reported metric columns")
            return result
        reported_column, = candidates
    column = reference.column_sql(reported_column)
    ref_selection, ref_params = reference.selection(ref_filters)
    count, reported = conn.execute(f"SELECT count(*), min({column})" + ref_selection,
                                   ref_params).fetchone()
    result.reported_source = {"source_id": reference.source_id, "table": reference.table,
                              "column": reported_column, "filters": ref_filters, "rows": count}
    result.comparison = compare_reported(value, reported if count == 1 else None,
                                         abs_tolerance=abs_tolerance, rel_tolerance=rel_tolerance)
    result.validation_status = result.comparison.status
    if count != 1:
        result.warnings.append("Reported metric requires one comparable summary row")
    return result
