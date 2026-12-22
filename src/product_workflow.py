"""Conversation-scoped product resolution, clarification and continuation."""
from contextlib import closing
import copy
import re

from src.exceptions import ProductScopeError
from src.product_analysis import coverage, execute, scope_metadata, selected_pairs, set_deadline
from src.product_names import find_products, name_key, relation
from src.query_confirmation import FULL, PAIR, amount_concept, named_fields, source_revision
from src.query_engine import build_multi_source_connection, build_schema_info, quote_identifier
from src.result_status import result_status

_Y = re.compile(r"(?<![a-z0-9])(?:fy|y)\s*([0-9]{2}|[0-9]{4})(?![0-9])", re.I)
_MONTH_RANGE = re.compile(r"((?:19|20)\d{2})\s*[-年/]\s*(0?[1-9]|1[0-2])\s*月?\s*(?:至|到|—|–|~|～|-)\s*"
                          r"(?:(19\d{2}|20\d{2})\s*[-年/]\s*)?(0?[1-9]|1[0-2])(?:\s*月)?(?![\d日])")
_YEAR = re.compile(r"((?:19|20)\d{2})\s*年(?!\s*\d)")
_SINGLE_MONTH = re.compile(r"((?:19|20)\d{2})\s*[-/年]\s*(0?[1-9]|1[0-2])(?:月(?!\s*\d)|(?=[^\d月/-]|$))")
_DIMENSIONS = {"media_type": r"media[\s_]*type|媒体类型|渠道类型",
               "media": r"(?<![a-z])media(?![\s_]*type|[a-z])|媒体(?!类型|点位)|渠道(?!类型)",
               "format": r"format|媒体点位(?:类型|子类)?"}
_GROUPING_PREFIX = r"(?:(?<![a-z0-9_])by\s+|(?:根据|按照|按着?|(?:再)?拆到)\s*)"
_DIMENSION_TERM = "(?:" + "|".join(f"(?:{pattern})" for pattern in _DIMENSIONS.values()) + ")"
_GROUPING_CLAUSE = re.compile(
    _GROUPING_PREFIX + _DIMENSION_TERM
    + rf"(?:\s*(?:→|->|和|以及|及|、|,|，|\s)\s*(?:{_GROUPING_PREFIX})?{_DIMENSION_TERM})*",
    re.I,
)
_TABLE_OUTPUT = re.compile(r"(?:[、，,\s]+)?(?:请\s*)?(?:整理(?:成|为)(?:一张|一个)?表(?:格)?|"
                           r"用(?:一张)?表(?:格)?展示|以表格(?:展示|呈现)|生成表格|汇成一张表)(?=$|[，,。！？!?；;\s])")
_DIMENSION_COUNT = re.compile(r"(?:这|以上)?[一二两三四五六七八九1-9]\s*(?:个|项)?\s*(?:指标|维度|字段)(?=[，,。！？!?\s]*$)")
_AMOUNT = re.compile(r"整体投资金额|投资金额|广告投放花费|投放金额|投放花费|广告花费|投了多少|花费|支出|"
                     r"销售额|销售金额|营收|收入|spend|revenue|sales amount", re.I)
_GENERIC_AMOUNT = re.compile(r"金额(?:\s*(?:是|为)?\s*多少)?")
_PRODUCT_SEPARATOR = re.compile(r"[、，,]|\s+(?:以及|与|和|vs\.?)\s+", re.I)
_COMPARISON_CONJUNCTION = re.compile(r"(?<=\S)\s*(?:以及|与|和)\s*(?=\S)")
_CLAUSE_BREAK = re.compile(r"[。；;\n]")
_SCOPE_CLAUSE = re.compile(r"[，,]\s*(?=(?:沿用|采用|使用|按照|按|仅列|只列|请?整理|列出|给出|展示))")
_RAW_AMOUNT_FIELD = re.compile(r"([^\s，,。；;]+)\s*原(?:始)?(?:口径|单位|值)")
_FORMAT_LABEL = re.compile(r"([^\s→，,（(]+)\s*[（(]\s*format\s*[）)]", re.I)
_SHARE_REQUEST = re.compile(r"占比|比例|投放结构")


def period_from(text):
    if match := _MONTH_RANGE.search(text):
        year, m, end_year, end_month = match.groups()
        return {"kind": "custom", "start": f"{year}-{int(m):02}", "end": f"{end_year or year}-{int(end_month):02}"}
    if match := _Y.search(text):
        year = int(match[1])
        return {"kind": "fy" if match[0].lower().startswith("fy") else "ambiguous", "year": year + 2000 if year < 100 else year}
    if match := _SINGLE_MONTH.search(text):
        key = f"{match[1]}-{int(match[2]):02}"
        return {"kind": "custom", "start": key, "end": key}
    if match := _YEAR.search(text):
        return {"kind": "natural", "year": int(match[1]), "start": f"{match[1]}-01", "end": f"{match[1]}-12"}
    return None


def natural(year):
    return {"kind": "natural", "year": year, "start": f"{year:04}-01", "end": f"{year:04}-12"}


def dimensions_from(text):
    if re.search(r"三级", text):
        return ["media_type", "media", "format"]
    return [name for name, pattern in _DIMENSIONS.items() if re.search(pattern, text, re.I)]


def _strip_grouping(text):
    text = _GROUPING_CLAUSE.sub("", text)
    for pattern in _DIMENSIONS.values():
        text = re.sub(pattern, "", text, flags=re.I)
    return text


def share_from(text):
    if re.search(r"自己|各产品(?:各自)?总额|自身|各自(?:同期)?总(?:投放|花费|金额|额)|"
                 r"各(?:款|产品)(?:的)?(?:同期)?总(?:投放|花费|金额|额)", text):
        return "own"
    if re.search(r"(?:组合|媒体组).{0,12}(?:合计|总额)", text):
        return "combination"
    return None


def active_task(messages):
    for msg in reversed(messages):
        payload = msg.get("chart_payload") or {}
        if payload.get("task_closed"):
            break
        if task := payload.get("task_pending"):
            return (msg["message_id"], task) if task.get("kind") == "product_analysis" else (None, None)
    return None, None


def _table_option(conn, source, info, table, keys, fields, groups, request):
    scope = scope_metadata(conn, source, info, table, keys, fields, request["concept"])
    target = request["target"]
    period_key = str(target["year"]) if target and "year" in target else ""
    saved = scope["saved_periods"].get(period_key, {})
    period = saved.get("period") if target and target["kind"] == "ambiguous" else target
    if period and period["kind"] == "ambiguous":
        period = None
    basis = request["basis"] if request["basis"] else scope["basis"]
    if basis and not scope["month_fields"][2 if basis == "full" else 0]:
        basis = None
    if basis == "pair" and not scope["month_fields"][1]:
        basis = None
    options = {}
    if target and "year" in target:
        year = target["year"]
        for p in (natural(year), {"kind": "fy", "year": year}):
            options[p["kind"]] = coverage(conn, info, scope, p, basis)
    amount = _requested_column(request["amount_text"], scope["amounts"], scope["amount"], request["raw_field"])
    format_fields = {f: scope["columns"][f] for f in scope["formats"]
                     if f != scope["format"] or request["format_label"]}
    fallback = scope["saved_format"] or scope["format"]
    format_field = _requested_column(request["format_text"], format_fields, fallback, request["format_label"])
    return {"scope": scope, "groups": groups, "period": period, "period_key": period_key,
            "coverage_options": options, "accepted": bool(saved.get("accepted")),
            "basis": basis, "amount": amount, "format": format_field}


def _requested_column(text, fields, default, explicit_label=None):
    if explicit_label:
        # An explicit label must be a physical or original column name on this table.
        choices = {column for column, label in fields.items()
                   if name_key(explicit_label) in {name_key(column), name_key(label)}}
    else:
        choices = named_fields(text, fields)
        if not choices:
            return default
    return next(iter(choices)) if len(choices) == 1 else None


def _names_from(question):
    # Product expressions belong to the primary analytical clause. Later clauses
    # still contribute fields, grouping and presentation to the same request.
    clause = _SCOPE_CLAUSE.split(_CLAUSE_BREAK.split(question, maxsplit=1)[0], maxsplit=1)[0]
    clause = _TABLE_OUTPUT.sub("", clause)
    clause = re.sub(r"[（(]\s*format\s*[）)]", "", clause, flags=re.I)
    text = _YEAR.sub("", _Y.sub("", _SINGLE_MONTH.sub("", _MONTH_RANGE.sub("", clause))))
    text = PAIR.sub("", _RAW_AMOUNT_FIELD.sub("", text))
    text = _strip_grouping(_GENERIC_AMOUNT.sub("", _AMOUNT.sub("", text)))
    if _GROUPING_CLAUSE.search(clause):
        text = _DIMENSION_COUNT.sub("", text)
    text = re.sub(r"^(?:(?:请问|请|帮我|查询|统计|计算|对比|比较|分别列出|分别看|看看|看|列出|在|于)\s*)+", "", text.strip())
    text = re.sub(r"(?:各产品自己的投放结构|各产品自身总额|投放结构|各自(?:同期)?占比|占比|分别|"
                  r"多少|三级|整体|产品[:：]|呈现|[?？。])", "", text)
    text = re.sub(r"[（(]\s*[）)]|[→]+", "", text)
    text = re.sub(r"(?:\s*(?:对比|比较|在|于|的|期间|同期|分组|及其|和其|及|和|按))+\s*$", "", text.strip())
    if re.search(r"对比|比较|分别|各自|[两三四五六]款", question):
        text = _COMPARISON_CONJUNCTION.sub("、", text)
    punctuation = " ：:，,「」『』“”"
    return [n.strip(punctuation) for n in _PRODUCT_SEPARATOR.split(text)
            if n.strip(punctuation)]


def _request(question, dims):
    grouping = next(iter(_GROUPING_CLAUSE.finditer(question)), None)
    group_text = _CLAUSE_BREAK.split(question[grouping.start():], maxsplit=1)[0] if grouping else question
    raw_field = _RAW_AMOUNT_FIELD.search(question)
    format_label = _FORMAT_LABEL.search(group_text)
    needs_share = bool(_SHARE_REQUEST.search(question))
    concrete_format = None
    if format_label:
        concrete_format = re.split(r"、|以及|及|与|和", format_label[1])[-1]
        concrete_format = re.sub(r"^" + _GROUPING_PREFIX, "", concrete_format, flags=re.I)
    return {
        "target": period_from(question), "concept": amount_concept(question) or "spend",
        "basis": "pair" if PAIR.search(question) else "full" if FULL.search(question) else None,
        "raw_field": re.sub(r"^(?:沿用|采用|使用|用|按)", "", raw_field[1]).strip("`「」“”") if raw_field else None,
        "amount_text": question, "format_text": group_text, "format_label": concrete_format,
        "table_only": bool(_TABLE_OUTPUT.search(question)),
        "needs_share": needs_share, "share": share_from(question) if needs_share else None, "dimensions": dims,
    }


def start_task(question, sources, messages):
    history_revisions = {}
    for message in reversed(messages):
        scope = ((message.get("chart_payload") or {}).get("product_scope") or {}).get("scope")
        if message.get("sql") and scope:
            history_revisions.setdefault((scope["source_id"], scope["table"]), scope["revision"])
    sources = [{**s, "product_history_revisions": {table: rev for (sid, table), rev in history_revisions.items()
                                                   if sid == s["data_source_id"]}} for s in sources]
    prior = next(((m.get("chart_payload") or {}).get("product_scope") for m in reversed(messages) if m.get("sql")), None)
    if prior and re.fullmatch(r"(?:请)?(?:更正|修改|重新确认)产品映射[。！\s]*", question):
        task = copy.deepcopy(prior)
        for group in task["groups"]:
            group["selected"] = []
        task["remember"] = False
        return task
    dims = dimensions_from(question)
    if prior and dims and re.match(r"(?:请\s*)?" + _GROUPING_PREFIX, question, re.I):
        residue = _GENERIC_AMOUNT.sub("", _strip_grouping(question))
        if not re.sub(r"请|拆一下|和|整理成表格|整理|成表格|分组|以及|拆解|看|分别|->|[→、，,\s？?。]", "", residue):
            task = copy.deepcopy(prior)
            if re.match(r"(?:请\s*)?(?:再拆到|\bby\s+)", question, re.I):
                dims = [d for d in _DIMENSIONS if d in {*prior["dimensions"], *dims}]
            task.update(question=question, dimensions=dims, remember=False, table_only=bool(_TABLE_OUTPUT.search(question)))
            explicit = max((f for f in task["scope"]["formats"] if f in question), key=len, default=None)
            if explicit:
                task["format"] = explicit
            return task
    grouped_amount = dims and _GENERIC_AMOUNT.search(question)
    if not (_AMOUNT.search(question) or grouped_amount or _SHARE_REQUEST.search(question)
            or re.search(r"产品[:：]|对比", question) or _Y.search(question)):
        return None
    names = _names_from(question)
    request = _request(question, dims)
    target = request["target"]
    scoped_grouping = bool(target and grouped_amount and _GROUPING_CLAUSE.search(question) and "format" in dims)
    if scoped_grouping and re.search(r"额外筛选|筛选条件|其中|仅看|只看|排除|\swhere\s", question, re.I):
        return {"error": "当前产品分组无法核对额外筛选条件，未执行查询。请使用可明确表达筛选的查询入口。"}
    compare_recent = re.search(r"(?:三|3)款", question) and re.search(r"对比|比较", question) and len(names) <= 1
    if not compare_recent and (not names or len(names) > 6 or any(len(n) > 130 for n in names)):
        if not scoped_grouping:
            return None
        dimensions = "、".join({"media_type": "Media Type", "media": "Media", "format": "Format"}[d] for d in dims)
        period_label = f"{target['start']} 至 {target['end']}" if target.get("start") else str(target["year"])
        return {"error": f"已识别期间 {period_label}，分组 {dimensions}。请仅补充要查询的产品名，用顿号分隔，最多六款。"}
    conn, schema = build_multi_source_connection(sources, value_semantics=True)
    with closing(conn):
        set_deadline(conn)
        if compare_recent:
            recent = {}
            base = None
            for message in reversed(messages):
                p = (message.get("chart_payload") or {}).get("product_scope")
                if not p or len(p["groups"]) != 1:
                    continue
                base = base or p
                if (p["scope"]["revision"], p["period"], p["amount"]) == (
                        base["scope"]["revision"], base["period"], base["amount"]):
                    group = p["groups"][0]
                    recent.setdefault(name_key(group["original"]), group)
                if len(recent) == 3:
                    break
            if len(recent) != 3:
                return {"error": "请提供三款产品名称，或先分别查询同一源表、期间和金额口径下的三款产品。"}
            task = copy.deepcopy(base)
            task.update(question=question, groups=list(reversed(recent.values())), dimensions=dims,
                        needs_share=True, share=share_from(question), remember=False)
            return task
        found = find_products(conn, sources, schema, names)
        evidenced = [entry for entry in found if any(g["candidates"] for g in entry[-1])]
        if not evidenced and not scoped_grouping and not (target and len(names) == 1 and re.search(r"[\u3400-\u9fff]", names[0])
                                   and not re.search(r"各|哪些|排名|渠道|趋势|整体|月份|多少|最高|汇总|合计", names[0])):
            return None
        tables = [_table_option(conn, *entry, request) for entry in evidenced or found]
        selections = [o for o in tables if all(g["candidates"] for g in o["groups"])]
        tables = selections or tables
        if not tables:
            return {"error": "找不到具备产品字段的授权源表。请关联包含品牌和产品的表后重新提交。"} if scoped_grouping else None
        task = {"kind": "product_analysis", "question": question, "dimensions": dims,
                "table_only": request["table_only"], "raw_amount": bool(request["raw_field"]),
                "needs_share": request["needs_share"], "share": request["share"],
                "remember": False, "year": target.get("year") if target else None, "table_options": tables}
        if len(tables) == 1:
            choose_table(task, 0)
        return task


def choose_table(task, index):
    task.update(copy.deepcopy(task["table_options"][index]))
    task["table_options"] = []


def problems(task):
    if task.get("table_options"):
        return ["授权源表"]
    missing = []
    if any(not g["selected"] for g in task["groups"]):
        missing.append("标准品牌 / 产品")
    if not task.get("period"):
        missing.append("统计期间")
    elif task["period"]["kind"] != "custom":
        option = task["coverage_options"].get(task["period"]["kind"], {})
        if task["period"]["kind"] == "fy" and not task["scope"]["fiscal"]:
            missing.append("可用财年口径或自定义期间")
        if option.get("partial") and not task["accepted"]:
            missing.append("明确接受已有月份覆盖")
    if not task.get("basis"):
        missing.append("年月字段")
    if not task.get("amount"):
        missing.append("金额字段")
    if "format" in task["dimensions"] and task.get("format") not in task["scope"]["formats"]:
        missing.append("Format 对应字段")
    if any(not task["scope"]["dimensions"].get(d) for d in task["dimensions"] if d != "format"):
        missing.append("源表中的媒体分组字段")
    if task["needs_share"] and not task["share"]:
        missing.append("占比分母")
    return missing


def briefing(task):
    text = "请在确认卡核对 " + "、".join(problems(task)) + "，也可以在聊天中补充。"
    if not task.get("scope"):
        return text
    unresolved = [g["original"] for g in task["groups"] if not g["selected"]]
    if unresolved and len(task["groups"]) > 1:
        verified = [g["original"] for g in task["groups"] if g["selected"]]
        if verified:
            text += " 已识别产品 " + "、".join(verified) + "。"
        text += " 待确认产品 " + "、".join(unresolved) + "。"
    return text


def manual_validate(task, sources, manual):
    if not manual:
        return
    scope = task["scope"]
    conn, schema = build_multi_source_connection(sources, value_semantics=True)
    with closing(conn):
        set_deadline(conn)
        match = next(((s, i) for s, i in zip(sources, schema) if s["data_source_id"] == scope["source_id"]
                       and scope["table"] in i["tables"]), None)
        if not match or source_revision([match[0]], [match[1]]) != scope["revision"]:
            raise ProductScopeError("原源表已失效，请重新提问。")
        _, info = match
        brand, product = (quote_identifier(scope["keys"][key]) for key in ("brand", "product"))
        for index, raw_brand, raw_product in manual:
            raw_brand, raw_product = raw_brand.strip(), raw_product.strip()
            if not raw_brand or not raw_product:
                raise ProductScopeError("手动填写时请同时提供品牌和产品。")
            count, = conn.execute(f"SELECT count(*) FROM {relation(info, scope['table'])} "
                                  f"WHERE {brand} COLLATE BINARY = ? AND {product} COLLATE BINARY = ?",
                                  [raw_brand, raw_product]).fetchone()
            if not count:
                raise ProductScopeError("授权源表中没有这组品牌和产品，请按实际存储值填写。")
            g = task["groups"][index]
            g["selected"] = [len(g["candidates"])]
            g["candidates"].append({"pairs": [[raw_brand, raw_product]], "records": count, "basis": ["手填值已在源表校验"]})


def apply_reply(task, question):
    if not re.match(r"(?:我|请)?(?:确认|选(?:择)?|使用|用|按|记住|仅本次|接受|自定义)", question):
        return False
    changed = False
    if task.get("table_options"):
        return False
    if p := period_from(question):
        if p["kind"] != "ambiguous":
            task.update(period=p, accepted=p["kind"] == "custom")
            changed = True
    if task.get("year") and re.search(r"自然年|财年", question):
        task["period"] = natural(task["year"]) if "自然年" in question else {"kind": "fy", "year": task["year"]}
        changed = True
    if re.search(r"接受.{0,8}(?:已有|部分|半年|覆盖)|按已有", question):
        task["accepted"] = True
        changed = True
    if "记住" in question or "仅本次" in question:
        task["remember"] = "记住" in question
        changed = True
    scope = task["scope"]
    for key, values in (("amount", scope["amounts"]), ("format", scope["formats"])):
        matches = named_fields(question, {v: scope["columns"][v] for v in values})
        if len(matches) == 1:
            task[key] = next(iter(matches))
            changed = True
        elif len(matches) > 1:
            task[key] = None
            changed = True
    if s := share_from(question):
        task["share"] = s
        changed = True
    ambiguous = [g for g in task["groups"] if not g["selected"]]
    if len(ambiguous) == 1:
        g = ambiguous[0]
        indices = [int(n) - 1 for n in re.findall(r"(?:第|选项)\s*(\d+)", question)
                   if 1 <= int(n) <= len(g["candidates"])]
        indices += [i for i, c in enumerate(g["candidates"])
                    if any(p in question for _, p in c["pairs"])]
        if indices:
            g["selected"] = sorted(set(indices))
            changed = True
    return changed


def remember_task(cid, task):
    from src.chat_db import save_business_profile
    scope = task["scope"]
    changes = {}
    if task["remember"]:
        changes["product_mappings"] = {name_key(g["original"]): selected_pairs(g) for g in task["groups"]}
    if task.get("period_key"):
        changes["product_periods"] = {task["period_key"]: {"period": task["period"], "accepted": task["accepted"]}}
    if task.get("format"):
        changes["product_format"] = task["format"]
    if not scope["approved"]:
        changes["product_amounts"] = {scope["metric"]: task["amount"]}
    if changes:
        changes["product_scope_revision"] = scope["revision"]
        save_business_profile(cid, scope["source_id"], scope["table"], changes, merge=True)


def finish(task, sources):
    if problems(task):
        return briefing(task), None, False, {"task_pending": task,
                                            "result_status": result_status("NOT_RUN", reason="NEEDS_CONFIRMATION"),
                                            "query_diagnostic": {"stage": "业务口径待确认", "retries": 0,
                                                                 "missing": problems(task)}}
    answer, sql, truncated, payload = execute(task, sources)
    return answer, sql, truncated, {**payload, "task_closed": True}


def save_resume(cid, pending_id, task, *, cancel=False, manual=()):
    from src.chat_db import answer_pending_message, get_conversation_data_sources

    def build_response():
        if cancel:
            return "已取消这次产品分析。", None, False, {"task_closed": True}
        sources = get_conversation_data_sources(cid)
        if not task.get("table_options") and task.get("scope"):
            s = task["scope"]
            selected = [source for source in sources if source["data_source_id"] == s["source_id"]]
            schema = build_schema_info(selected)
            if (not schema or s["table"] not in schema[0]["tables"]
                    or source_revision(selected, schema) != s["revision"]):
                raise ProductScopeError("原数据源或缓存已变化，请重新提问。")
        manual_validate(task, sources, manual)
        return finish(task, sources)

    response = answer_pending_message(cid, pending_id, build_response)
    if response and response[1] and response[3].get("product_scope"):
        remember_task(cid, task)
    return response
