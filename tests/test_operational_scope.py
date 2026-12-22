from contextlib import closing
import json
import sqlite3
from pathlib import Path

import pytest

from evaluation.business_v1.build import prepare_input
from src import agent
from src.query_confirmation import route_query_task


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    def blocked(*_):
        pytest.fail("Operational contracts must not request model-generated SQL")
    monkeypatch.setattr(agent, "_call_llm", blocked)


def source(path):
    return [{"data_source_id": 7, "name": "Local", "file_path": str(path), "source_type": "sqlite"}]


def query(question, sources):
    return agent.analyze_multi_source_with_chart(question, sources, retain_rows=True)


def resume(reply, prior, sources, intent="query"):
    return route_query_task(1, reply, intent, sources, [{"chart_payload": prior[3]}], [])


@pytest.mark.parametrize("same_month,expected", [(False, (3, 2)), (True, (3, 1))])
def test_refund_cohort_duplicate_partial_and_cross_month(tmp_path, same_month, expected):
    path = tmp_path / "payments.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE purchases(order_id TEXT, order_date TEXT, status TEXT, sales_channel TEXT);
            INSERT INTO purchases VALUES
                ('a','2027-04-02','paid','Partner'),('a','2027-04-02','paid','Partner'),
                ('b','2027-04-04','paid','Partner'),('c','2027-04-03','paid','Partner'),
                ('d','2027-05-01','paid','Partner'),('e','2027-04-06','cancelled','Partner');
            CREATE TABLE credits(original_order_id TEXT, refund_amount INTEGER, refund_date TEXT);
            INSERT INTO credits VALUES ('a',20,'2027-05-03'),('a',20,'2027-05-03'),('a',1,'2027-05-06'),
                ('b',3,'2027-04-21'),('c',0,'2027-04-22'),('d',3,'2027-04-25'),('e',1,'2027-04-27');
        """)
        date_filter = " AND r.refund_date LIKE '2027-04-%'" if same_month else ""
        oracle = db.execute("""
            SELECT COUNT(DISTINCT p.order_id), COUNT(DISTINCT r.original_order_id)
            FROM purchases p LEFT JOIN credits r ON p.order_id=r.original_order_id
                AND r.refund_amount>0""" + date_filter + """
            WHERE p.order_date LIKE '2027-04-%' AND p.status='paid'
        """).fetchone()
    fixtures = source(path)
    first = query("2027-04各渠道退款率是多少？", fixtures)
    assert first[1] is None and first[3]["task_pending"]["kind"] == "operational_scope"
    unsupported = resume("确认按成交月队列，只看特定订单。", first, fixtures)
    assert unsupported[1] is None and "额外筛选" in unsupported[0]
    choice = "确认仅计同月退款" if same_month else "确认按成交月队列"
    result = resume(choice, first, fixtures)
    assert result[3]["query_table"]["rows"] == [["Partner", *oracle, oracle[1] / oracle[0]]]
    assert oracle == expected
    assert result[3]["sql_parameters"] == ["2027-04"] * (2 if same_month else 1)


@pytest.mark.parametrize("bad_refund", ["NULL", "-7"])
def test_refund_scope_or_bad_credit_fails_closed(tmp_path, bad_refund):
    path = tmp_path / "store.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(f"""
            CREATE TABLE 订单(订单号 TEXT, 支付日期 TEXT, 支付状态 TEXT, 渠道 TEXT);
            INSERT INTO 订单 VALUES ('o', '2028-11-02', '已支付', '东区');
            CREATE TABLE 退款(原单号 TEXT, 退款金额 INTEGER);
            INSERT INTO 退款 VALUES ('o', {bad_refund});
        """)
    q = "2028-11各渠道有过退款的已付单占比是多少？"
    notice = query(q, source(path))
    assert notice[1] and "未发布退款率" in notice[0] and "query_table" not in notice[3]
    assert query(q + "排除东区。", source(path))[1] is None
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE 退款 SET 退款金额=9")
        db.execute("INSERT INTO 订单 VALUES ('o', '2028-11-03', '已支付', '西区')")
    assert "query_table" not in query(q, source(path))[3]


def inventory(path, qty_column, rows):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(f"""
            CREATE TABLE levels(sku TEXT, warehouse_id TEXT, snapshot_date TEXT, on_hand INTEGER);
            INSERT INTO levels VALUES ('K9','X3','2028-05-31',15), ('K9','X3','2028-06-30',18),
                ('J4','X3','2028-05-31',80), ('J4','X3','2028-06-30',9);
            CREATE TABLE stockbook(sku TEXT, warehouse_id TEXT, movement_date TEXT,
                event_id TEXT, transaction_type TEXT, {qty_column} INTEGER);
        """)
        db.executemany("INSERT INTO stockbook VALUES ('K9','X3',?,?,?,?)", rows)
        db.execute("INSERT INTO stockbook VALUES ('J4','X3','2028-06-10','other','IN',900)")


INVENTORY = "X3 K9 库存对账，2028-05-31 到 2028-06-30，给期末差异。"


@pytest.mark.parametrize("field,shipment,confirmation", [("signed_quantity", -4, None), ("qty", 4, "确认数量为绝对值")])
def test_inventory_direction_with_duplicates_and_boundaries(tmp_path, field, shipment, confirmation):
    path = tmp_path / "warehouse.db"
    inventory(path, field, [("2028-06-02","i","IN",8), ("2028-06-02","i","IN",8),
                            ("2028-06-06","s","OUT",shipment), ("2028-05-31","begin","IN",50),
                            ("2028-07-01","later","IN",90)])
    answer = query(INVENTORY, source(path))
    if confirmation:
        assert answer[1] is None and "绝对值" in answer[0]
        answer = resume(confirmation, answer, source(path), intent="audit")
    adjustment = f"CASE WHEN transaction_type='OUT' THEN -{field} ELSE {field} END" if confirmation else field
    with closing(sqlite3.connect(path)) as db:
        signed_net = db.execute(f"""
            SELECT SUM({adjustment}) FROM (
                SELECT DISTINCT event_id,movement_date,transaction_type,{field} FROM stockbook
                WHERE sku='K9' AND warehouse_id='X3' AND movement_date > '2028-05-31' AND movement_date <= '2028-06-30')
        """).fetchone()[0]
    assert signed_net == 4
    assert answer[3]["query_table"]["rows"] == [[15, signed_net, 19, 18, -1]]
    assert answer[3]["sql_parameters"][-2:] == ["2028-05-31", "2028-06-30"]


@pytest.mark.parametrize("kind,qty,conflict", [("TRANSFER", 3, False), ("OUT", -3, False), ("IN", 2, True)])
def test_inventory_ambiguous_transfer_contradiction_or_conflicting_event(tmp_path, kind, qty, conflict):
    path = tmp_path / "inventory.db"
    events = [("2028-06-03","x",kind,qty)]
    if conflict:
        events.append(("2028-06-03","x",kind,qty + 1))
    inventory(path, "qty", events)
    first = query(INVENTORY, source(path))
    declined = resume("确认数量为绝对值", first, source(path))
    assert "未发布库存差额" in declined[0] and "query_table" not in declined[3]


def development_replay(tmp_path, case, variant):
    # Phase 5 already exposed these two failures. A replay is a development regression.
    split = Path(__file__).resolve().parents[1] / "evaluation/business_v1/fixtures/holdout"
    dest = tmp_path / "replay"
    prepare_input(split, case, variant, dest)
    return source(dest / "source.sqlite"), json.loads((dest / "request.json").read_bytes())["question"]


def test_original_refund_failure_remains_a_development_regression(tmp_path):
    sources, question = development_replay(tmp_path, "CO07", 0)
    result = route_query_task(1, question, "audit", sources, [], [])
    rows = {row[0]: row[1:] for row in result[3]["query_table"]["rows"]}
    assert rows["App"] == [7, 4, 4 / 7]
    assert rows["门店"] == [5, 0, 0]


def test_original_inventory_failure_requires_period_and_sign_proof(tmp_path):
    sources, question = development_replay(tmp_path, "IN07", 1)
    prior = route_query_task(1, question, "audit", sources, [], [])
    assert prior[1] is None and "期末" in prior[0] and "带符号" in prior[0]
    accepted = resume("确认 期末=2025-02-28；确认数量已带符号", prior, sources)
    assert accepted[3]["query_table"]["rows"] == [[18, 1, 19, 21, 2]]
    stale = [dict(sources[0], file_hash="changed")]
    assert "已变化" in resume("确认数量已带符号", prior, stale)[0]
