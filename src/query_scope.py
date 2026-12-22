"""Conservative scope confirmation for ordinary business queries."""
import re
from math import isclose, isfinite
from time import monotonic

from src.exceptions import QueryExecutionError, QueryRejectedError
from src.business_semantics import match_field
from src.metric_registry import METRICS
from src.query_engine import quote_identifier, read_query_cursor
from src.query_reliability import _identifier, _sql_literal, _tokens
from src.query_semantics import semantic_columns
from src.result_status import result_status

YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
MONTH_NAME = re.compile(r"(?<!\d)(1[0-2]|0?[1-9]|十二|十一|十|[一二三四五六七八九])\s*月")
MONTHS = dict(zip("一 二 三 四 五 六 七 八 九 十 十一 十二".split(), range(1, 13)))
EN_MONTH = re.compile(r"\b(" + "|".join(
    "January February March April May June July August September October November December".split()) + r")\b", re.I)
EN_MONTHS = {name.casefold(): index for index, name in enumerate(
    "January February March April May June July August September October November December".split(), 1)}
EXPLICIT_PERIOD = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*[-/]\s*(0?[1-9]|1[0-2])(?!\d)")
MONTH_ENDPOINT = r"((?:19|20)\d{2})\s*[-/年]\s*(1[0-2]|0?[1-9])(?:\s*月)?(?![\d/号日])"
MONTH_SPAN = re.compile(MONTH_ENDPOINT + r"\s*(?:到|至|~|～|–|—|\bto\b)\s*" + MONTH_ENDPOINT, re.I)
DAY_SCOPE = re.compile(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|月\s*\d{1,2}\s*[日号]")
RATIO_NAME = r"(?<![a-zA-Z0-9_])(?:ROI|ROAS)(?![a-zA-Z0-9_])"
RETURN = re.compile(r"投产比|投入产出比|投资回报率|广告支出回报率|" + RATIO_NAME
                    + r"|\breturn on (?:investment|ad spend)\b", re.I)
FX_CURRENCY = (r"(?:(?<![A-Za-z])(?:USD|CNY|RMB|EUR|JPY|GBP|HKD|CAD|AUD|CHF|SGD|KRW|INR|NZD)(?![A-Za-z])"
               r"|美元|人民币|欧元|日元|英镑|港币|加元|澳元|瑞郎|新加坡元|韩元|印度卢比|纽元)")
FX = re.compile(r"汇率|跨币种|\bexchange rate\b|(?:折算|换算|转换|统一)(?:成|为|到|至)?\s*" + FX_CURRENCY
                + r"|\bconvert\b.{0,40}\b(?:to|into)\s+" + FX_CURRENCY, re.I)
FX_TIMING = re.compile(r"记账日|交易日|月末|期末|生效日|固定汇率|\d{4}[-/]\d{1,2}[-/]\d{1,2}|rate date", re.I)
FX_RATE = re.compile(r"(?:汇率|exchange rate)\s*(?:为|是|[：:=])\s*\d+(?:\.\d+)?"
                     r"|(?:汇率表|汇率来源)\s*[：:=]\s*\S+|\d\s*[A-Z]{3}\s*=\s*\d+(?:\.\d+)?\s*[A-Z]{3}", re.I)
RATIO_GROUP = re.compile(r"(?:各|每个|分别列出)(?:个)?(?:品牌|产品|渠道|地区|月份|部门)|(?:分|逐)(?:品牌|产品|渠道|组)"
                         r"|按.{1,18}(?:分组|拆分|分别)|\b(?:group(?:ed)? by|per|by (?:brand|product|channel|region|month))\b", re.I)
WINDOW = re.compile(r"(?<!\d)(\d{1,3})\s*(?:天|日(?:归因|窗口)|d\b|days?\b)", re.I)
DEPARTMENT = re.compile(r"([^，。？！,?!]{1,38}?)部门(?:的|(?=成本|预算|费用|支出|收入|销售))"
                        r"|\bdepartment\s+[\"“]?([a-z][a-z0-9 -]{0,34}?)[\"”]?(?=\s+(?:cost|budget|revenue)|[,.!?]|$)",
                        re.I)
DEPARTMENT_NAMES = {"department", "department name", "dept", "dept name", "cost center name", "部门", "部门名称", "成本中心名称"}
DEPARTMENT_IDS = {"department id", "department code", "dept id", "dept code", "cc id", "cost center id",
                  "cost center code", "部门编号", "部门编码", "成本中心编号"}
WINDOW_FIELDS = {"window", "attribution window", "attribution days", "归因窗口", "归因天数"}
PERIOD_FIELDS = {"cy", "mm", "月", "年月", "月份", "日期", "时间", "年", "年份", "期间", "周期"}


def _is_calendar_field(field):
    names = field.normalized_column.split()
    return (field.normalized_column in PERIOD_FIELDS
            or bool(set(names) & {"date", "day", "month", "year", "period"})
            or len(names) > 1 and names[-1] in {"at", "on"})


def _months(question):
    values = {MONTHS.get(item, int(item) if item.isdigit() else None) for item in MONTH_NAME.findall(question)}
    values.update(EN_MONTHS[item.casefold()] for item in EN_MONTH.findall(question))
    return values


def _monthly_span(question):
    if not re.search(r"月度|按月|每月|\bmonthly\b", question, re.I) or DAY_SCOPE.search(question):
        return []
    spans = MONTH_SPAN.findall(question)
    if len(spans) != 1:
        return []
    start_year, start_month, end_year, end_month = map(int, spans[0])
    start = start_year * 12 + start_month - 1
    end = end_year * 12 + end_month - 1
    if not 0 < end - start < 24:
        return []
    return [f"{index // 12:04d}-{index % 12 + 1:02d}" for index in range(start, end + 1)]


def continued_period(question, history):
    """Reuse a stated year only on an explicit continuation of the same month."""
    months = _months(question)
    if YEAR.search(question) or len(months) != 1 or not re.search(r"还是|沿用|仍按|照旧", question):
        return question
    previous = next((item["content"] for item in reversed(history or []) if item["role"] == "user"), "")
    years = set(YEAR.findall(previous))
    if len(years) == 1 and (months == _months(previous) or any(
            int(match[2]) in months for match in EXPLICIT_PERIOD.finditer(previous))):
        return question + "\n沿用上一轮明确年份：" + next(iter(years)) + "年。"
    return question


def _department(question):
    found = DEPARTMENT.search(question)
    if not found:
        return None
    label = found[2] or re.split(r"[年月日，,]", found[1])[-1]
    label = re.sub(r"^(?:请问|请查|查看|查询|统计|计算|比较|汇总|给我|关于|的|the\s+)+", "", label.strip(), flags=re.I)
    label = re.sub(r"(?:的|按|各|所有)$", "", label.strip())
    return label if label and label not in {"各", "所有", "按", "每个", "各个", "全", "分"} else None


def _ratio(question):
    choices = {term.casefold() for term in re.findall(RATIO_NAME, question, re.I)}
    if re.search(r"广告支出回报率|\breturn on ad spend\b", question, re.I):
        choices.add("roas")
    if re.search(r"投资回报率|\breturn on investment\b", question, re.I):
        choices.add("roi")
    return next(iter(choices)) if len(choices) == 1 else None


def registered_ratio(question):
    found = [m.metric_id for m in METRICS.values() if m.metric_id != "roi" and any(
        re.search(r"(?<![a-zA-Z0-9_])" + re.escape(term) + r"(?![a-zA-Z0-9_])", question, re.I)
        for term in (m.metric_id, *m.aliases))]
    return found[0] if len(found) == 1 else "ambiguous" if found else None


def _window_days(value):
    text = str(value).strip()
    match = WINDOW.fullmatch(text) or re.fullmatch(r"(\d{1,3})(?:日)?", text)
    return int(match[1]) if match else None


def _values(conn, relation, columns, predicate="", parameters=(), *, limit=24):
    statement = "SELECT DISTINCT " + ", ".join(map(quote_identifier, columns)) + " FROM " + relation
    if predicate:
        statement += " WHERE " + predicate
    try:
        with read_query_cursor(conn, statement + f" LIMIT {limit}", parameters) as cursor:
            return cursor.fetchall()
    except (QueryExecutionError, QueryRejectedError):
        return []


def _dimensions(sources, schema):
    for source, info in zip(sources, schema):
        for table, columns in info["tables"].items():
            fields = semantic_columns(source, table, columns)
            relation = f'{quote_identifier(info["alias"])}.{quote_identifier(table)}'
            yield info["alias"], table, relation, fields


def _binding(alias, table, field, value):
    return {"alias": alias, "table": table, "column": field, "value": value}


def _exact_value(conn, relation, field, label):
    column = quote_identifier(field)
    rows = _values(conn, relation, [field], f"business_category({column}) = business_category(?)",
                   (label,), limit=2)
    return [row[0] for row in rows]


def _entity_bindings(conn, dimensions, label):
    bindings, suggestions = [], set()
    mapped_codes = set()
    ambiguous = False
    for alias, table, relation, fields in dimensions:
        names = [f.actual_column for f in fields if f.normalized_column in DEPARTMENT_NAMES]
        ids = [f.actual_column for f in fields if f.normalized_column in DEPARTMENT_IDS]
        for field in [*names, *ids]:
            matches = _exact_value(conn, relation, field, label)
            ambiguous |= len(matches) > 1
            for value in matches:
                bindings.append(_binding(alias, table, field, value))
            if not matches:
                suggestions.update(str(row[0]) for row in _values(conn, relation, [field], limit=8)
                                   if row[0] is not None)
        # A label with multiple codes is ambiguous even if its spelling is unique.
        for field in names:
            for code in ids:
                name_column = quote_identifier(field)
                for binding in list(bindings):
                    if (binding["alias"], binding["table"], binding["column"]) != (alias, table, field):
                        continue
                    mapped = _values(conn, relation, [code], f"{name_column} = ?", (binding["value"],), limit=2)
                    mapped_codes.update(str(value).casefold() for value, in mapped if value is not None)
    return ([] if ambiguous or len(mapped_codes) > 1 else bindings), sorted(suggestions)[:8]


def _brand_scope(conn, dimensions, question):
    """Bind a single mentioned brand and its inclusion/exclusion to actual source values."""
    candidates = []
    for alias, table, relation, fields in dimensions:
        field = match_field("brand", fields).actual_column
        if field is None:
            continue
        for value, in _values(conn, relation, [field]):
            if not isinstance(value, str) or not value.strip():
                continue
            term = re.escape(value)
            if value.isascii():
                term = rf"(?<![a-zA-Z0-9_]){term}(?![a-zA-Z0-9_])"
            if re.search(term, question, re.I):
                exclude = re.search(rf"(?:排除|不含|除去|except|excluding)\s*{term}|{term}\s*(?:以外|之外|除外)",
                                    question, re.I)
                candidates.append({**_binding(alias, table, field, value), "operator": "<>" if exclude else "="})
    explicit = re.search(r"以外|之外|除外|排除|不含|(?:只看|仅看|筛选).{0,10}品牌"
                         r"|\b(?:except|excluding)\b|\bbrand\s*[:=]", question, re.I)
    return (candidates[0], False) if len(candidates) == 1 else (None, bool(candidates or explicit))


def inspect_scope(question, sources, schema, conn, prior=None, *, continued=False):
    """Return confirmed scope or a pending request. All candidates are authorized."""
    from src.query_confirmation import source_revision

    months = _months(question)
    years = set(YEAR.findall(question))
    month = next(iter(months)) if len(months) == 1 else None
    period_match = EXPLICIT_PERIOD.search(question)
    label = _department(question)
    is_ratio = bool(RETURN.search(question))
    registered = registered_ratio(question)
    needs_fx = bool(FX.search(prior.get("base_question", question) if prior else question))
    ambiguous_year = months and (not years or len(years) > 1 and re.search(r"还是|或是|或者|\bor\b", question, re.I))
    if not (prior or continued or label or is_ratio or registered or ambiguous_year or needs_fx):
        return None

    revision = source_revision(sources, schema)
    prior = prior if prior and prior["revision"] == revision else {}
    if prior.get("year_choice"):
        years = {prior["year_choice"]}
        period_match = None
    dimensions = list(_dimensions(sources, schema))
    checks = []
    period = None
    daily = DAY_SCOPE.search(question)
    if period_match and not daily and len(years) == 1 and len(months) <= 1:
        period = f"{period_match[1]}-{int(period_match[2]):02d}"
    elif month and not daily and len(years) == 1:
        period = f"{next(iter(years))}-{month:02d}"
    elif ambiguous_year and len(years) != 1:
        checks.append("year")

    ratio = (prior.get("ratio_choice") or _ratio(question)) if is_ratio else None
    if ratio == "roi" and not (prior.get("ratio_choice") or re.search(r"收入\s*[-－−减]|扣除花费|净收益", question)):
        ratio = None
    if is_ratio and ratio is None:
        checks.append("ratio")
    if needs_fx:
        checks.extend(key for key in ("fx_rate", "fx_timing") if not prior.get(key))
    days = {_window_days(match[0]) for match in WINDOW.finditer(question)} if is_ratio else set()
    window_bindings, window_options = [], set()
    entity, entity_options = [], []
    brand, brand_unverified = None, False
    # Proof probes share a short deadline and use only the authorized SQLite connection.
    deadline = monotonic() + 0.6
    conn.set_progress_handler(lambda: int(monotonic() >= deadline), 500)
    try:
        if label:
            effective = prior.get("entity_choice") or label
            entity, entity_options = _entity_bindings(conn, dimensions, effective)
            if not entity:
                checks.append("entity")
        if is_ratio or registered:
            brand, brand_unverified = _brand_scope(conn, dimensions, prior.get("base_question", question))
        if is_ratio:
            for alias, table, relation, fields in dimensions:
                for field in fields:
                    if field.normalized_column not in WINDOW_FIELDS:
                        continue
                    for value, in _values(conn, relation, [field.actual_column]):
                        if (candidate := _window_days(value)) is None:
                            continue
                        window_options.add(candidate)
                        if len(days) == 1 and candidate in days:
                            window_bindings.append(_binding(alias, table, field.actual_column, value))
            if any(f.normalized_column in WINDOW_FIELDS for _, _, _, fields in dimensions for f in fields):
                if not window_bindings:
                    checks.append("window")
    finally:
        conn.set_progress_handler(None, 0)
    return {"kind": "query_scope", "question": question, "base_question": prior.get("base_question", question),
            "revision": revision, "missing": checks,
            "period": period, "ratio": ratio, "department": label, "entity": entity,
            "monthly_span": _monthly_span(prior.get("base_question", question)) if registered else [],
            "registered_ratio": registered, "brand_binding": brand, "brand_unverified": brand_unverified,
            "fx_required": needs_fx, "fx_rate": prior.get("fx_rate"), "fx_timing": prior.get("fx_timing"),
            "ratio_total_required": is_ratio and not RATIO_GROUP.search(prior.get("base_question", question)),
            "calendar_fields": sorted({f.actual_column.casefold() for _, _, _, fields in dimensions
                                       for f in fields if _is_calendar_field(f)}),
            "entity_options": entity_options, "window": window_bindings,
            "window_options": sorted(window_options), "entity_choice": prior.get("entity_choice"),
            "ratio_choice": prior.get("ratio_choice"), "year_choice": prior.get("year_choice")}


def confirmation_response(scope):
    prompts = {
        "year": "请确认年份（例如 2025年）",
        "ratio": "请确认采用 ROAS（归因收入÷花费）还是 ROI（归因收入减花费后÷花费）",
        "fx_rate": "请提供适用的原币兑目标币种汇率及来源",
        "fx_timing": "请确认汇率的折算时点（例如记账日或月末）",
        "window": "请确认归因窗口"
                  + (f"（授权表候选：{', '.join(map(str, scope['window_options']))} 天）"
                     if scope["window_options"] else "（授权表尚无可验证候选）"),
        "entity": f"请确认「{scope['department']}」在授权表里的确切部门名称或编码"
                  + (f"（候选：{', '.join(scope['entity_options'])}）" if scope["entity_options"] else ""),
    }
    return "。".join(prompts[key] for key in scope["missing"]) + "。", None, False, {
        "task_pending": scope, "result_status": result_status("NOT_RUN", reason="NEEDS_CONFIRMATION")}


def apply_scope_reply(scope, text):
    """Accept explicit choices and retain earlier confirmations on the same question."""
    clean = text.strip().strip("。！! ")
    if not clean or re.search(r"还是|或是|是否|不要|不是|不确认|[?？]", clean):
        return None
    previous = dict(scope)
    updated = False
    for key in scope["missing"]:
        if key == "year" and len(set(YEAR.findall(clean))) == 1:
            previous["year_choice"] = YEAR.search(clean)[0]
            updated = True
        elif key == "ratio" and _ratio(clean):
            previous["ratio_choice"] = _ratio(clean)
            updated = True
        elif key == "window" and len({m[1] for m in WINDOW.finditer(clean)}) == 1:
            updated = True
        elif key == "fx_rate" and FX_RATE.search(clean):
            previous[key] = clean
            updated = True
        elif key == "fx_timing" and FX_TIMING.search(clean):
            previous[key] = clean
            updated = True
        elif key == "entity":
            choice = re.fullmatch(r"(?:(?:确认|选择|使用|用)?(?:部门)?(?:编码|名称)(?:为|是|[:：=])?\s*)?([\w\-\u4e00-\u9fff]{1,32})",
                                  clean)
            if choice and (re.search(r"编码|名称", clean) or clean in scope["entity_options"]):
                previous["entity_choice"] = choice[1]
                updated = True
    if not updated:
        return None
    return scope["question"] + "\n用户确认：" + clean + "。", previous


def scope_prompt(scope):
    conditions = []
    if scope["period"]:
        conditions.append("WHERE 中使用真实日期列的 business_month(...) 等于 " + repr(scope["period"]))
    for key in ("entity", "window"):
        if scope[key]:
            options = ", ".join(f"{x['alias']}.{x['table']}.{x['column']} = {x['value']!r}" for x in scope[key])
            conditions.append(f"筛选须采用已核实的原值之一：{options}")
    if scope["ratio"]:
        formula = "归因收入 / 花费" if scope["ratio"] == "roas" else "(归因收入 - 花费) / 花费"
        conditions.append(f"按 {formula} 计算。输出未舍入的 return_ratio，并同时输出对应的 attributed_revenue、ad_spend")
        if scope["ratio_total_required"]:
            conditions.append("交付范围内整体比率，只输出一行汇总的三个字段。分项比率不可替代整体比率")
        conditions.append("单表用同一 SELECT 对两项输入直接 SUM。跨表请将收入 SUM 和花费 SUM 各放在独立 CTE，"
                          "以拥有日期和花费的明细作为花费 CTE 主表。品牌条件写在花费 CTE 的 WHERE 中，"
                          "可通过共享键 INNER JOIN 品牌表，归因表用窗口过滤")
    elif scope.get("registered_ratio") in METRICS:
        metric = METRICS[scope["registered_ratio"]]
        conditions.append(f"用同一张表和同一组 WHERE 条件计算 {metric.display_name}。"
                          f"直接 SUM 对应 {metric.required_concepts[0]} 和 {metric.required_concepts[1]} 的字段，"
                          "分别命名 metric_numerator 和 metric_denominator，派生数值命名 metric_value")
        if scope.get("monthly_span"):
            conditions.append("用明细日期 business_month(...) AS month 分组；月份范围可用明确的月份 IN 列表，"
                              "或同一日期字段的 business_date 闭开区间。品牌维表仅按单个已核实的共同键连接")
    return "。".join(conditions)


def scope_notice(scope):
    if not scope:
        return ""
    notes = []
    if scope["period"]:
        notes.append(f"月份 {scope['period']}")
    if scope["ratio"]:
        notes.append("ROAS = 归因收入 ÷ 花费" if scope["ratio"] == "roas"
                     else "ROI =（归因收入 − 花费）÷ 花费")
        if len(days := {_window_days(item["value"]) for item in scope["window"]}) == 1:
            notes.append(f"归因窗口 {next(iter(days))} 天")
    return "\n\n采用口径 · " + "；".join(notes) + "。" if notes else ""


def sql_matches_scope(sql, scope):
    if not scope:
        return True
    tokens = [match[0] for match in _tokens(sql)]
    words = [_identifier(token).casefold() for token in tokens]
    # Confirmed scope supports conjunctive equalities. More complex predicates need
    # review instead of a guess about OR, negation or a set-operation branch.
    has_limits = scope["period"] or scope["entity"] or scope["window"]
    if has_limits and (set(words) & {"or", "not", "union", "except", "intersect"}):
        return False
    # Limit proof to WHERE clauses, including WHERE clauses inside a CTE.
    filters = set()
    depth = 0
    clauses = []
    for i, word in enumerate(words):
        depth += (word == "(") - (word == ")")
        clauses = [level for level in clauses if level <= depth]
        if word in {"group", "having", "order", "limit", "select"} and depth in clauses:
            clauses.remove(depth)
        if clauses:
            filters.add(i)
        if word == "where":
            clauses.append(depth)
    if scope["period"]:
        dates = set(re.findall(r"(?<!\w)\d{4}-\d{2}(?!\d)", " ".join(token for token in tokens if token.startswith("'"))))
        calendar_fields = set(scope["calendar_fields"])
        if dates != {scope["period"]} or not any(
            i in filters and words[i] == "business_month" and tokens[i + 1] == "(" and
            any(tokens[j:j + 3] == [")", "=", _sql_literal(scope["period"])]
                    and _calendar_references(tokens[i + 2:j], calendar_fields)
                    for j in range(i + 2, min(len(tokens), i + 9))) for i in range(len(tokens) - 2)
        ):
            return False
    for key in ("entity", "window"):
        bindings = scope[key]
        if not bindings:
            continue
        columns = {item["column"].casefold() for item in bindings}
        accepted = {(item["column"].casefold(), _sql_literal(item["value"]) if isinstance(item["value"], str)
                     else str(item["value"])) for item in bindings}
        # Inspect every equality with the known field. An extra conflicting scope is unsafe.
        observed = {(words[i], tokens[i + 2]) for i in range(len(tokens) - 2)
                    if i in filters and words[i] in columns and tokens[i + 1] == "="
                    and (tokens[i + 2].startswith("'") or tokens[i + 2].isdigit())}
        if not observed or not observed <= accepted:
            return False
    return True


def _calendar_references(tokens, fields):
    if tokens.count(",") > 1:
        return False
    split = tokens.index(",") if "," in tokens else len(tokens)
    arguments = (tokens[:split], tokens[split + 1:]) if split < len(tokens) else (tokens,)
    return all((len(parts) == 1 or len(parts) == 3 and parts[1] == ".")
               and not parts[-1].startswith("'") and _identifier(parts[-1]).casefold() in fields
               for parts in arguments)


def ratio_matches_scope(scope, columns, rows):
    if not scope or not (scope["ratio"] or scope.get("registered_ratio")) or not rows:
        return True
    names = [column.casefold() for column in columns]
    needed = (("attributed_revenue", "ad_spend", "return_ratio") if scope["ratio"] else
              ("metric_numerator", "metric_denominator", "metric_value"))
    scale = METRICS[scope["registered_ratio"]].scale if not scope["ratio"] else 1
    if any(names.count(name) != 1 for name in needed):
        return False
    indexes = [names.index(name) for name in needed]
    for row in rows:
        income, spend, ratio = (row[i] for i in indexes)
        if income is None or spend is None or spend == 0:
            if ratio is not None:
                return False
            continue
        if any(type(value) not in {int, float} or not isfinite(value) for value in (income, spend, ratio)):
            return False
        expected = (income - spend) / spend if scope["ratio"] == "roi" else income / spend * scale
        if not isclose(ratio, expected, abs_tol=1e-9, rel_tol=0):
            return False
    return True


def ratio_delivery_missing(scope, sql, columns, rows, truncated):
    if not scope or not scope.get("ratio_total_required") or not rows:
        return False
    operands = {"attributed_revenue", "ad_spend", "return_ratio"}
    if len(rows) != 1 or truncated or set(map(str.casefold, columns)) != operands:
        return True
    tokens = [token[0].casefold() for token in _tokens(sql)]
    depth = 0
    for index, token in enumerate(tokens):
        depth += (token == "(") - (token == ")")
        if token in {"limit", "offset"} or (depth == 0 and tokens[index:index + 2] == ["group", "by"]):
            return True
    return False
