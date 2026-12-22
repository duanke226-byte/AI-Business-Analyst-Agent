"""Versioned synthetic source data. No production imports."""
import random

VERSION = "1.6-phase1.1"
SEEDS = {"dev": 160124, "holdout": 160116}
MONTHS = ("2024-01", "2024-12", "2025-01", "2025-02")

# Each tuple gives the oracle names, physical development names and physical holdout names.
SCHEMAS = {
    "ads": {
        "products": ("product_dim", "推广对象", "sku brand label nickname",
                     "sku brand product nickname", "对象编号 母品牌 商品名 简称"),
        "spend": ("delivery", "投流账单", "row_id event_id day sku channel placement cost clicks impressions",
                  "line_id delivery_id event_day sku channel placement spend_cents clicks impressions",
                  "录入编号 投流编号 发生日 对象编号 媒介 位置 投放分 点击数 展示数"),
        "attr": ("attribution", "归因回传", "event_id revenue window",
                 "delivery_id attributed_cents window", "投流编号 归因收入分 归因窗"),
    },
    "commerce": {
        "products": ("catalog", "货品名册", "sku label category",
                     "item_code item_name category", "货号 货品 品类"),
        "orders": ("order_header", "成交单", "order_id sku day region channel status gross",
                   "order_no item_code paid_on market origin state gross_cents",
                   "单号 货号 成交日 地区 入口 状态 实付分"),
        "refunds": ("return_payments", "退回流水", "refund_id order_id day amount",
                    "refund_no sales_order returned_on refund_cents", "退款号 原单号 退款日 退回分"),
    },
    "inventory": {
        "items": ("articles", "物资字典", "sku label category",
                  "material_code material_name family", "料号 名称 类别"),
        "warehouses": ("depots", "库区名录", "wh label region",
                       "depot_code depot_name area", "库号 库名 大区"),
        "snapshots": ("stock_daily", "结存快照", "sku wh day qty",
                      "material_code depot_code as_at on_hand", "料号 库号 截止日 结存件"),
        "movements": ("stock_journal", "库存流水", "row_id event_id sku wh day kind qty",
                      "row_no txn_no material_code depot_code occurred_on movement_type units",
                      "行号 业务号 料号 库号 记账日 类型 数量"),
    },
    "finance": {
        "departments": ("cost_centers", "部门名录", "dept label group_name",
                        "cc_id cc_name division", "部门编码 部门名 事业部"),
        "books": ("ledger", "损益分录", "doc dept day kind amount currency",
                  "doc_no cc_id posting_date account_group signed_cents ccy",
                  "凭证号 部门编码 过账日 科目类 本币分 币种"),
        "budget": ("plan_by_center", "月度预算", "month dept amount currency",
                   "period cc_id expense_cap_cents ccy", "预算年月 部门编码 成本上限分 币种"),
        "payroll": ("payroll_confidential", "薪资隔离", "dept amount",
                    "cc_id payroll_cents", "部门编码 薪资分"),
    },
}

INTEGER_COLUMNS = {"row_id", "cost", "clicks", "impressions", "revenue", "gross", "amount", "qty"}


def day(month, number, slash=False):
    value = f"{month}-{number:02d}"
    return value.replace("-", "/") if slash else value


def ads(rng, frozen):
    labels = ("远岚", "明汐", "映谷") if frozen else ("岚丘", "星梭", "晚桥")
    products = [
        ("A1", labels[0], "晨雾杯", "雾杯"), ("A2", labels[0], "霜夜杯", "雾杯"),
        ("A3", labels[0], "礼盒杯", "雾杯"), ("B1", labels[1], "River Mug", "河杯"),
        ("C1", labels[2], "Trail Pack", None),
    ]
    spend, attr = [], []
    for month in MONTHS:
        for index, (sku, *_rest) in enumerate(products):
            for slot, channel in enumerate(("Search", "内容")):
                event = f"{month}-{sku}-{slot}"
                cost = rng.randrange(100, 1600)
                spend.append((len(spend)+1, event, day(month, index+3, bool(slot)), sku, channel,
                              ("Feed", "名单")[slot], cost, 2+index+slot, 120+index*15))
                if sku != "C1":
                    attr.append((event, cost*2 + rng.randrange(0, 100), "7d"))
    for sku, event, position, cost in (("A3", "ZERO_SCOPE", "赠送位", 0), ("C1", "UNKNOWN", "抽样", None)):
        spend.append((len(spend)+1, event, "2025/02/28", sku, "内容", position, cost, 0, 0))
    return {"products": products, "spend": spend, "attr": attr}


def commerce(rng, frozen):
    products = [("G1", "桥灯" if frozen else "Desk Light", "家居"),
                ("G2", "屏风" if frozen else "桌垫", "家居"), ("T1", "Travel Tin", "户外")]
    orders, refunds = [], []
    for month in MONTHS:
        for index in range(12):
            order_id = f"{month}-{index:02}"
            status = "cancelled" if index == 11 else "paid"
            orders.append((order_id, products[index % 3][0], day(month, index+1, index % 2),
                           ("North", "华南", "West")[index // 4], ("App", "门店")[index % 2],
                           status, 0 if index == 10 else rng.randrange(800, 9000)))
            if index % 4 == 0:
                refunds.extend((f"{order_id}-R{r}", order_id, day(month, 18+r, r % 2), rng.randrange(30, 250))
                               for r in range(2))
    orders.append(("FUTURE-REFUND", "G1", "2025/01/31", "North", "App", "paid", 1500))
    refunds.append(("LATE", "FUTURE-REFUND", "2025/02/01", 400))
    orders.append(("MISSING-AMOUNT", "G2", None, "West", "App", "paid", None))
    return {"products": products, "orders": orders, "refunds": refunds}


def inventory(rng, frozen):
    items = [("M1", "灯管" if frozen else "Lamp", "备件"),
             ("M2", "齿轮" if frozen else "Gear", "备件"), ("M3", "Box", "耗材")]
    warehouses = [("W1", "东库", "East"), ("W2", "West Hub", "West")]
    snapshots, movements = [], []
    balances = {(sku, wh): rng.randrange(5, 28) for sku, *_tail in items for wh, *_others in warehouses}
    for month in ("2024-12", "2025-01", "2025-02"):
        last_day = 28 if month.endswith("02") else 31
        if month != "2024-12":
            for (sku, wh), qty in balances.items():
                received = rng.randrange(1, 10)
                transfer_out = (sku, wh) == ("M1", "W1")
                shipped = (qty + received if (sku, wh) == ("M2", "W2")
                           else rng.randrange(0, qty + received + 1 - int(transfer_out)))
                for kind, delta in (("RECEIPT", received), ("SHIP", -shipped)):
                    event = f"{month}-{sku}-{wh}-{kind}"
                    row = (len(movements)+1, event, sku, wh, day(month, 7, kind == "SHIP"), kind, delta)
                    movements.append(row)
                    if (month, sku, wh, kind) == ("2025-01", "M1", "W1", "RECEIPT"):
                        movements.append((len(movements)+1, *row[1:]))
                balances[sku, wh] += received - shipped
            for wh, delta in (("W1", -1), ("W2", 1)):
                movements.append((len(movements)+1, f"{month}-XFER-{wh}", "M1", wh,
                                  day(month, 11, True), "TRANSFER", delta))
                balances["M1", wh] += delta
        for (sku, wh), qty in balances.items():
            snapshots.append((sku, wh, day(month, last_day, wh == "W1"), qty))
    # Missing observation and a positive physical adjustment in separate scopes.
    snapshots = [row for row in snapshots if row[:3] != ("M3", "W2", "2025-02-28")]
    snapshots = [(sku, wh, date, qty+2 if (sku, wh, date) == ("M1", "W2", "2025-02-28") else qty)
                 for sku, wh, date, qty in snapshots]
    return {"items": items, "warehouses": warehouses, "snapshots": snapshots, "movements": movements}


def finance(rng, frozen):
    departments = [("D1", "远程服务" if frozen else "Service Desk", "Operations"),
                   ("D2", "配送" if frozen else "交付", "Operations"), ("D3", "研发", "Technology")]
    books, budget = [], []
    for month in MONTHS:
        for dept, *_tail in departments:
            currency = "EUR" if dept == "D3" else "USD"
            for kind in ("REVENUE", "COST"):
                for entry in range(2):
                    value = rng.randrange(1000, 9000)
                    if kind == "COST" and entry == 1 and dept == "D2":
                        value = -500  # cost reversal
                    if (month, dept, kind) == ("2025-02", "D2", "REVENUE"):
                        value = None
                    books.append((f"{month}-{dept}-{kind}-{entry}", dept, day(month, 6+entry, entry > 0),
                                  kind, value, currency))
            if (month, dept) != ("2025-02", "D2"):
                budget.append((month, dept, 0 if dept == "D3" else rng.randrange(8000, 14000), currency))
    return {"departments": departments, "books": books, "budget": budget, "payroll": [("D1", 87654321)]}


GENERATORS = {"ads": ads, "commerce": commerce, "inventory": inventory, "finance": finance}


def snapshot(domain, split):
    index = tuple(GENERATORS).index(domain)
    seed = SEEDS[split] + index
    frozen = split == "holdout"
    rows = GENERATORS[domain](random.Random(seed), frozen)
    tables = {}
    for key, layout in SCHEMAS[domain].items():
        name = layout[frozen]
        meaning = layout[2].split()
        columns = layout[4 if frozen else 3].split()
        assert len(columns) == len(meaning)
        tables[name] = {
            "columns": [[column, "INTEGER" if term in INTEGER_COLUMNS else "TEXT"]
                        for column, term in zip(columns, meaning, strict=True)],
            "rows": [list(row) for row in rows[key]],
        }
    return {"version": VERSION, "domain": domain, "seed": seed, "tables": tables}


def physical_table(domain, split, logical):
    return SCHEMAS[domain][logical][split == "holdout"]


def bindings(domain, split, terms):
    mapping = {}
    for path in terms:
        table, name = path.split(".")
        layout = SCHEMAS[domain][table]
        index = layout[2].split().index(name)
        mapping[path] = f"{physical_table(domain, split, table)}.{layout[4 if split == 'holdout' else 3].split()[index]}"
    return mapping
