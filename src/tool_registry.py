"""Business tools on the existing session-authorized SQLite connection."""
from dataclasses import asdict, dataclass, field
from math import isfinite

from src.analysis_scope import AnalysisScope, selection, validate
from src.audit_engine import run_audit
from src.metric_engine import MetricResult, aggregate_ratio, compare_reported
from src.metric_registry import METRICS
from src.semantic_confirmation import SemanticConfirmation, propose


class ConfirmationRequired(ValueError):
    pass


class MissingRequiredField(ValueError):
    def __init__(self, concept):
        self.concept = concept
        super().__init__("MISSING_REQUIRED_FIELD " + concept)


@dataclass(frozen=True)
class Tool:
    tool_name: str
    description: str
    input_schema: dict
    output_schema: dict
    required_permissions: tuple
    handler: object
    error_contract: tuple = ("INVALID_ARGUMENT", "NEEDS_CONFIRMATION", "TOOL_FAILED")


@dataclass
class ToolContext:
    connection: object
    tables: dict
    confirmations: tuple = ()
    audit_scope: dict | None = None
    roi_confirmed: bool = False
    audit_tolerance: dict = field(default_factory=dict)
    source_names: dict = field(default_factory=dict)

    def decisions(self, table, metric):
        saved = {c.concept: c for c in self.confirmations
                 if (c.source_id, c.table_name) == (table.source_id, table.table)}
        return [saved.get(name) or propose(table, name) for name in metric.required_concepts]


def inspect_schema(ctx, source_id, table):
    return {"columns": [{"column": c.actual_column, "original": c.original_column}
                        for c in ctx.tables[source_id, table].columns]}


def resolve_fields(ctx, source_id, table, metric):
    return {"fields": [asdict(c) for c in ctx.decisions(ctx.tables[source_id, table], METRICS[metric])]}


def query_data(ctx, source_id, table, filters=None):
    """A bounded structured query. Only row counts enter the business workflow."""
    scope = ctx.tables[source_id, table]
    sql, params = scope.selection(filters or {})
    return {"row_count": ctx.connection.execute("SELECT count(*)" + sql, params).fetchone()[0]}


def _bindings(ctx, table, metric):
    decisions = ctx.decisions(table, metric)
    for c in decisions:
        if c.match_method == "not_found" and not c.actual_column:
            raise MissingRequiredField(c.concept)
    for c in decisions:
        if c.status not in {"AUTO_CONFIRMED", "USER_CONFIRMED"} or c.unit_status != "confirmed":
            raise ConfirmationRequired(c.concept + " 需要确认字段、单位或倍率")
        if not c.multiplier or not isfinite(c.multiplier) or c.multiplier <= 0 or not c.unit:
            raise ConfirmationRequired(c.concept + " 需要有效单位和倍率")
        if c.concept in {"clicks", "impressions"} and c.unit != "count":
            raise ConfirmationRequired(c.concept + " 需要换算成计数")
        if (c.actual_column, c.original_column) not in {(x.actual_column, x.original_column) for x in table.columns}:
            raise ConfirmationRequired(c.concept + " 的字段已改变")
    if len({c.actual_column for c in decisions}) != len(decisions):
        raise ConfirmationRequired("指标分子和分母指向同一列")
    if metric.metric_id == "roi" and (not ctx.roi_confirmed or decisions[0].unit != decisions[1].unit):
        raise ConfirmationRequired("确认 ROI 的收入、花费单位及归因范围")
    return decisions


def calculate_metric(ctx, source_id, table, metric, filters=None, group_by=None, use_audit_scope=False):
    table_scope = ctx.tables[source_id, table]
    definition = METRICS[metric]
    decisions = _bindings(ctx, table_scope, definition)
    operands = [table_scope.column_sql(c.actual_column) for c in decisions]
    filters = filters or {}
    date_field = start = end = None
    if use_audit_scope:
        scope = _confirmed_scope(ctx, source_id, table, metric)
        issue = validate(scope, ctx.tables)
        if issue:
            raise ConfirmationRequired(issue)
        filters = scope.dimension_filters
        date_field, start, end = scope.date_field, scope.start_date, scope.end_date
    query, params = selection(table_scope, filters, date_field, start, end)
    groups = [None]
    if group_by:
        column = table_scope.column_sql(group_by)
        groups = [row[0] for row in ctx.connection.execute(
            f"SELECT DISTINCT {column}" + query + f" ORDER BY {column} LIMIT 21", params)]
        if len(groups) > 20:
            raise ValueError("GROUP_LIMIT_EXCEEDED")
    results = []
    for group in groups:
        group_filters = dict(filters)
        if group_by:
            group_filters[group_by] = group
        query, params = selection(table_scope, group_filters, date_field, start, end)
        unit = decisions[0].unit
        result = MetricResult(metric, definition.formula_description, definition.aggregation_rule,
                              [{"source_id": source_id, "table": table}], group_filters,
                              unit if metric in {"cpm", "cpc"} else "ratio",
                              source_columns={c.concept: asdict(c) for c in decisions})
        aggregate_ratio(ctx.connection, definition, operands, query, params, result,
                        tuple(c.multiplier for c in decisions))
        evidence = result.to_dict()
        evidence["date_range"] = [date_field, start, end]
        results.append(evidence)
    return {"metrics": results}


def compare_metric(ctx, left, right):
    for key in ("metric_id", "unit", "aggregation", "formula", "source_tables", "source_columns"):
        if left[key] != right[key]:
            raise ConfirmationRequired("两项指标的来源、字段或计算口径不一致")
    if left["date_range"][0] != right["date_range"][0] or left["filters"].keys() != right["filters"].keys():
        raise ConfirmationRequired("两项指标的筛选维度或日期字段不一致")
    return {"comparison": asdict(compare_reported(left["value"], right["value"])),
            "scope": [{k: value[k] for k in ("metric_id", "unit", "filters", "date_range", "source_tables")}
                      for value in (left, right)]}


def _confirmed_scope(ctx, source_id, table, metric):
    if not ctx.audit_scope:
        raise ConfirmationRequired("请在业务审计中确认明细和对照范围")
    scope = AnalysisScope(**ctx.audit_scope)
    if (scope.source_id, list(scope.tables), scope.metric) != (source_id, [table], metric):
        raise ConfirmationRequired("已确认的对照范围与当前计划不同")
    if (scope.comparison_source, scope.comparison_table) not in ctx.tables:
        raise ValueError("UNAUTHORIZED_TABLE")
    return scope


def audit_reported_metric(ctx, source_id, table, metric):
    scope = _confirmed_scope(ctx, source_id, table, metric)
    detail = ctx.tables[source_id, table]
    decisions = _bindings(ctx, detail, METRICS[metric])
    record = run_audit(ctx.connection, ctx.tables, scope, decisions, **ctx.audit_tolerance)
    if record.audit_result.explanation_code in {
        "FIELD_CONFIRMATION_REQUIRED", "UNIT_CONFIRMATION_REQUIRED", "UNIT_MISMATCH",
        "GRAIN_MISMATCH", "DATE_RANGE_MISMATCH", "SCOPE_UNCONFIRMED", "FILTER_MISMATCH",
    }:
        raise ConfirmationRequired(record.audit_result.explanation_code)
    return {"audit": record.to_dict()}


TABLE = {"source_id": "int", "table": "str"}
METRIC = {**TABLE, "metric": "metric"}
TOOLS = {tool.tool_name: tool for tool in (
    Tool("inspect_schema", "Inspect authorized physical and original column names", TABLE,
         {"columns": "list"}, ("read_table",), inspect_schema),
    Tool("resolve_fields", "Inspect Stage 2 semantic decisions", METRIC,
         {"fields": "list"}, ("read_table",), resolve_fields),
    Tool("query_data", "Count rows using structured equality filters", {**TABLE, "filters?": "filters"},
         {"row_count": "int"}, ("read_table",), query_data),
    Tool("calculate_metric", "Aggregate a metric, optionally by one dimension (up to 20 groups). For audit totals use use_audit_scope=true.",
         {**METRIC, "filters?": "filters", "group_by?": "str", "use_audit_scope?": "bool"},
         {"metrics": "list"}, ("read_table", "confirmed_fields"), calculate_metric),
    Tool("compare_metric", "Compare two single metric results referenced from calculate_metric",
         {"left": "metric_ref", "right": "metric_ref"}, {"comparison": "dict", "scope": "list"},
         ("computed_evidence",), compare_metric),
    Tool("audit_reported_metric", "Use a user-confirmed Stage 2 detail and reported scope",
         METRIC, {"audit": "dict"}, ("read_table", "confirmed_scope"), audit_reported_metric),
)}
