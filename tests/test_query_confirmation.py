from contextlib import closing
import sqlite3
from unittest.mock import Mock

from src import agent, chat_db
from test_workbook_ui import app


def add_monthly_source(app, tmp_path):
    db_path = tmp_path / "synthetic_months.db"
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("CREATE TABLE campaign_rows (CY INTEGER, MM TEXT, 月份 TEXT, "
                   "Channel TEXT, Spend REAL, SPD REAL)")
        db.executemany("INSERT INTO campaign_rows VALUES (?,?,?,?,?,?)", [
            (2026, "3", "2026/3", "A", 10, 100),
            (2026, "03月", "2026-04", "B", 20, 200),
            (2026, "04", "2026年3月", "C", 50, 500),
        ])
    cid = app.session_state["active_conversation_id"]
    sid = chat_db.add_data_source("合成数据.db", str(db_path), source_type="sqlite")
    chat_db.link_conversation_data_source(cid, sid)
    app.run()
    return cid, sid


def test_overview_column_labels_and_month_comparison(app, tmp_path, monkeypatch):
    cid, _ = add_monthly_source(app, tmp_path)
    model = Mock(side_effect=AssertionError("Local metadata and comparison must not call the model"))
    monkeypatch.setattr(agent, "_call_llm", model)
    app.chat_input[0].set_value("介绍当前数据源的基本情况").run()
    frame = app.table[-1].value
    assert frame.columns.tolist() == ["项目", "内容"]
    assert dict(frame.itertuples(index=False, name=None)) == {
        "文件名": "合成数据.db", "文件格式": "DB", "原始 Sheet": "—",
        "SQL 表名": "source_1.campaign_rows", "行数": "3", "字段数量": "6",
    }
    app.chat_input[0].set_value("当前数据源包含哪些字段？").run()
    frame = app.table[-1].value
    assert frame.columns.tolist() == ["序号", "字段名", "数据类型"]
    assert frame.iloc[0].tolist() == [1, "CY", "INTEGER"] and len(frame) == 6
    app.chat_input[0].set_value("请核对2026年3月 CY/MM 与月份字段的行数、花费金额及差异").run()
    assert "对比使用的原金额列" in chat_db.get_messages(cid)[-1]["content"]
    app.chat_input[0].set_value("确认用 Spend 字段").run()
    last = chat_db.get_messages(cid)[-1]
    assert last["sql"].startswith("WITH keys")
    assert last["chart_payload"]["sql_parameters"] == ["2026-03", "2026-03"]
    assert last["chart_payload"]["query_table"]["rows"] == [
        ["CY/MM", 2, 1, 0, 2, 30.0], ["月份字段", 2, 1, 0, 2, 60.0],
    ]
    assert "原单位金额差 -30" in last["content"] and not app.exception
    model.assert_not_called()


def test_confirmation_roundtrip_restores_original_query_and_chart(app, tmp_path, monkeypatch):
    cid, sid = add_monthly_source(app, tmp_path)
    original = "按渠道排名展示2026年3月的花费"
    no_model = Mock(side_effect=AssertionError("A paused task must not consume its planning budget"))
    monkeypatch.setattr(agent, "_call_llm", no_model)
    app.chat_input[0].set_value(original).run()
    last = chat_db.get_messages(cid)[-1]
    assert "月份口径" in last["content"] and "原始币种" in last["content"]
    app.chat_input[0].set_value("按 CY/MM").run()
    assert "月份口径" not in chat_db.get_messages(cid)[-1]["content"]
    other = chat_db.create_conversation("另一会话")
    chat_db.link_conversation_data_source(other, sid)
    app.session_state["active_conversation_id"] = other
    app.run()
    app.session_state["active_conversation_id"] = cid
    app.run()
    no_model.assert_not_called()

    app.chat_input[0].set_value("确认指标字段为 Spend，原始币种 USD，倍率 1").run()
    result = chat_db.get_messages(cid)[-1]
    assert not app.exception and 'GROUP BY "Channel"' in result["sql"]
    assert result["chart_payload"]["sql_parameters"] == [1.0, "2026-03"]
    assert result["chart_payload"]["query_snapshot"]["rows"] == [["B", 20.0], ["A", 10.0]]
    assert app.dataframe and app.get("vega_lite_chart")
    profile = chat_db.get_conversation_data_sources(cid)[0]["business_profiles"]["campaign_rows"]
    assert profile["month_basis"] == "pair"
    assert profile["amounts"]["spend"]["currency"] == "USD"
    assert "business_profiles" not in chat_db.get_conversation_data_sources(other)[0]
    app.chat_input[0].set_value(original).run()
    assert chat_db.get_messages(cid)[-1]["sql"] == result["sql"]
    app.chat_input[0].set_value("核对 CY/MM 与月份字段的行数、花费金额及差异").run()
    assert "原单位金额差 -30" in chat_db.get_messages(cid)[-1]["content"]
    no_model.assert_not_called()

def test_month_rank_and_latest_profile_chain(app, tmp_path, monkeypatch):
    path = tmp_path / "campaigns.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE campaigns(CY INTEGER, MM TEXT, 月份 TEXT, "
                   "Brand TEXT, spd REAL, \"spd'000\" REAL, Region TEXT, " +
                   ", ".join(f"Extra{i} TEXT" for i in range(25)) + ")")
        db.executemany("INSERT INTO campaigns(CY,MM,月份,Brand,spd,\"spd'000\",Region) VALUES(?,?,?,?,?,?,?)",
                       [(2026, str(month), f"2026-{month:02}", f"Brand{i:02}", i * month, i / 1000, region)
                        for month in [8, 9] for i in range(1, 14) for region in ("West", "East")])
    cid = app.session_state["active_conversation_id"]
    sid = chat_db.add_data_source("Campaigns.db", str(path), source_type="sqlite")
    chat_db.link_conversation_data_source(cid, sid)
    no_model = Mock(side_effect=AssertionError("Structured query and view changes are local"))
    monkeypatch.setattr(agent, "_call_llm", no_model)
    app.run()

    def send(text):
        app.chat_input[0].set_value(text).run()
        assert not app.exception
        return chat_db.get_messages(cid)[-1]

    send("当前数据源包含哪些字段？")
    fields = app.table[-1].value
    assert len(fields) == 32 and fields.iloc[-1].tolist() == [32, "Extra24", "TEXT"]
    pending = send("2026年9月各品牌的广告投放花费分别是多少？其中 Region=West")
    assert "月份口径" in pending["content"] and not pending["sql"]
    sep = send("确认CY/MM、spd、USD、倍率1。")
    scoped = sep["chart_payload"]["query_intent"]
    assert scoped["source_id"] == sid and scoped["dimensions"] == ["Brand"]
    assert scoped["filters"] == [{"column": "Region", "operator": "=", "value": "West"}]
    assert sep["chart_payload"]["query_table"]["rows"][0] == ["Brand13", 117.0]
    aug = send("那8月份呢？")
    assert aug["chart_payload"]["query_intent"] == {**scoped, "month": 8}
    assert aug["chart_payload"]["query_table"]["rows"][0] == ["Brand13", 104.0]
    top = send("只展示前十名。")
    reduced = top["chart_payload"]["query_table"]["rows"]
    assert len(reduced) == 10 and top["sql"] is None
    chart = send("画图。")
    assert chart["chart_payload"]["data"] == reduced
    explanation = send("解释刚才执行的SQL。")
    assert explanation["chart_payload"]["history_sql"] == [
        {"sql": aug["sql"], "parameters": [1.0, "2026-08", "West"]},
    ]
    assert "2026-08" in explanation["content"] and "Brand" in explanation["content"]
    changed = send("以后金额倍率改为2")
    assert "已更新" in changed["content"]
    reread = send("换到九月")
    assert reread["chart_payload"]["query_table"]["rows"][0] == ["Brand13", 234.0]
    assert reread["chart_payload"]["query_intent"] == {**scoped, "multiplier": 2.0}
    no_model.assert_not_called()
