"""Business decisions scoped to one source and physical table."""
from dataclasses import dataclass, replace
from math import isfinite

from src.business_semantics import match_field


@dataclass(frozen=True)
class SemanticConfirmation:
    concept: str
    actual_column: str | None
    original_column: str | None
    match_method: str
    confidence: str
    unit: str | None
    unit_status: str
    source_id: int
    table_name: str
    status: str
    warnings: tuple
    multiplier: float | None
    candidates: tuple


def propose(table, concept):
    match = match_field(concept, table.columns)
    col = match.candidates[0] if match.actual_column else None
    unit = col.unit if col else None
    unit_status = col.unit_status if col else "unknown"
    if col and unit_status == "unknown" and concept in {"impressions", "clicks"}:
        unit, unit_status = "count", "confirmed"
    ready = bool(col and match.confidence == "high" and unit_status == "confirmed"
                 and not match.warnings)
    return SemanticConfirmation(concept, match.actual_column, match.original_column,
                                match.match_method, match.confidence, unit, unit_status,
                                table.source_id, table.table, "AUTO_CONFIRMED" if ready else "NEEDS_CONFIRMATION",
                                match.warnings, 1 if ready else None,
                                tuple(c.actual_column for c in match.candidates))


def confirm(table, decision, column, unit, multiplier):
    if (table.source_id, table.table) != (decision.source_id, decision.table_name):
        raise ValueError("Confirmation belongs to another table")
    selected = next((c for c in table.columns if c.actual_column == column), None)
    if not selected or not unit.strip() or not isfinite(multiplier) or multiplier <= 0:
        raise ValueError("Choose a column, base unit and positive conversion multiplier")
    return replace(decision, actual_column=column, original_column=selected.original_column,
                   match_method="user", status="USER_CONFIRMED", unit=unit.strip(),
                   unit_status="confirmed", multiplier=multiplier, warnings=())


def profile_confirmations(table, profile):
    names = {col.actual_column for col in table.columns}
    return [confirm(table, propose(table, concept), value["column"], value["currency"], value["multiplier"])
            for concept, value in profile.get("amounts", {}).items() if value["column"] in names]


def infer_thousands(conn, table, base, scaled):
    """Check every pair, require multiple distinct nonzero observations."""
    a, b = table.column_sql(base), table.column_sql(scaled)
    selection, _ = table.selection({})
    valid = (f"typeof({a}) IN ('integer','real') AND typeof({b}) IN ('integer','real') "
             f"AND abs({a} - 1000.0 * {b}) <= 1e-8")
    count, good, distinct = conn.execute(
        f"SELECT count(*), count(CASE WHEN {valid} THEN 1 END), "
        f"count(DISTINCT CASE WHEN {b} != 0 THEN {b} END)" + selection).fetchone()
    if base != scaled and count == good and distinct >= 2:
        return dict(base=base, scaled=scaled, multiplier=1000, confidence="high",
                    unit_status="inferred", rows=count)
    return None
