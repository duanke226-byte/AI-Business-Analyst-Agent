"""Proof for the supported ratio-of-sums SQL shapes. Unknown shapes fail closed."""
from dataclasses import dataclass
from math import isfinite
import re

from src.business_semantics import ALIASES, normalize_column
from src.metric_registry import get_metric
from src.query_engine import quote_identifier as quote
from src.query_reliability import _identifier, _tokens

IDENT = r'(?:[^\W\d]\w*|"(?:[^"]|"")*"|`[^`]*`|\[[^\]]*\])'
REF = rf'(?:{IDENT} \. )?{IDENT}'
VALUE = r"(?:'(?:''|[^'])*'|-?\s*\d+(?: \. \d+)?)"
AGG = re.compile(rf"sum \( ({REF}) \)", re.I)
FILTER = re.compile(rf"({REF}) (=|< >|! =) ({VALUE})", re.I)
MONTH_FILTER = re.compile(rf"business_month \( ({REF})(?: , ({REF}))? \) = ({VALUE})", re.I)
DATE_BOUND = re.compile(rf"business_(date|month) \( ({REF}) \) (> =|<|< =) '([0-9-]+)'", re.I)
MONTH_LIST = re.compile(rf"business_month \( ({REF}) \) in \( (.+) \)", re.I)
REVENUE_FIELDS = {"revenue", "income", "attributed", "attributed revenue", "conversion revenue", *ALIASES["revenue"]}
SPEND_FIELDS = {"spend", "outlay", *ALIASES["spend"]}


@dataclass(frozen=True)
class RatioProof:
    sql: str
    parameters: tuple
    inputs: dict
    compiled: bool = False
    monthly: bool = False


def _words(tokens):
    return " ".join(tokens)


def _split(tokens, separator):
    depth = start = 0
    parts = []
    for i, token in enumerate(tokens):
        depth += (token == "(") - (token == ")")
        if depth == 0 and token.casefold() == separator:
            parts.append(tokens[start:i])
            start = i + 1
    return [*parts, tokens[start:]]


def _select(tokens):
    parts = {}
    depth = 0
    clause, start = None, 0
    for i, token in enumerate(tokens):
        depth += (token == "(") - (token == ")")
        word = token.casefold()
        if depth == 0 and word in {"select", "from", "where", "group", "order", "having", "limit", "offset"}:
            if word in parts or word == clause:
                return {}
            if clause:
                parts[clause] = tokens[start:i]
            clause, start = word, i + 1
    if clause:
        parts[clause] = tokens[start:]
    return parts


def _projections(select):
    projected = {}
    for part in _split(select.get("select", []), ","):
        if len(part) >= 3 and part[-2].casefold() == "as" and re.fullmatch(IDENT, part[-1]):
            key = _identifier(part[-1]).casefold()
            if key in projected:
                return {}
            projected[key] = _words(part[:-2])
    return projected


def _relation(text, tables):
    match = re.fullmatch(rf"({IDENT}) \. ({IDENT})(?: (?:as )?({IDENT}))?", text, re.I)
    if not match:
        return None
    schema, name, alias = (_identifier(value).casefold() if value else None for value in match.groups())
    value = tables.get((schema, name))
    return {**value, "alias": alias or name} if value else None


def _column(reference, tables):
    terms = [_identifier(term).casefold() for term in reference.split(" . ")]
    matches = [(table, table["fields"][terms[-1]]) for table in tables
               if terms[-1] in table["fields"] and (len(terms) == 1 or terms[0] == table["alias"])]
    return matches[0] if len(matches) == 1 else None


def _literal(value):
    if value.startswith("'"):
        return value[1:-1].replace("''", "'")
    value = value.replace(" ", "")
    return float(value) if "." in value else int(value)


def _field_sql(table, column):
    return f'{quote(table["alias"])}.{quote(column)}'


def _operand(expression, tables):
    found = AGG.fullmatch(expression)
    return _column(found[1], tables) if found else None


def _registered_fields(operands, metric):
    return all(normalize_column(col) in {normalize_column(label) for label in (concept, *ALIASES[concept])}
               for (_, col), concept in zip(operands, get_metric(metric).required_concepts))


def _source(table, field):
    return {"source_id": table["source_id"], "schema": table["schema"], "table": table["table"], "column": field}


def _same_binding(field, binding):
    table, column = field
    return (table["schema"], table["table"], column) == (binding["alias"], binding["table"], binding["column"])


def _physical(table, column):
    return table["schema"], table["table"], column


def _filters(tokens, tables, scope, *, window, month_source=None):
    """Check actual outer predicates and produce the parameterized equivalent."""
    clauses, values, effective = [], [], []
    calendar, signatures = [], []
    for part in _split(tokens, "and") if tokens else ():
        predicate = _words(part)
        month = MONTH_FILTER.fullmatch(predicate)
        scalar = FILTER.fullmatch(predicate)
        if month:
            fields = [_column(ref, tables) for ref in month.groups()[:2] if ref]
            if any(field is None or field[1].casefold() not in scope["calendar_fields"] for field in fields):
                return None
            if month_source and any(field[0] != month_source for field in fields):
                return None
            clauses.append("business_month(" + ", ".join(_field_sql(*field) for field in fields) + ") = ?")
            values.append(_literal(month[3]))
            calendar.append(values[-1])
            signatures.append((tuple(_physical(*field) for field in fields), "month", values[-1]))
        elif scalar:
            field = _column(scalar[1], tables)
            if field is None:
                return None
            op = "=" if scalar[2] == "=" else "<>"
            clauses.append(f"{_field_sql(*field)} {op} ?")
            values.append(_literal(scalar[3]))
            effective.append((field, op, values[-1]))
            signatures.append(((_physical(*field),), op, values[-1]))
        else:
            return None
    if scope["period"] and calendar != [scope["period"]]:
        return None
    bindings = [(key, scope.get(key, [])) for key in ("entity", "window") if key != "window" or window]
    if scope.get("brand_binding"):
        bindings.append(("brand", [scope["brand_binding"]]))
    for key, required in bindings:
        if not required:
            continue
        used = [(field, op, val) for field, op, val in effective if any(_same_binding(field, b) for b in required)]
        if len(used) != 1 or not any(_same_binding(used[0][0], b) and used[0][1] == b.get("operator", "=")
                                     and used[0][2] == b["value"] for b in required):
            return None
    return " AND ".join(clauses) or "1", tuple(values), frozenset(signatures)


def _reference(table):
    return f'{quote(table["schema"])}.{quote(table["table"])} AS {quote(table["alias"])}'


def _joined(tokens, tables, limit):
    """Read the existing bounded INNER JOIN shape, never a subquery or arbitrary ON."""
    parts = _split(tokens, "join")
    if not 1 <= len(parts) <= limit:
        return None
    parts = [part[:-1] if i < len(parts) - 1 and part[-1:] and part[-1].casefold() == "inner" else part
             for i, part in enumerate(parts)]
    base = _relation(_words(parts[0]), tables)
    if not base:
        return None
    active, edges = [base], set()
    for part in parts[1:]:
        join = re.fullmatch(rf"(.+?) on ({REF}) = ({REF})", _words(part), re.I)
        target = _relation(join[1], tables) if join else None
        if not target or any((item["schema"], item["table"]) == (target["schema"], target["table"])
                             or item["alias"] == target["alias"] for item in active):
            return None
        pair = [_column(join[i], [*active, target]) for i in (2, 3)]
        if (None in pair or sum(table == target for table, _ in pair) != 1
                or normalize_column(pair[0][1]) != normalize_column(pair[1][1])):
            return None
        edges.add(frozenset(_physical(*field) for field in pair))
        active.append(target)
    return active, edges


def _direct(sql, tokens, tables, scope, aliases):
    select = _select(tokens)
    if not select or sum(t.casefold() == "select" for t in tokens) != 1:
        return None
    table = _relation(_words(select.get("from", [])), tables)
    if not table or not _filters(select.get("where", []), [table], scope, window=True):
        return None
    projected = _projections(select)
    operands = [_operand(projected.get(alias, ""), [table]) for alias in aliases]
    if None in operands or operands[0] == operands[1]:
        return None
    registered = scope.get("registered_ratio")
    if registered:
        if not _registered_fields(operands, registered):
            return None
    else:
        revenue, spend = (normalize_column(operand[1]) for operand in operands)
        if not ((revenue in REVENUE_FIELDS and spend in SPEND_FIELDS) or
                (revenue.removesuffix(" cents") in REVENUE_FIELDS and revenue.endswith(" cents")
                 and spend.removesuffix(" cents") in SPEND_FIELDS and spend.endswith(" cents"))):
            return None
    if any(key.startswith("_scope_") for key in projected):
        return None
    from_offset = next(token.start() for token in _tokens(sql) if token[0].casefold() == "from")
    counts = ["COUNT(*) AS _scope_rows"]
    for index, operand in enumerate(operands):
        counts.append(f"COUNT(CASE WHEN typeof({_field_sql(*operand)}) IN ('integer','real') THEN 1 END) AS _scope_count_{index}")
    audited = sql[:from_offset] + ", " + ", ".join(counts) + "\n" + sql[from_offset:]
    return RatioProof(audited, (), {key: _source(*operand) for key, operand in zip(aliases, operands)})


def _ctes(tokens):
    blocks = {}
    i = 1
    while i + 3 < len(tokens) and re.fullmatch(IDENT, tokens[i]) and tokens[i + 1].casefold() == "as" and tokens[i + 2] == "(":
        name = _identifier(tokens[i]).casefold()
        depth = 1
        start = i + 3
        i = start
        while depth and i < len(tokens):
            depth += (tokens[i] == "(") - (tokens[i] == ")")
            i += 1
        if depth or name in blocks:
            return {}, []
        blocks[name] = tokens[start:i - 1]
        if i < len(tokens) and tokens[i] == ",":
            i += 1
        else:
            return blocks, tokens[i:]
    return {}, []


def _branch(tokens, output, tables, *, allow_dimension=False):
    select = _select(tokens)
    if set(select) - {"select", "from", "where"} or len(_split(select.get("select", []), ",")) != 1:
        return None
    root = _words(select.get("from", []))
    join = re.fullmatch(rf"(.+?) (?:inner )?join (.+?) on ({REF}) = ({REF})", root, re.I) if allow_dimension else None
    base = _relation(join[1] if join else root, tables)
    if not base:
        return None
    dim = _relation(join[2], tables) if join else None
    keys = None
    active = [base]
    if join:
        if dim is None or dim["alias"] == base["alias"]:
            return None
        active.append(dim)
        pair = [_column(join[i], active) for i in (3, 4)]
        if None in pair or {t["alias"] for t, _ in pair} != {base["alias"], dim["alias"]}:
            return None
        if normalize_column(pair[0][1]) != normalize_column(pair[1][1]):
            return None
        keys = {t["alias"]: key for t, key in pair}
    operand = _operand(_projections(select).get(output, ""), active)
    if not operand or operand[0] != base:
        return None
    return base, operand[1], dim, keys, select.get("where", [])


def _numerator(tokens, output, tables):
    select = _select(tokens)
    if set(select) != {"select", "from", "where"} or len(_split(select["select"], ",")) != 1:
        return None
    joined = _joined(select["from"], tables, 3)
    if not joined:
        return None
    active, edges = joined
    operand = _operand(_projections(select).get(output, ""), active)
    return (*operand, active, edges, select["where"]) if operand else None


def _cross(tokens, tables, scope):
    blocks, tail = _ctes(tokens)
    select = _select(tail)
    if len(blocks) != 2 or set(select) != {"select", "from"} or not scope["period"] or len(scope["window"]) != 1:
        return None
    outputs = _projections(select)
    if set(outputs) != {"attributed_revenue", "ad_spend", "return_ratio"}:
        return None
    # The only accepted split plan exposes both operands as direct references.
    root = re.fullmatch(rf"({IDENT})(?: (?:as )?({IDENT}))? (?:cross join|,) ({IDENT})(?: (?:as )?({IDENT}))?",
                        _words(select["from"]), re.I)
    refs = [re.fullmatch(rf"({IDENT}) \. ({IDENT})", outputs[key]) for key in ("attributed_revenue", "ad_spend")]
    if not root or None in refs:
        return None
    names = {_identifier(root[i + 1] or root[i]).casefold(): _identifier(root[i]).casefold() for i in (1, 3)}
    if len(names) != 2 or set(names.values()) != set(blocks) or {_identifier(ref[1]).casefold() for ref in refs} != set(names):
        return None
    revenue = _numerator(blocks[names[_identifier(refs[0][1]).casefold()]], _identifier(refs[0][2]).casefold(), tables)
    spend = _branch(blocks[names[_identifier(refs[1][1]).casefold()]], _identifier(refs[1][2]).casefold(),
                    tables, allow_dimension=True)
    if not revenue or not spend:
        return None
    attr, amount, income_tables, income_edges, attr_filter = revenue
    fact, cost, dim, dim_keys, fact_filter = spend
    window = scope["window"][0]
    if (not _same_binding((attr, window["column"]), window) or attr["table"] == fact["table"]
            or attr["schema"] != fact["schema"] or (dim and dim["schema"] != fact["schema"])):
        return None
    if (normalize_column(amount) not in {label + " cents" for label in REVENUE_FIELDS}
            or normalize_column(cost) not in {label + " cents" for label in SPEND_FIELDS}):
        return None
    keys = {key for key in attr["fields"].keys() & fact["fields"].keys()
            if normalize_column(key).endswith((" id", " key"))}
    if len(keys) != 1:
        return None
    key, = keys
    conditions = _filters(fact_filter, [fact, dim] if dim else [fact], scope, window=False, month_source=fact)
    if not conditions:
        return None
    where, parameters, cohort_filters = conditions
    window_signature = ((_physical(attr, window["column"]),), "=", window["value"])
    if len(income_tables) == 1:
        income_scope = {**scope, "period": None, "brand_binding": None, "entity": []}
        expected_filters = {window_signature}
    else:
        expected_edges = {frozenset((_physical(fact, fact["fields"][key]), _physical(attr, attr["fields"][key])))}
        if dim:
            expected_edges.add(frozenset(_physical(t, dim_keys[t["alias"]]) for t in (fact, dim)))
        if income_edges != expected_edges:
            return None
        income_scope = scope
        expected_filters = cohort_filters | {window_signature}
    income_conditions = _filters(attr_filter, income_tables, income_scope, window=True,
                                 month_source=next((t for t in income_tables if t["table"] == fact["table"]), None))
    if not income_conditions or income_conditions[2] != expected_filters:
        return None
    fact_key = _field_sql(fact, fact["fields"][key])
    attr_key = _field_sql(attr, attr["fields"][key])
    cost_ref = _field_sql(fact, cost)
    amount_ref = _field_sql(attr, amount)
    join = ""
    dimension_ok = "1"
    if dim:
        left, right = [_field_sql(t, dim_keys[t["alias"]]) for t in (fact, dim)]
        join = f" JOIN {_reference(dim)} ON {left} = {right}"
        # A dimension with multiple labels for the same key cannot prove an exact scope.
        dimension_ok = f"NOT EXISTS (SELECT 1 FROM {_reference(dim)} GROUP BY {right} HAVING COUNT(*) > 1)"
        if brand := scope.get("brand_binding"):
            if _same_binding((dim, brand["column"]), brand):
                brand_ref = _field_sql(dim, brand["column"])
                dimension_ok += (f" AND NOT EXISTS (SELECT 1 FROM {_reference(fact)} LEFT{join}"
                                 f" WHERE {right} IS NULL OR {brand_ref} IS NULL)")
    sql = f"""WITH cohort AS (
    SELECT {fact_key} AS cohort_key, {cost_ref} AS spend
    FROM {_reference(fact)}{join} WHERE {where}
), credits AS (
    SELECT {attr_key} AS cohort_key, SUM({amount_ref}) AS revenue,
           SUM(CASE WHEN typeof({amount_ref}) IN ('integer', 'real') THEN 0 ELSE 1 END) AS bad_rows
    FROM {_reference(attr)} WHERE {_field_sql(attr, window['column'])} = ?
      AND {attr_key} IN (SELECT cohort_key FROM cohort) GROUP BY {attr_key}
)
SELECT COUNT(*) AS base_rows, COUNT(DISTINCT c.cohort_key) AS unique_keys, {dimension_ok} AS dimension_ok,
       COUNT(CASE WHEN typeof(c.spend) IN ('integer', 'real') THEN 1 END) AS valid_spend,
       SUM(CASE WHEN (r.revenue IS NULL AND c.spend <> 0) OR r.bad_rows > 0 THEN 1 ELSE 0 END) AS missing_revenue,
       SUM(r.revenue) AS attributed_revenue, SUM(c.spend) AS ad_spend
FROM cohort c LEFT JOIN credits r ON r.cohort_key = c.cohort_key"""
    return RatioProof(sql, (*parameters, window["value"]),
                      {"attributed_revenue": {**_source(attr, amount), "join_key": attr["fields"][key],
                                              "window": window["value"]},
                       "ad_spend": {**_source(fact, cost), "join_key": fact["fields"][key]}}, True)


def _month_endpoints(months):
    year, month = map(int, months[-1].split("-"))
    exclusive = f"{year + (month == 12):04d}-{month % 12 + 1:02d}"
    return months[0], exclusive


def _monthly_predicates(tokens, active, date_field, scope):
    """Confirm the monthly request independently; equivalents use only fixed SQL forms."""
    months = scope["monthly_span"]
    start, after = _month_endpoints(months)
    boundaries, observed_months, scalars = [], [], []
    for part in _split(tokens, "and"):
        text = _words(part)
        bound = DATE_BOUND.fullmatch(text)
        month_list = MONTH_LIST.fullmatch(text)
        if bound:
            if _column(bound[2], active) != date_field:
                return None
            boundaries.append((bound[1].casefold(), bound[3].replace(" ", ""), bound[4]))
        elif month_list:
            if observed_months or _column(month_list[1], active) != date_field:
                return None
            observed_months = [value.strip() for value in month_list[2].split(",")]
        else:
            scalars.append(part)
    scoped = {**scope, "period": None}
    verified = _filters([token for i, p in enumerate(scalars) for token in (["and"] if i else []) + p],
                        active, scoped, window=False)
    if not verified or len(scalars) != int(bool(scope.get("brand_binding"))):
        return None
    date = _field_sql(*date_field)
    if not boundaries and sorted(observed_months) == [f"'{month}'" for month in months]:
        condition = f"business_month({date}) IN ({', '.join('?' for _ in months)})"
        periods = tuple(months)
    elif not observed_months and len(boundaries) == 2:
        choices = {("date", ">=", start + "-01"), ("date", "<", after + "-01")}
        inclusive = {("month", ">=", start), ("month", "<=", months[-1])}
        exclusive = {("month", ">=", start), ("month", "<", after)}
        if set(boundaries) == choices:
            condition = f"business_date({date}) >= ? AND business_date({date}) < ?"
            periods = (start + "-01", after + "-01")
        elif set(boundaries) in (inclusive, exclusive):
            condition = f"business_month({date}) IN ({', '.join('?' for _ in months)})"
            periods = tuple(months)
        else:
            return None
    else:
        return None
    return condition, periods, verified[0], verified[1]


def _monthly(tokens, tables, scope):
    if not scope.get("monthly_span") or scope.get("entity"):
        return None
    select = _select(tokens)
    if set(select) - {"select", "from", "where", "group", "order"} or not {"where", "group"} <= set(select):
        return None
    joined = _joined(select.get("from", []), tables, 2)
    if not joined:
        return None
    active, edges = joined
    fact = active[0]
    fields = _projections(select)
    names = ("metric_numerator", "metric_denominator")
    if set(fields) != {"month", *names, "metric_value"} or len(_split(select["select"], ",")) != 4:
        return None
    operands = [_operand(fields[name], active) for name in names]
    date_expr = re.fullmatch(rf"business_month \( ({REF}) \)", fields["month"], re.I)
    date = _column(date_expr[1], active) if date_expr else None
    grouping = _words(select["group"][1:]).casefold()
    if (not date or date[0] != fact or set(fact["fields"]) & set(scope["calendar_fields"]) != {date[1].casefold()}
            or not select["group"] or select["group"][0].casefold() != "by"
            or grouping not in {"month", fields["month"].casefold()}
            or None in operands or operands[0] == operands[1] or any(t != fact for t, _ in operands)
            or not _registered_fields(operands, scope["registered_ratio"])):
        return None
    predicates = _monthly_predicates(select["where"], active, date, scope)
    if not predicates:
        return None
    period_sql, period_params, entity_sql, entity_params = predicates
    join_sql, dimension_ok = "", "1"
    if edges:
        dim = active[1]
        brand = scope.get("brand_binding")
        if not brand or not _same_binding((dim, brand["column"]), brand) or fact["schema"] != dim["schema"]:
            return None
        edge, = edges
        keys = {table: column for _, table, column in edge}
        possible = {c for c in fact["fields"].keys() & dim["fields"].keys()
                    if c == "sku" or normalize_column(c).endswith((" id", " key", " code"))}
        if possible != {keys[fact["table"]].casefold()}:
            return None
        left, right = (_field_sql(t, keys[t["table"]]) for t in (fact, dim))
        join_sql = f" JOIN {_reference(dim)} ON {left} = {right}"
        brand_ref = _field_sql(dim, brand["column"])
        dimension_ok = (f"NOT EXISTS (SELECT 1 FROM {_reference(dim)} GROUP BY {right} HAVING COUNT(*) > 1) "
                        f"AND NOT EXISTS (SELECT 1 FROM {_reference(fact)} LEFT{join_sql} WHERE {period_sql} "
                        f"AND ({right} IS NULL OR {brand_ref} IS NULL))")
    numerator, denominator = (_field_sql(*operand) for operand in operands)
    sql = (f"SELECT business_month({_field_sql(*date)}) AS month, SUM({numerator}) AS metric_numerator, "
           f"SUM({denominator}) AS metric_denominator, COUNT(*) AS cohort_rows, "
           f"COUNT(CASE WHEN typeof({numerator}) IN ('integer','real') THEN 1 END) AS valid_numerator, "
           f"COUNT(CASE WHEN typeof({denominator}) IN ('integer','real') THEN 1 END) AS valid_denominator, "
           f"{dimension_ok} AS dimension_ok FROM {_reference(fact)}{join_sql} "
           f"WHERE {period_sql} AND {entity_sql} GROUP BY month ORDER BY month")
    return RatioProof(sql, (*period_params, *period_params, *entity_params) if edges else (*period_params, *entity_params),
                      {name: _source(*operand) for name, operand in zip(names, operands)}, monthly=True)


def attest_ratio(sql, sources, schema, scope):
    if scope.get("brand_unverified") or scope.get("registered_ratio") == "ambiguous":
        return None
    definition = get_metric(scope.get("registered_ratio") or "roi")
    if not definition.shared_input_scope:
        return None
    tables = {(info["alias"].casefold(), name.casefold()): {"source_id": source.get("data_source_id"),
               "schema": info["alias"], "table": name, "fields": {column.casefold(): column for column, _ in columns}}
              for source, info in zip(sources, schema) for name, columns in info["tables"].items()}
    tokens = [token[0] for token in _tokens(sql)]
    if tokens[-1:] == [";"]:
        tokens.pop()
    if not tokens or ";" in tokens:
        return None
    if tokens[0].casefold() == "with" and scope.get("ratio"):
        return _cross(tokens, tables, scope)
    if tokens[0].casefold() != "select":
        return None
    names = ("attributed_revenue", "ad_spend") if scope.get("ratio") else ("metric_numerator", "metric_denominator")
    if scope.get("monthly_span"):
        return _monthly(tokens, tables, scope)
    return _direct(sql, tokens, tables, scope, names)


def compiled_result(scope, rows):
    count, keys, dimension_ok, valid_spend, missing_revenue, income, spend = rows[0]
    if not count or keys != count or not dimension_ok:
        return [(None, None, None)]
    if valid_spend != count or spend is None or not isfinite(spend):
        spend = None
    if missing_revenue or income is None or not isfinite(income):
        income = None
    value = None
    if income is not None and spend not in (None, 0):
        value = income / spend if scope["ratio"] == "roas" else (income - spend) / spend
        if not isfinite(value):
            value = None
    return [(income, spend, value)]


def monthly_result(scope, rows):
    scale = get_metric(scope["registered_ratio"]).scale
    result = []
    for month, n, d, size, n_count, d_count, dimension_ok in rows:
        if not dimension_ok:
            continue
        n = n if n_count == size and n is not None and isfinite(n) else None
        d = d if d_count == size and d is not None and isfinite(d) else None
        value = (n / d) * scale if n is not None and d not in (None, 0) else None
        result.append((month, n, d, value if value is not None and isfinite(value) else None))
    return result


def verified_direct_rows(scope, columns, rows):
    """Keep only complete numeric operands; a SUM alone can hide missing rows."""
    operands = ("attributed_revenue", "ad_spend", "return_ratio") if scope["ratio"] else (
        "metric_numerator", "metric_denominator", "metric_value")
    labels = [column.casefold() for column in columns]
    indexes = [labels.index(name) if name in labels else None for name in operands]
    result = []
    for row in rows:
        values = list(row[:-3])
        count, *valid = row[-3:]
        incomplete = False
        for index, filled in zip(indexes, valid):
            if index is not None and (filled != count or (values[index] is not None and
                                      (type(values[index]) not in (int, float) or not isfinite(values[index])))):
                values[index] = None
                incomplete = True
        if incomplete and indexes[-1] is not None:
            values[indexes[-1]] = None
        result.append(tuple(values))
    return columns[:-3], result
