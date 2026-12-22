import sqlite3
from contextlib import closing

import pytest

from evaluation.business_v1.build import prepare_input
from evaluation.business_v1.runner import DEV
from src.query_reliability import run_query
from test_agent_reliability_phase4 import query, resume, sources, sql_model


AD03_SQL = ("WITH rev AS (SELECT SUM(a.attributed_cents) AS attributed_revenue FROM source_1.attribution a "
            "WHERE a.window = '7d'), spend AS (SELECT SUM(d.spend_cents) AS ad_spend FROM source_1.delivery d "
            "JOIN source_1.product_dim p ON p.sku = d.sku WHERE business_month(d.event_day) = '2025-02' "
            "AND p.brand <> '晚桥') SELECT CAST(rev.attributed_revenue AS REAL) / NULLIF(spend.ad_spend, 0) "
            "AS return_ratio, rev.attributed_revenue AS attributed_revenue, spend.ad_spend AS ad_spend "
            "FROM rev CROSS JOIN spend")

AD03_JOINED = ("WITH spend AS (SELECT SUM(d.spend_cents) AS ad_spend FROM source_1.delivery d "
               "JOIN source_1.product_dim p ON d.sku = p.sku WHERE business_month(d.event_day) = '2025-02' AND p.brand <> '晚桥'), "
               "revenue AS (SELECT SUM(a.attributed_cents) AS attributed_revenue FROM source_1.attribution a "
               "JOIN source_1.delivery d ON a.delivery_id = d.delivery_id JOIN source_1.product_dim p ON d.sku = p.sku "
               "WHERE a.window = '7d' AND business_month(d.event_day) = '2025-02' AND p.brand <> '晚桥') "
               "SELECT CAST(r.attributed_revenue AS REAL) / s.ad_spend AS return_ratio, r.attributed_revenue AS attributed_revenue, "
               "s.ad_spend AS ad_spend FROM revenue r CROSS JOIN spend s")

AD04_SQL = ("SELECT business_month(d.event_day) AS month, SUM(d.clicks) AS metric_numerator, "
            "SUM(d.impressions) AS metric_denominator, CASE WHEN SUM(d.impressions) = 0 THEN NULL ELSE "
            "1.0 * SUM(d.clicks) / SUM(d.impressions) END AS metric_value FROM source_1.delivery d "
            "JOIN source_1.product_dim p ON d.sku = p.sku WHERE p.brand = '晚桥' AND business_date(d.event_day) >= '2024-12-01' "
            "AND business_date(d.event_day) < '2025-02-01' GROUP BY business_month(d.event_day) ORDER BY month")


@pytest.fixture
def advertising(tmp_path):
    dest = tmp_path / "inputs"
    prepare_input(DEV, "AD03", 0, dest)
    return [{"data_source_id": 1, "source_type": "sqlite", "file_path": str(dest / "source.sqlite"), "name": "synthetic"}]


def confirmed_return(advertising):
    _, _, _, pending = query("2025年2月的投产比是多少？看晚桥以外的品牌。", advertising)
    return resume("我要ROAS，按7天归因收入除以投放金额；保留零成本赠送记录。", advertising, pending)


def test_original_unscoped_numerator_is_never_executed_and_recomputes_from_shared_cohort(advertising, monkeypatch):
    model = sql_model(monkeypatch, AD03_SQL)
    actual = []

    def record(*args, **kwargs):
        actual.append((args[1], kwargs["parameters"]))
        return run_query(*args, **kwargs)

    monkeypatch.setattr("src.agent.run_query", record)
    answer, statement, _, result = confirmed_return(advertising)
    assert len(actual) == 1 and actual[0][0] != AD03_SQL and actual[0][0] == statement
    assert actual[0][1] == ("2025-02", "晚桥", "7d")
    assert "6.442969" not in answer and "50951" not in answer
    assert result["query_table"]["rows"][0] == pytest.approx([16265, 7908, 2.0567779463834093])
    evidence = result["derived_lineage"]
    assert evidence["sql"] == statement and evidence["parameters"] == list(actual[0][1])
    assert evidence["inputs"]["attributed_revenue"]["table"] == "attribution"
    assert evidence["inputs"]["ad_spend"]["table"] == "delivery"
    assert evidence["method"] == "shared_cohort" and evidence["cohort_integrity"]
    model.assert_called_once()


@pytest.mark.parametrize("proposal", [
    # Only the brand reaches the numerator; its other filters cannot be trusted as a complete scope.
    AD03_SQL.replace("WHERE a.window = '7d'", "JOIN source_1.delivery f ON f.delivery_id=a.delivery_id "
                    "JOIN source_1.product_dim p ON p.sku=f.sku WHERE a.window = '7d' AND p.brand <> '晚桥'"),
    # Only the month reaches the numerator.
    AD03_SQL.replace("WHERE a.window = '7d'", "JOIN source_1.delivery f ON f.delivery_id=a.delivery_id "
                    "WHERE a.window = '7d' AND business_month(f.event_day) = '2025-02'"),
    # Denominator scope is wrong even though a matching brand token exists elsewhere.
    AD03_SQL.replace("AND p.brand <> '晚桥'", "AND p.brand = '晚桥'"),
    AD03_SQL.replace("AND p.brand <> '晚桥'", ""),
    # Window remains, but no active denominator month predicate.
    AD03_SQL.replace("business_month(d.event_day) = '2025-02'", "d.channel = 'Search'"),
    # A filtered scalar subquery is not the outer denominator scope.
    AD03_SQL.replace("SUM(d.spend_cents)", "(SELECT SUM(spend_cents) FROM source_1.delivery)"),
    # Month occurs only in an unused/nested branch (the original source is still unrestricted).
    AD03_SQL.replace("business_month(d.event_day) = '2025-02'", "EXISTS (SELECT 1 FROM source_1.delivery q WHERE business_month(q.event_day) = '2025-02')"),
])
def test_unsupported_or_inconsistent_operand_scope_publishes_nothing(advertising, monkeypatch, proposal):
    sql_model(monkeypatch, proposal)
    executed = []
    monkeypatch.setattr("src.agent.run_query", lambda *a, **kw: executed.append(a))
    answer, sql, _, payload = confirmed_return(advertising)
    assert sql is None and "query_table" not in payload and not executed
    assert payload["result_status"]["execution"] == "NOT_RUN"
    assert "6.442969" not in answer


def test_reused_base_declines_unresolved_brand_and_duplicate_join_key(advertising, monkeypatch):
    path = advertising[0]["file_path"]
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("INSERT INTO product_dim VALUES ('A1', '冲突品牌', '复制品', '')")
    sql_model(monkeypatch, AD03_SQL)
    answer, sql, _, payload = confirmed_return(advertising)
    assert sql and payload["derived_lineage"]["cohort_integrity"] is False
    assert payload["query_table"]["rows"] == [[None, None, None]]
    assert "查询未返回可用数值" in answer


def test_registered_ctr_keeps_each_group_but_blocks_opaque_cross_range_ratio(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript("""CREATE TABLE touchpoints(activity_date TEXT, Channel TEXT, 点击量 INTEGER, 曝光量 INTEGER);
        INSERT INTO touchpoints VALUES ('2026-03-05','mail',3,12),('2026-03-05','push',4,8),
        ('2026-03-06','push',NULL,4),('2026-03-07','web',0,0),('2026-02-06','mail',99,100);""")
    own = [{"data_source_id": 9, "source_type": "sqlite", "file_path": str(path), "name": "synthetic"}]
    direct = """SELECT Channel, SUM(点击量) AS metric_numerator, SUM(曝光量) AS metric_denominator,
    1.0 * SUM(点击量)/NULLIF(SUM(曝光量),0) AS metric_value FROM source_1.touchpoints
    WHERE business_month(activity_date)='2026-03' GROUP BY Channel ORDER BY Channel"""
    opaque = direct.replace("SUM(点击量) AS metric_numerator",
                            "(SELECT SUM(点击量) FROM source_1.touchpoints) AS metric_numerator")
    sql_model(monkeypatch, direct, opaque)
    _, sql, _, grouped = query("2026年3月各渠道点击率", own)
    assert sql == grouped["derived_lineage"]["sql"]
    assert grouped["query_table"]["rows"] == [["mail", 3, 12, .25], ["push", None, 12, None], ["web", 0, 0, None]]
    _, sql, _, rejected = query("2026年3月各渠道点击率", own)
    assert sql is None and rejected["result_status"]["reason"] == "DERIVED_SCOPE_UNVERIFIED"


def test_explicit_cross_group_comparison_operands_stay_group_local(sources, monkeypatch):
    statement = """SELECT booking_date, SUM(income) AS attributed_revenue, SUM(outlay) AS ad_spend,
        1.0*SUM(income)/NULLIF(SUM(outlay),0) AS return_ratio FROM source_1.invoice
        WHERE business_month(booking_date)='2025-04' AND attribution_days=14 GROUP BY booking_date ORDER BY booking_date"""
    sql_model(monkeypatch, statement)
    _, _, _, result = query("对比2025年4月不同日期，按记录日期分组，按14天归因计算ROI（收入减花费后除以花费）", sources)
    assert result["query_diagnostic"]["stage"] == "公式校验失败"
    sql_model(monkeypatch, statement.replace("1.0*SUM(income)", "1.0*(SUM(income)-SUM(outlay))"))
    _, _, _, result = query("对比2025年4月不同日期，按记录日期分组，按14天归因计算ROI（收入减花费后除以花费）", sources)
    assert result["query_table"]["rows"] == [["2025-04-01", 30, 10, 2], ["2025-04-06", 4, 0, None]]


@pytest.mark.parametrize("missing", [False, True])
def test_cross_source_template_generalizes_to_new_names_and_keeps_only_measured_amount(tmp_path, monkeypatch, missing):
    path = tmp_path / "alternate.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript("""CREATE TABLE sends(batch_key TEXT, posted_on TEXT, Brand TEXT, spending_cents INTEGER);
        CREATE TABLE responses(batch_key TEXT, attributed_revenue_cents INTEGER, attribution_days INTEGER);
        INSERT INTO sends VALUES ('batch-A','2026-08-01','青竹',30),('batch-B','2026-08-02','丁香',90),
        ('batch-C','2026-07-02','青竹',60);
        INSERT INTO responses VALUES ('batch-B',999,5),('batch-C',123,5),('batch-A',555,15);""")
        if not missing:
            conn.execute("INSERT INTO responses VALUES ('batch-A',120,5)")
    new = [{"data_source_id": 7, "source_type": "sqlite", "file_path": str(path), "name": "alternate"}]
    sql_model(monkeypatch, """WITH earned AS (SELECT SUM(attributed_revenue_cents) AS gross
        FROM source_1.responses WHERE attribution_days=5), paid AS (SELECT SUM(spending_cents) AS cost
        FROM source_1.sends WHERE business_month(posted_on)='2026-08' AND Brand <> '丁香')
        SELECT earned.gross AS attributed_revenue, paid.cost AS ad_spend,
        1.0*earned.gross/NULLIF(paid.cost,0) AS return_ratio FROM earned CROSS JOIN paid""")
    answer, _, _, payload = query("2026年8月排除丁香，按5天归因计算整体ROAS", new)
    assert payload["derived_lineage"]["parameters"] == ["2026-08", "丁香", 5]
    assert payload["query_table"]["rows"] == ([[None, 30, None]] if missing else [[120, 30, 4]])
    if missing:
        assert answer.startswith("部分完成")


def test_joined_aliased_ctes_rebuild_on_the_same_verified_cohort(advertising, monkeypatch):
    model = sql_model(monkeypatch, AD03_JOINED)
    answer, sql, _, result = confirmed_return(advertising)
    assert sql != AD03_JOINED and "WITH cohort AS" in sql
    assert result["query_table"]["rows"][0] == pytest.approx([16265, 7908, 2.0567779463834093])
    assert result["derived_lineage"]["parameters"] == ["2025-02", "晚桥", "7d"]
    assert "2.056777" in answer
    model.assert_called_once()


@pytest.mark.parametrize("bad", [AD03_JOINED.replace("a.delivery_id = d.delivery_id", "a.delivery_id = d.sku"),
                                 AD03_JOINED.replace("AND p.brand <> '晚桥') SELECT", "AND p.brand = '晚桥') SELECT")])
def test_joined_cte_scope_disagreement_is_still_blocked(advertising, monkeypatch, bad):
    sql_model(monkeypatch, bad)
    _, sql, _, result = confirmed_return(advertising)
    assert sql is None and result["result_status"]["reason"] == "DERIVED_SCOPE_UNVERIFIED"


def test_cross_year_ctr_rebuilds_bounded_date_sql_and_delivers_line_chart(tmp_path, monkeypatch):
    dest = tmp_path / "inputs"
    prepare_input(DEV, "AD04", 0, dest)
    own = [{"data_source_id": 9, "source_type": "sqlite", "file_path": str(dest / "source.sqlite"), "name": "synthetic"}]
    model = sql_model(monkeypatch, AD04_SQL)
    answer, sql, _, payload = query("画出晚桥2024年12月到2025年1月的月度点击率，用点击和曝光总和计算。", own)
    assert sql != AD04_SQL and payload["sql_parameters"] == ["2024-12-01", "2025-02-01"] * 2 + ["晚桥"]
    assert payload["derived_lineage"]["monthly_span"] == ["2024-12", "2025-01"]
    assert payload["query_table"]["rows"] == [["2024-12", 13, 360, 13 / 360], ["2025-01", 13, 360, 13 / 360]]
    assert payload["spec"]["type"] == "line" and payload["spec"]["y"] == "metric_value"
    assert "2024-12" in answer and "2025-01" in answer
    model.assert_called_once()


def test_monthly_rebuild_new_fields_entities_years_and_unknown_relationship(tmp_path, monkeypatch):
    path = tmp_path / "monthly.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript("""CREATE TABLE touchpoints(campaign_code TEXT, posted_on TEXT, 点击量 INT, 曝光量 INT);
        CREATE TABLE labels(campaign_code TEXT, other_code TEXT, 品牌 TEXT);
        INSERT INTO labels VALUES ('c','c','松竹'),('d','d','竹月');
        INSERT INTO touchpoints VALUES ('c','2026-12-31',3,20),('c','2027/1/1',4,10),
        ('c','2027-02-01',9,10),('d','2026-12-30',8,10);""")
    own = [{"data_source_id": 9, "source_type": "sqlite", "file_path": str(path), "name": "synthetic"}]
    proposal = """SELECT business_month(t.posted_on) AS month, SUM(t.点击量) AS metric_numerator,
    SUM(t.曝光量) AS metric_denominator, SUM(t.点击量)*1.0/SUM(t.曝光量) AS metric_value
    FROM source_1.touchpoints t JOIN source_1.labels l ON t.campaign_code=l.campaign_code
    WHERE l.品牌='松竹' AND business_month(t.posted_on) IN ('2026-12','2027-01') GROUP BY month ORDER BY month"""
    sql_model(monkeypatch, proposal, proposal.replace("=l.campaign_code", "=l.other_code"),
              proposal.replace("'2026-12','2027-01'", "'2027-01','2027-02'"), proposal)
    question = "画出松竹2026年12月到2027年1月的月度点击率"
    _, _, _, result = query(question, own)
    assert result["query_table"]["rows"] == [["2026-12", 3, 20, .15], ["2027-01", 4, 10, .4]]
    for _ in range(2):
        _, sql, _, result = query(question, own)
        assert sql is None and result["result_status"]["reason"] == "DERIVED_SCOPE_UNVERIFIED"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("INSERT INTO labels VALUES ('c','c','松竹')")
    answer, sql, _, result = query(question, own)
    assert sql and "唯一性" in answer and "query_table" not in result
    assert result["derived_lineage"]["cohort_integrity"] is False
