"""Deterministic contracts for paid-order refunds and single-item stock reconciliation."""
from calendar import monthrange
from contextlib import closing
from datetime import date
import re
from time import monotonic

from src.business_semantics import normalize_column
from src.query_confirmation import source_revision
from src.query_engine import MAX_RESULT_ROWS, build_multi_source_connection, quote_identifier, read_query_cursor
from src.query_presentation import factual_answer
from src.query_reliability import QUERY_SECONDS
from src.query_scope import EXPLICIT_PERIOD, YEAR, _months
from src.result_status import query_output_status, result_status


REFUNDS = re.compile(r"退款.{0,22}(?:占比|比例|率|百分比)|有过退款的已付单"
                     r"|refund(?:ed|s)? (?:order )?(?:rate|share)", re.I)
STOCK = re.compile(r"库存.{0,20}(?:对账|盘点差)|月末对账|(?:结存|库存).{0,30}(?:净流水|净变动)"
                   r"|inventory reconciliation", re.I)
ORDER_SCOPE = re.compile(r"成交(?:月份?|期间|月队列)|订单(?:月份?|所属期间|队列)|有过退款的已付单"
                         r"|order cohort|order month", re.I)
PAID_BASIS = re.compile(r"已付|已支付|已付款|paid orders?", re.I)
CHANNEL_GROUP = re.compile(r"各(?:个)?渠道|每(?:个)?渠道|按(?:销售)?渠道|按入口|\b(?:by|per) channel\b", re.I)
EVENT_SCOPE = re.compile(r"退款(?:发生|入账)(?:月|期|日)|refund (?:event )?month", re.I)
SAME_MONTH = re.compile(r"仅计同月退款|只计同月退款|同月成交且同月退款|same.month refunds", re.I)
DAY = re.compile(r"((?:19|20)\d{2})(?:[-/年])(\d{1,2})(?:[-/月])(\d{1,2})(?:日)?(?!\d)")
ADDITIONAL = re.compile(r"且|排除|不含|除外|只看|只算|只计|只统计|只包含|仅限|仅看|仅统计|除了|不包括|指定|重新|排名|前\s*\d|"
                        r"按(?:地区|店铺|客户|金额|商品|国家)|同比|环比|趋势|订单状态为|退款金额(?:大于|小于)"
                        r"|退款金额占|全额退款|截至|截止到|最近|上一个|过去|改成|修改|覆盖|写入"
                        r"|\b(?:excluding|only|except|top|region|country|customer|trend)\b", re.I)

ORDER = {
    "id": ("order id", "order no", "order number", "单号", "订单编号", "订单号"),
    "day": ("order date", "order month", "order day", "paid date", "paid at", "成交日", "支付日期", "订单日期"),
    "status": ("order status", "status", "状态", "订单状态", "支付状态"),
}
REFUND = {
    "id": ("original order id", "order id", "order no", "原单号", "订单号", "订单编号"),
    "amount": ("refund amount", "refund cents", "refunded amount", "退回分", "退款金额"),
}
CHANNEL = ("channel", "sales channel", "入口", "渠道", "销售渠道")
ENTITY = {"sku": ("sku", "item id", "product id", "material code", "料号", "物料编码", "商品编码"),
          "warehouse": ("wh", "warehouse", "warehouse id", "warehouse code", "库号", "仓库编号", "仓库")}
SNAPSHOT = {**ENTITY, "day": ("snapshot date", "snapshot day", "as of", "截止日", "快照日期", "结存日期"),
            "balance": ("on hand", "on hand qty", "balance", "closing quantity", "结存件", "结存数量", "库存量")}
SIGNED = ("signed quantity", "signed qty", "quantity delta", "signed movement", "带符号数量", "净变动数量")
MOVEMENT = {**ENTITY, "id": ("event id", "movement id", "transaction id", "业务号", "流水号", "业务编号"),
            "day": ("movement date", "movement day", "posted on", "posting date", "记账日", "流水日期"),
            "kind": ("movement type", "transaction type", "kind", "类型", "业务类型", "出入库类型"),
            "qty": (*SIGNED, "qty", "quantity", "units", "数量", "变动数量", "出入库数量")}


def task_for(question):
    if REFUNDS.search(question):
        return "refund_incidence"
    if STOCK.search(question) or ("库存" in question and "期初" in question and "期末" in question
                                  and re.search(r"差异|对账", question)):
        return "inventory_reconciliation"
    return None


def _month(question):
    explicit = {f"{int(year):04d}-{int(month):02d}" for year, month in EXPLICIT_PERIOD.findall(question)
                if 1 <= int(month) <= 12}
    years, months = set(YEAR.findall(question)), _months(question)
    if len(years) == 1:
        explicit.update(f"{next(iter(years))}-{month:02d}" for month in months)
    return next(iter(explicit)) if len(explicit) == 1 and len(years) == 1 else None


def _dates(question):
    values = []
    for match in DAY.finditer(question):
        try:
            values.append((match, date(*map(int, match.groups())).isoformat()))
        except ValueError:
            return []
    return values


def _table(schema, requirements):
    matches = []
    for source in schema:
        for name, columns in source["tables"].items():
            fields = {}
            for key, accepted in requirements.items():
                found = [c for c, _ in columns if normalize_column(c) in accepted]
                if len(found) != 1:
                    break
                fields[key] = found[0]
            else:
                matches.append((source["alias"], name, fields, [c for c, _ in columns]))
    return matches[0] if len(matches) == 1 else None


def _from(table):
    return ".".join(map(quote_identifier, table[:2]))


def _column(table, role):
    return quote_identifier(table[2][role])


def _run(conn, statement, parameters):
    with read_query_cursor(conn, statement, parameters) as cursor:
        columns = [record[0] for record in cursor.description]
        return columns, cursor.fetchmany(MAX_RESULT_ROWS + 1)


def _stop(note, reason="SCOPE_REJECTED", *, sql=None, parameters=()):
    return note, sql, False, {"task_closed": True, "sql_parameters": list(parameters),
                              "result_status": result_status("NOT_RUN" if sql is None else "SUCCEEDED",
                                                             reason=reason)}


def _wait(task, missing):
    return "请确认：" + "；".join(missing) + "。确认前不发布数值。", None, False, {
        "task_pending": task, "result_status": result_status("NOT_RUN", reason="NEEDS_CONFIRMATION")}


def _deliver(task, sql, params, columns, rows, note, sources):
    if len(rows) > MAX_RESULT_ROWS:
        return _stop("结果超过公开查询行数限制，请缩小范围。", sql=sql, parameters=params)
    table = {"columns": columns, "rows": [list(row) for row in rows]}
    answer = note + ("\n\n" + factual_answer(columns, rows, False) if rows else "\n\n该范围没有匹配记录。")
    return answer, sql, False, {
        "query_table": table, "sql_parameters": list(params), "operational_scope": task,
        "query_snapshot": {**table, "question": task["question"], "source_ids": [s["data_source_id"] for s in sources]},
        "task_closed": True, "result_status": query_output_status(columns, rows),
        "answer_evidence": {"kind": "structured_query_result", "columns": columns}}


def _refund(conn, schema, task, sources):
    question = task["question"]
    grouped = bool(CHANNEL_GROUP.search(question))
    if not grouped and re.search(r"渠道|入口|\bchannel\b", question, re.I):
        return _stop("无法核实指定渠道或分组。可明确请求按渠道分组的已付订单退款率。")
    order = _table(schema, {**ORDER, **({"channel": CHANNEL} if grouped else {})})
    refund = _table(schema, REFUND)
    if not order or not refund or order[:2] == refund[:2] or order[0] != refund[0]:
        return _stop("无法从唯一且同源的授权表绑定订单号、支付状态、成交期间和退款金额。未发布退款率。")
    if any(normalize_column(c) in {"status", "refund status", "退款状态", "状态"} for c in refund[3]):
        return _stop("退款流水含状态字段，当前无法确认成功、撤销及待处理状态的业务定义，未发布退款率。")
    mode = task.get("refund_scope")
    if mode is None and PAID_BASIS.search(question):
        mode = ("same_month" if SAME_MONTH.search(question) else "cohort"
                if ORDER_SCOPE.search(question) and not EVENT_SCOPE.search(question) else None)
    period = task.get("month") or _month(question)
    if not mode or not period:
        missing = []
        if not mode:
            missing.append("分母为成交月已付订单，请选择「确认按成交月队列」或「确认仅计同月退款」；"
                           "单按退款月分组时需另明确分母")
        if not period:
            missing.append("成交年月，例如「确认月份=2025-01」")
        return _wait(task, missing)
    refund_day = [c for c in refund[3] if normalize_column(c) in
                  {"refund date", "refund day", "refunded at", "退款日", "退款日期", "退回日期"}]
    if mode == "same_month" and len(refund_day) != 1:
        return _stop("找不到唯一的退款发生日期，无法按同月口径统计。")
    order_id, order_day, status = (_column(order, key) for key in ("id", "day", "status"))
    refund_id, amount = (_column(refund, key) for key in ("id", "amount"))
    group = _column(order, "channel") if grouped else "'全部'"
    window = f" AND business_month(r.{quote_identifier(refund_day[0])}) = ?" if mode == "same_month" else ""
    unknown_day = (f" OR business_month(r.{quote_identifier(refund_day[0])}) IS NULL"
                   if mode == "same_month" else "")
    sql = f"""WITH orders AS (
        SELECT DISTINCT {order_id} AS oid, {group} AS channel, business_month({order_day}) AS period
        FROM {_from(order)} WHERE lower(trim(CAST({status} AS TEXT))) IN ('paid','已付','已支付','已付款')
    ), cohort AS (SELECT oid, channel FROM orders WHERE period = ?),
    issues AS (
        SELECT EXISTS(SELECT 1 FROM cohort WHERE oid IS NULL OR trim(CAST(oid AS TEXT)) = ''
                      OR channel IS NULL OR trim(CAST(channel AS TEXT)) = '')
           OR EXISTS(SELECT 1 FROM orders o WHERE o.oid IN (SELECT oid FROM cohort)
                     GROUP BY o.oid HAVING COUNT(*) > 1)
           OR EXISTS(SELECT 1 FROM {_from(refund)} r WHERE r.{refund_id} IN (SELECT oid FROM cohort)
                     AND (typeof(r.{amount}) NOT IN ('integer','real') OR r.{amount} < 0{unknown_day})) AS bad
    ), counts AS (
        SELECT channel, COUNT(*) AS paid_orders, SUM(CASE WHEN EXISTS(
            SELECT 1 FROM {_from(refund)} r WHERE r.{refund_id} = c.oid AND r.{amount} > 0{window}
        ) THEN 1 ELSE 0 END) AS refunded_orders FROM cohort c GROUP BY channel
    )
    SELECT channel, paid_orders, refunded_orders, 1.0 * refunded_orders / paid_orders AS refund_rate, bad
    FROM issues LEFT JOIN counts ON 1=1 ORDER BY channel"""
    params = [period, *([period] if window else [])]
    columns, rows = _run(conn, sql, params)
    if rows[0][-1]:
        return _stop("订单存在空键、冲突范围，或退款包含缺失、负数及无法确认的日期。未发布退款率。",
                     sql=sql, parameters=params)
    rows = [row[:-1] for row in rows if row[1] is not None]
    note = (f"{period} 成交月的已付订单为分母。同一订单的有效正额退款只计一次，包含部分退款。"
            + ("仅计同一自然月发生的退款。" if window else "按源表已有退款流水观察，含后续月份退款。")
            + "未能归属成交月的订单不纳入。")
    return _deliver({**task, "month": period, "refund_scope": mode}, sql, params, columns[:-1], rows, note, sources)


def _literal_in(question, value):
    return re.search(r"(?<![A-Za-z0-9_])" + re.escape(value) + r"(?![A-Za-z0-9_])", question, re.I)


def _entities(conn, snapshot, task):
    found = {}
    for role in ENTITY:
        if role in task:
            found[role] = task[role]
            continue
        column = _column(snapshot, role)
        _, rows = _run(conn, f"SELECT DISTINCT CAST({column} AS TEXT) FROM {_from(snapshot)} "
                             f"WHERE {column} IS NOT NULL LIMIT 257", ())
        values = [row[0] for row in rows if row[0] and _literal_in(task["question"], row[0])]
        if len(rows) <= 256 and len(values) == 1:
            found[role] = values[0]
    return found


def _inventory(conn, schema, task, sources):
    snapshot, movement = _table(schema, SNAPSHOT), _table(schema, MOVEMENT)
    if not snapshot or not movement or snapshot[:2] == movement[:2] or snapshot[0] != movement[0]:
        return _stop("找不到唯一且同源的授权库存快照和流水字段，未发布库存对账结论。")
    explicit = [iso for _, iso in _dates(task["question"])]
    opening = task.get("opening") or (explicit[0] if len(explicit) == 2 and explicit[0] < explicit[1] else None)
    closing_day = task.get("closing") or (explicit[1] if opening and len(explicit) == 2 else None)
    if not opening:
        month = _month(task["question"])
        if month and re.search(r"期初.{0,28}月底", task["question"]):
            y, m = map(int, month.split("-"))
            opening = date(y, m, monthrange(y, m)[1]).isoformat()
    entities = _entities(conn, snapshot, task)
    mode = task.get("sign")
    if mode is None and normalize_column(movement[2]["qty"]) in SIGNED:
        mode = "signed"
    missing = []
    if set(entities) != set(ENTITY):
        missing.append("源表的仓库和物料原值，例如「确认 仓库=库号；物料=料号」")
    if not opening or not closing_day:
        missing.append("期初和期末快照日期，例如「确认 期初=2025-01-31；期末=2025-02-28」")
    if not mode:
        missing.append("流水字段的定义，请选择「确认数量已带符号」或「确认数量为绝对值」")
    if missing:
        return _wait(task, missing)
    if opening >= closing_day:
        return _stop("期末日期必须晚于期初日期，未发布差额。")
    si, sw, sd, count = (_column(snapshot, k) for k in ("sku", "warehouse", "day", "balance"))
    mi, mw, md, mid, mk, qty = (_column(movement, k) for k in ("sku", "warehouse", "day", "id", "kind", "qty"))
    sign = ("qty" if mode == "signed" else "CASE WHEN kind IN ('ship','out','outbound','issue','transfer_out',"
            "'出库','调出') THEN -qty ELSE qty END")
    valid = ("(kind IN ('receipt','in','inbound','transfer_in','入库','调入') AND qty >= 0)"
             " OR (kind IN ('ship','out','outbound','issue','transfer_out','出库','调出') AND qty <= 0)"
             " OR kind IN ('transfer','adjustment','调拨','调整')" if mode == "signed" else
             "qty >= 0 AND kind IN ('receipt','in','inbound','transfer_in','入库','调入',"
             "'ship','out','outbound','issue','transfer_out','出库','调出')")
    sql = f"""WITH snapshots AS (
        SELECT business_date({sd}) AS day, {count} AS units FROM {_from(snapshot)}
        WHERE CAST({si} AS TEXT) = ? AND CAST({sw} AS TEXT) = ?
    ), balances AS (
        SELECT COUNT(CASE WHEN day=? THEN 1 END) AS start_count,
               MAX(CASE WHEN day=? AND typeof(units) IN ('integer','real') THEN units END) AS opening,
               COUNT(CASE WHEN day=? THEN 1 END) AS end_count,
               MAX(CASE WHEN day=? AND typeof(units) IN ('integer','real') THEN units END) AS closing
        FROM snapshots
    ), ledger AS (
        SELECT {mid} AS event_id, business_date({md}) AS day,
               lower(trim(CAST({mk} AS TEXT))) AS kind, {qty} AS qty
        FROM {_from(movement)} WHERE CAST({mi} AS TEXT) = ? AND CAST({mw} AS TEXT) = ?
    ), movements AS (
        SELECT DISTINCT event_id, day, kind, qty FROM ledger WHERE day > ? AND day <= ?
    ), tally AS (
        SELECT SUM({sign}) AS net,
               COUNT(CASE WHEN event_id IS NULL OR trim(CAST(event_id AS TEXT)) = ''
                    OR typeof(qty) NOT IN ('integer','real')
                    OR NOT COALESCE(({valid}), 0) THEN 1 END) AS invalid
        FROM movements
    )
    SELECT opening, COALESCE(net, 0) AS net_change, opening + COALESCE(net, 0) AS expected_closing,
           closing, closing - (opening + COALESCE(net, 0)) AS difference,
           start_count, end_count, invalid,
           EXISTS(SELECT 1 FROM movements GROUP BY event_id HAVING COUNT(*) > 1)
               OR EXISTS(SELECT 1 FROM ledger WHERE day IS NULL) AS ambiguous
    FROM balances CROSS JOIN tally"""
    pair = [entities["sku"], entities["warehouse"]]
    params = [*pair, opening, opening, closing_day, closing_day, *pair, opening, closing_day]
    columns, rows = _run(conn, sql, params)
    row = rows[0]
    if row[0] is None or row[3] is None or row[5:7] != (1, 1) or row[7] or row[8]:
        return _stop("期初或期末快照缺失、重复，或流水日期、业务号及方向不能核实。未发布库存差额。",
                     sql=sql, parameters=params)
    note = (f"库号 {entities['warehouse']}，物料 {entities['sku']}。以 {opening} 快照为期初，"
            f"流水取 ({opening}, {closing_day}]，同业务号的完全重复行只计一次。"
            + ("流水数量已带符号，按源值直接相加。" if mode == "signed" else "数量为绝对值，按明确的进出类型赋号。"))
    return _deliver({**task, **entities, "sign": mode, "opening": opening, "closing": closing_day},
                    sql, params, columns[:5], [row[:5]], note, sources)


def _apply(task, reply):
    if not re.match(r"^(?:我)?确认", reply) and not (
            task["contract"] == "refund_incidence" and re.fullmatch(r"\s*(?:19|20)\d{2}年?[。！\s]*", reply)):
        return None
    updated = dict(task)
    if task["contract"] == "refund_incidence":
        if SAME_MONTH.search(reply):
            updated["refund_scope"] = "same_month"
        elif ORDER_SCOPE.search(reply):
            updated["refund_scope"] = "cohort"
        if month := _month(reply):
            updated["month"] = month
        elif len(years := set(YEAR.findall(reply))) == 1 and len(months := _months(task["question"])) == 1:
            updated["month"] = f"{next(iter(years))}-{next(iter(months)):02d}"
    else:
        if "数量已带符号" in reply:
            updated["sign"] = "signed"
        elif "数量为绝对值" in reply:
            updated["sign"] = "unsigned"
        for field, key in (("仓库", "warehouse"), ("物料", "sku")):
            if match := re.search(field + r"\s*[=：:]\s*([^；;，,\n]+)", reply):
                updated[key] = match[1].strip().strip("。")
        for match, iso in _dates(reply):
            if label := re.search(r"(期初|期末)\s*[=：:]\s*$", reply[:match.start()]):
                updated["opening" if label[1] == "期初" else "closing"] = iso
    return updated


def run_contract(question, sources, pending=None):
    task = _apply(pending, question) if pending else None
    contract = task["contract"] if task else task_for(question)
    if not contract:
        return None
    base = SAME_MONTH.sub("", question) if contract == "refund_incidence" else question
    if ADDITIONAL.search(base) or (not task and DAY.search(question) and contract == "refund_incidence"):
        return _stop("该指标仅支持已核实的基础范围。当前请求含额外筛选、日期粒度或统计要求，未发布数值。"
                     "请明确基础口径与所需筛选，再使用可核验查询。")
    conn, schema = build_multi_source_connection(sources, value_semantics=True)
    with closing(conn):
        revision = source_revision(sources, schema)
        if task and task["revision"] != revision:
            return _stop("授权数据源或表版本已变化，请重新提交原任务。")
        task = task or {"kind": "operational_scope", "question": question, "contract": contract, "revision": revision}
        handler = _refund if contract == "refund_incidence" else _inventory
        deadline = monotonic() + QUERY_SECONDS
        conn.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
        try:
            return handler(conn, schema, task, sources)
        finally:
            conn.set_progress_handler(None, 0)
