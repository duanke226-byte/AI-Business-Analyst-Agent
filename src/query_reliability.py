"""Conservative query repair: keep the SQL scope and change only verified tokens."""
import re
import sqlite3
from time import monotonic

from src.business_semantics import ALIASES, match_field
from src.exceptions import QueryExecutionError, QueryRejectedError
from src.query_engine import execute_read_query_with_columns, quote_identifier
from src.query_semantics import AMOUNT_CONCEPTS, CATEGORY_CONCEPTS, business_date, resolve_field, semantic_columns
from src.result_status import result_status

_TOKEN = re.compile(r"""--[^\n]*|/\*[\s\S]*?\*/|'(?:''|[^'])*'|"(?:""|[^"])*"|`[^`]*`|\[[^\]]*\]|\w+|[^\s]""")
QUERY_SECONDS = 8


def query_diagnostic(error, retries=0):
    """Keep only an allowlisted SQLite code and a concrete recovery action."""
    cause = error.__cause__ if isinstance(error.__cause__, sqlite3.Error) else error
    code = getattr(cause, "sqlite_errorcode", None)
    if isinstance(error, QueryRejectedError) or code in {sqlite3.SQLITE_AUTH, sqlite3.SQLITE_PERM, sqlite3.SQLITE_READONLY}:
        stage, message = "安全校验拒绝", "请使用当前会话授权的表和只读查询。"
        outcome = result_status("NOT_RUN", reason="QUERY_REJECTED")
    elif code == sqlite3.SQLITE_INTERRUPT:
        stage, message = "执行超时", "请缩小期间或减少分组后重试。"
        outcome = result_status("FAILED", reason="QUERY_TIME_LIMIT")
    else:
        stage = "SQL 执行失败"
        message = ("请核对源表字段、筛选条件和年月口径。" if code == sqlite3.SQLITE_ERROR
                   else "请检查数据源能否读取后重试。")
        outcome = result_status("FAILED", reason="QUERY_FAILED")
    return {"stage": stage, "action": message, "retries": retries,
            "sqlite_code": code if isinstance(code, int) else None, "result_status": outcome}


def _tokens(sql):
    return [m for m in _TOKEN.finditer(sql) if not m[0].startswith(("--", "/*"))]


def _identifier(token):
    if token.startswith('"'):
        return token[1:-1].replace('""', '"')
    if token.startswith(("`", "[")):
        return token[1:-1]
    return token


def sql_features(sql):
    words = {token[0].casefold() for token in _tokens(sql)}
    return [label for name, label in (("with", "公共表表达式"), ("join", "跨表连接"), ("where", "条件筛选"),
                                      ("group", "分组"), ("sum", "求和"), ("count", "计数"),
                                      ("order", "排序"), ("limit", "行数限制")) if name in words]


def query_intent_evidence(sql, schema, sources, task=None):
    """Persist what a general NL2SQL execution proves without inferring missing semantics."""
    tokens = _tokens(sql)
    words = [t[0].casefold() for t in tokens]
    relations = {(info["alias"].casefold(), name.casefold()): (source["data_source_id"], name)
                 for info, source in zip(schema, sources) for name in info["tables"]
                 if source.get("data_source_id") is not None}
    used = []
    for i in range(len(tokens) - 3):
        if words[i] in {"from", "join"} and words[i + 2] == ".":
            key = tuple(_identifier(tokens[j][0]).casefold() for j in (i + 1, i + 3))
            entry = relations.get(key)
            if entry and entry not in used:
                used.append(entry)
    # Record only outer clauses; nested SQL remains available in the saved statement.
    clauses = {}
    depth = 0
    for i, word in enumerate(words):
        depth += (word == "(") - (word == ")")
        if depth == 0 and word in {"where", "group", "having", "order", "limit", "union", "except", "intersect", ";"}:
            clauses.setdefault(word, i)

    def expression(clause, skip):
        if clause not in clauses:
            return None
        first = clauses[clause] + skip
        last = min((index for index in clauses.values() if index > clauses[clause]), default=len(tokens))
        return sql[tokens[first].start():tokens[last - 1].end()].strip() if first < last else None

    year, month = (task["month"].split("-") if task and task.get("month") else (None, None))
    values = task["values"] if task else {}
    return {
        "version": "sql", "sources": [{"source_id": sid, "table": table} for sid, table in used],
        "metric": task["concept"] if task else None, "metric_column": values.get("column"),
        "dimensions_sql": expression("group", 2), "filters_sql": expression("where", 1),
        "year": int(year) if year else None, "month": int(month) if month else None,
        "month_basis": task.get("month_basis") if task else None,
        "currency": values.get("currency"), "multiplier": values.get("multiplier"),
    }


def _sql_literal(value):
    return "'" + value.replace("'", "''") + "'"


def confirmed_task_matches(sql, task):
    tokens = [t[0] for t in _tokens(sql)]
    names = {_identifier(t).casefold() for t in tokens if not t.startswith("'")}
    column = task["values"].get("column")
    if task["alias"].casefold() not in names or task["table"].casefold() not in names:
        return False
    if column and (column.casefold() not in names or any(
            candidate.casefold() in names for candidate in task["fields"] if candidate != column)):
        return False
    if not task["month"]:
        return True
    words = [t.casefold() for t in tokens]
    return ("where" in words and _sql_literal(task["month"]) in tokens[words.index("where") + 1:])


def reusable_month_scope(sql, month):
    """Only inherit a previous scope when its entire WHERE is one month equality."""
    tokens = [t[0] for t in _tokens(sql)]
    words = [t.casefold() for t in tokens]
    if words.count("select") != 1 or {"join", "having", "union", "except", "intersect"} & set(words):
        return False
    if "where" not in words:
        return False
    start = words.index("where") + 1
    end = next((i for i in range(start, len(tokens)) if words[i] in {"group", "order", ";"}), len(tokens))
    where = tokens[start:end]
    return (len(where) in {6, 8} and where[0].casefold() == "business_month"
            and where[1] == "(" and where[-3:] == [")", "=", _sql_literal(month)])


def _replace(sql, edits):
    for start, end, value in sorted(edits, reverse=True):
        sql = sql[:start] + value + sql[end:]
    return sql


def complete_sql(sql):
    """Drop a model-added numeric display limit from the final SELECT only."""
    depth = 0
    tokens = _tokens(sql)
    for index, token in enumerate(tokens):
        depth += (token[0] == "(") - (token[0] == ")")
        if depth == 0 and token[0].casefold() == "limit":
            tail = [t[0] for t in tokens[index + 1:]]
            if tail[-1:] == [";"]:
                tail.pop()
            if len(tail) == 1 and tail[0].isascii() and tail[0].isdecimal():
                return sql[:token.start()].rstrip(), any(t[0].casefold() == "limit" for t in tokens[:index])
            return sql, True
    return sql, any(t[0].casefold() == "limit" for t in tokens)


def amount_conflict(question, sql, sources, schema):
    """Reject a clear substitution of one monetary concept for a different one."""
    requested = {concept for concept in AMOUNT_CONCEPTS
                 if any(re.search(rf"(?<![a-z0-9_]){re.escape(label)}(?![a-z0-9_])", question.casefold())
                        for label in (concept, *ALIASES[concept]) if label != "cost")}
    if len(requested) != 1:
        return False
    names = {_identifier(t[0]).casefold() for t in _tokens(sql) if not t[0].startswith("'")}
    used = {concept for source, info in zip(sources, schema)
            for table, columns in info["tables"].items() if table.casefold() in names
            for concept in AMOUNT_CONCEPTS
            if any(c.actual_column.casefold() in names for c in
                   match_field(concept, semantic_columns(source, table, columns)).candidates)}
    return bool(used and used.isdisjoint(requested))


def month_scope_needs_confirmation(question, sql, sources, schema):
    if not re.search(r"\b(?:19|20)\d{2}[-/年]\s*(?:0?[1-9]|1[0-2])(?:月(?!\s*\d)|(?=$|[^\d/-]))|月份", question):
        return False
    pair = bool(re.search(r"CY\s*[/+与和、]\s*MM", question, re.I))
    full = bool(re.search(r"按.{0,6}(?:年月列|日期列|月份字段|月份列)", question, re.I))
    tokens = [t[0] for t in _tokens(sql)]
    identifiers = {_identifier(t).casefold() for t in tokens if not t.startswith("'")}
    words = [t.casefold() for t in tokens]
    predicate = tokens[words.index("where") + 1:] if "where" in words else []
    years = {"cy", "年份", "year"}
    numbers = {"mm", "月", "month number"}
    dates = {"月份", "年月", "month", "year month", "日期", "date"}
    for source, info in zip(sources, schema):
        for table, columns in info["tables"].items():
            if table.casefold() not in identifiers:
                continue
            mapping = {f.actual_column.casefold(): f.normalized_column
                       for f in semantic_columns(source, table, columns)}
            labels = set(mapping.values())
            if labels & years and labels & numbers and labels & dates:
                if pair == full or any(t.casefold() in {"or", "coalesce", "ifnull"} for t in predicate):
                    return True
                relevant = set()
                for i in range(len(predicate) - 3):
                    if predicate[i].casefold() != "business_month" or predicate[i + 1] != "(":
                        continue
                    closing = next((j for j in range(i + 2, len(predicate)) if predicate[j] == ")"), None)
                    if closing is None:
                        continue
                    args = {mapping.get(_identifier(t).casefold()) for t in predicate[i + 2:closing]}
                    if args & years and args & numbers:
                        relevant.add("pair")
                    elif args & dates:
                        relevant.add("full")
                return relevant != ({"pair"} if pair else {"full"})
    return False


def _repair(sql, sources, schema, error=None):
    tokens = _tokens(sql)
    words = [t[0].casefold() for t in tokens]
    if not words or words[0] != "select" or words.count("select") != 1 or words.count("from") != 1:
        return sql
    if {"join", "union", "intersect", "except", "or", "not", "is"}.intersection(words):
        return sql
    i = words.index("from") + 1
    if len(words) < i + 3 or words[i + 1] != ".":
        return sql
    if len(words) > i + 3 and words[i + 3] not in {"where", "order", "group", "limit", ";"}:
        return sql
    alias, table = _identifier(tokens[i][0]), _identifier(tokens[i + 2][0])
    entry = next(((source, info["tables"][table]) for source, info in zip(sources, schema)
                  if info["alias"] == alias and table in info["tables"]), None)
    if entry is None:
        return sql
    fields = semantic_columns(entry[0], table, entry[1])
    columns = {col.actual_column.casefold(): col.actual_column for col in fields}
    if error is not None:
        missing = re.fullmatch(r"no such column: ([\w]+)", str(error), re.IGNORECASE)
        if not missing or missing[1].casefold() in columns:
            return sql
        actual = resolve_field(missing[1], fields)
        matches = [j for j, tok in enumerate(tokens) if words[j] == missing[1].casefold()
                   and (j == 0 or words[j - 1] not in {"as", "."})]
        if actual and len(matches) == 1:
            token = tokens[matches[0]]
            return _replace(sql, [(token.start(), token.end(), quote_identifier(actual))])
        return sql
    if "where" not in words:
        return sql
    dimensions = {match_field(concept, fields).actual_column for concept in CATEGORY_CONCEPTS}
    date_column = match_field("date", fields).actual_column
    start = words.index("where") + 1
    end = next((j for j in range(start, len(words)) if words[j] in {"order", "group", "limit", ";"}), len(words))
    edits = []
    for j in range(start, end):
        if (date_column and j + 2 < end and words[j - 1] in {"where", "and"}
                and columns.get(_identifier(tokens[j][0]).casefold()) == date_column
                and words[j + 1] == "=" and words[j + 2].startswith("'")
                and (j + 3 == end or words[j + 3] == "and")):
            normalized = business_date(tokens[j + 2][0][1:-1])
            if normalized:
                edits.extend(((tokens[j].start(), tokens[j].end(), f"business_date({tokens[j][0]})"),
                              (tokens[j + 2].start(), tokens[j + 2].end(), _sql_literal(normalized))))
        if (j + 4 < end and words[j - 1] in {"where", "and"} and words[j] == "date"
                and words[j + 1] == "(" and words[j + 3] == ")"
                and words[j + 4] in {"=", "<", ">", "between"}):
            column = columns.get(_identifier(tokens[j + 2][0]).casefold())
            if column is not None and column == date_column:
                edits.append((tokens[j].start(), tokens[j].end(), "business_date"))
        if j + 2 >= end or words[j + 1] != "=" or not words[j + 2].startswith("'"):
            continue
        column = columns.get(_identifier(tokens[j][0]).casefold())
        if column is None or column not in dimensions or words[j - 1] not in {"where", "and"}:
            continue
        if j + 3 < end and words[j + 3] != "and":
            continue
        scope = ", ".join(map(_sql_literal, (alias, table, column)))
        for tok in (tokens[j], tokens[j + 2]):
            edits.append((tok.start(), tok.end(), f"business_category({tok[0]}, {scope})"))
    return _replace(sql, edits)


def _repair_compound_order(sql, cause):
    if (getattr(cause, "sqlite_errorcode", None) != sqlite3.SQLITE_ERROR
            or not re.fullmatch(r"\d+(?:st|nd|rd|th) ORDER BY term does not match any column in the result set",
                                str(cause), re.I)):
        return sql
    tokens = _tokens(sql)
    if not tokens:
        return sql
    depth = 0
    compound = False
    for i, token in enumerate(tokens):
        word = token[0].casefold()
        depth += (word == "(") - (word == ")")
        if depth != 0:
            continue
        if word in {"union", "intersect", "except"}:
            compound = True
        if (compound and word == "order" and i + 1 < len(tokens) and tokens[i + 1][0].casefold() == "by"
                and all(item[0] != ";" for item in tokens[:-1])):
            # Keep set operations, projections, parameters and final ORDER/LIMIT intact.
            return f"SELECT * FROM (\n{sql[:token.start()]}\n) AS compound_result\n{sql[token.start():]}"
    return sql


def run_query(conn, sql, sources, schema, *, exact_values=False, diagnostics=None, validate=None, parameters=()):
    """Ground eligible predicates and retry a verified column error at most once."""
    deadline = monotonic() + QUERY_SECONDS
    conn.set_progress_handler(lambda: monotonic() >= deadline, 2000)
    retries = 0
    attempted = sql
    try:
        grounded = attempted = sql if exact_values else _repair(sql, sources, schema)
        try:
            rows, columns, truncated = execute_read_query_with_columns(conn, grounded, parameters)
        except QueryExecutionError as exc:
            cause = exc.__cause__
            if getattr(cause, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                raise
            repaired = _repair(grounded, sources, schema, cause)
            if repaired == grounded:
                repaired = _repair_compound_order(grounded, cause)
            if repaired == grounded or (validate is not None and not validate(repaired)):
                raise
        else:
            return grounded, rows, columns, truncated, grounded != sql
        retries = 1
        attempted = repaired
        rows, columns, truncated = execute_read_query_with_columns(conn, repaired, parameters)
        return repaired, rows, columns, truncated, True
    except (QueryExecutionError, QueryRejectedError) as error:
        error.diagnostic = query_diagnostic(error, retries)
        if isinstance(error, QueryExecutionError):
            error.failed_query = {"sql": attempted, "parameters": list(parameters)}
        raise
    finally:
        if diagnostics is not None:
            diagnostics["retries"] = retries
        conn.set_progress_handler(None, 0)
