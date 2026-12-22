"""Confirmed business perimeter. Dates use inclusive ISO calendar days."""
from dataclasses import asdict, dataclass, field
from datetime import date


@dataclass(frozen=True)
class AnalysisScope:
    source_id: int
    tables: tuple
    metric: str
    comparison_source: int
    comparison_table: str
    reported_column: str
    grain: str
    comparison_grain: str
    channel_field: str | None = None
    date_field: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    comparison_date_field: str | None = None
    comparison_start: str | None = None
    comparison_end: str | None = None
    dimension_filters: dict = field(default_factory=dict)
    comparison_filters: dict = field(default_factory=dict)
    comparable: bool = False
    warnings: tuple = ()
    reported_unit: str | None = None

    def to_dict(self):
        return asdict(self)


def validate(scope, authorized):
    detail_key = (scope.source_id, scope.tables[0]) if len(scope.tables) == 1 else None
    ref_key = (scope.comparison_source, scope.comparison_table)
    if detail_key not in authorized or ref_key not in authorized:
        return "UNAUTHORIZED_TABLE"
    if detail_key == ref_key or not scope.grain or scope.grain != scope.comparison_grain:
        return "GRAIN_MISMATCH"
    detail, ref = authorized[detail_key], authorized[ref_key]
    for table, fields, dates in (
        (detail, [*scope.dimension_filters, scope.channel_field],
         (scope.date_field, scope.start_date, scope.end_date)),
        (ref, [*scope.comparison_filters, scope.reported_column],
         (scope.comparison_date_field, scope.comparison_start, scope.comparison_end)),
    ):
        names = {c.actual_column for c in table.columns}
        if any(f is not None and f not in names for f in [*fields, dates[0]]):
            return "MISSING_REQUIRED_FIELD"
        if any(dates):
            try:
                if not all(dates) or date.fromisoformat(dates[1]) > date.fromisoformat(dates[2]):
                    return "DATE_RANGE_MISMATCH"
            except ValueError:
                return "DATE_RANGE_MISMATCH"
    if (scope.start_date, scope.end_date) != (scope.comparison_start, scope.comparison_end):
        return "DATE_RANGE_MISMATCH"
    if not scope.comparable:
        return "SCOPE_UNCONFIRMED"
    for column in scope.dimension_filters.keys() & scope.comparison_filters.keys():
        if scope.dimension_filters[column] != scope.comparison_filters[column]:
            return "FILTER_MISMATCH"
    return None


def selection(table, filters, date_field, start, end):
    sql, params = table.selection(filters)
    if date_field:
        sql += " AND " if filters else " WHERE "
        sql += f"date({table.column_sql(date_field)}) BETWEEN ? AND ?"
        params += (start, end)
    return sql, params
