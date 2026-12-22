import sqlite3
from contextlib import closing
from math import isclose
from unittest.mock import Mock

import pytest

from src import agent, chat_db
from src.product_workflow import (_names_from, _request, active_task, apply_reply, dimensions_from, finish, manual_validate,
                                  problems, save_resume, start_task)
from test_workbook_ui import app


ORIGINAL_QUESTIONS = (
    "兰蔻持妆粉底液Y25 by media type→by media→by format金额，整理成表格",
    "兰蔻持妆粉底液Y25 根据 media type media 和 format金额三个指标，整理成表格",
)
ORIGINAL_COMPARISON = (
    "对比兰蔻持妆粉底液、植村秀小方瓶和 NARS 超方瓶在 2025 年 7–12 月的投放结构。"
    "沿用 CY/MM 和 spd 原口径，按 Media Type → Media → 媒体点位（Format）分组。"
    "将相同媒体组合放在同一行，分别列出三款产品的投放金额，以及该金额占各自同期总投放金额的比例。"
    "请整理成一张表，并列出各产品合计。"
)


def test_original_comparison_retains_the_complete_request():
    assert _names_from(ORIGINAL_COMPARISON) == ["兰蔻持妆粉底液", "植村秀小方瓶", "NARS 超方瓶"]
    request = _request(ORIGINAL_COMPARISON, dimensions_from(ORIGINAL_COMPARISON))
    assert request["target"] == {"kind": "custom", "start": "2025-07", "end": "2025-12"}
    assert request["raw_field"] == "spd" and request["basis"] == "pair"
    assert request["format_label"] == "媒体点位" and request["dimensions"] == ["media_type", "media", "format"]
    assert request["share"] == "own" and request["table_only"]


@pytest.mark.parametrize("question", ORIGINAL_QUESTIONS)
def test_original_request_keeps_only_the_product(question):
    assert _names_from(question) == ["兰蔻持妆粉底液"]
    assert dimensions_from(question) == ["media_type", "media", "format"]


@pytest.fixture
def product_source(tmp_path):
    path = tmp_path / "ads.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE Ads(Brand TEXT, Product TEXT, "产品昵称" TEXT, "Product Line" TEXT,
           CY INTEGER, MM INTEGER, FY TEXT, spd REAL, "spd'000" REAL,
           "Media Type" TEXT, Media TEXT, "媒体点位" TEXT, "媒体点位类型" TEXT, "媒体点位子类" TEXT)""")
        db.executemany("INSERT INTO Ads VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
            ("Ámber", "光感粉底", "光瓶,小光瓶", "底妆", 2025, 7, "FY2026", 100, .1, "Social", "A", "Feed", "Video", "X"),
            (" AMBER ", "光感粉底", None, "底妆", 2025, 8, "FY2026", 50, .05, "Display", "B", "Banner", "Image", "Y"),
            ("Nova", "水润粉底", "水瓶", "底妆", 2025, 7, "FY2026", 90, .09, "Display", "B", "Banner", "Image", "Y"),
            ("Nova", "水润粉底", "", "底妆", 2025, 8, "FY2026", 10, .01, "Social", "C", "Feed", "Video", "X"),
            ("Orchid", "雾感粉底", "方瓶", "底妆", 2025, 7, "FY2026", 200, .2, "Social", "A", "Feed", "Video", "X"),
            ("Orchid", "雾感轻盈粉底", "方瓶,轻盈瓶", "底妆", 2025, 7, "FY2026", 30, .03, "Display", "B", "Banner", "Image", "Y"),
            ("Orchid", "方瓶", "别名", "底妆", 2025, 8, "FY2026", 999, .999, "OTV", "D", "Pre", "Video", "Z"),
            ("Nova", "水润粉底", None, "底妆", 2025, 9, "FY2026", 0, 0, "Social", "C", "Feed", "Video", "X"),
        ])
    return {"file_path": str(path), "source_type": "sqlite", "data_source_id": 1, "name": "Synthetic",
            "business_profiles": {"Ads": {"aliases": {"Brand": {"Amber": ["琥珀", "Lancôme test"]}}}}}


def test_unique_product_coverage_all_standard_rows_and_fy_empty(product_source):
    sources = [product_source]
    task = start_task("琥珀小光瓶 Y25 整体投资金额", sources, [])
    assert task["groups"][0]["brand_term"] == "琥珀"
    assert task["groups"][0]["product_term"] == "小光瓶"
    assert task["groups"][0]["selected"] == [0]
    assert task["coverage_options"]["natural"]["partial"]
    assert task["coverage_options"]["fy"]["records"] == 0
    assert apply_reply(task, "确认自然年并接受部分覆盖")
    answer, sql, _, payload = finish(task, sources)
    e, = payload["product_evidence"]["products"]
    assert e["matched_rows"] == 2 and e["empty_nickname_rows"] == 1 and e["total"] == 150
    assert "源表金额，币种未标注" in answer
    assert 'COLLATE BINARY = c.product' in sql and "2025-01" in payload["sql_parameters"]
    task["period"] = {"kind": "fy", "year": 2025}
    answer, _, _, payload = finish(task, sources)
    assert "无匹配记录" in answer and payload["product_evidence"]["products"][0]["total"] is None
    assert payload["query_diagnostic"]["stage"] == "无匹配记录"
    assert payload["result_status"]["execution"] == "SUCCEEDED"
    assert payload["result_status"]["matches"] == "EMPTY"
    assert payload["result_status"]["metrics"][0]["reason"] == "NO_MATCHING_RECORDS"
    task = start_task("ＮＯＶＡ水瓶 2025年9月 投了多少", sources, [])
    _, _, _, payload = finish(task, sources)
    assert payload["product_evidence"]["products"][0]["total"] == 0
    assert payload["query_diagnostic"]["stage"] == "执行成功"


def test_colliding_candidates_manual_value_and_aligned_shares(product_source):
    sources = [product_source]
    task = start_task("琥珀小光瓶、NOVA水瓶、Orchid方瓶 2025年7–8月 三级媒体金额占比对比", sources, [])
    _, sql, _, pending = finish(task, sources)
    assert not sql and pending["task_pending"]
    options = task["groups"][2]["candidates"]
    assert len(options) == 3 and task["groups"][2]["selected"] == []
    with pytest.raises(ValueError, match="没有这组"):
        manual_validate(task, sources, [(2, "Orchid", "不存在的值")])
    assert apply_reply(task, "确认雾感粉底、雾感轻盈粉底，使用媒体点位，占各产品自身总额")
    _, _, _, payload = finish(task, sources)
    evidence = payload["product_evidence"]
    assert [x["total"] for x in evidence["products"]] == [150, 100, 230]
    assert evidence["dimensions"] == ["Media Type", "Media", "媒体点位"]
    rows = payload["query_table"]["rows"]
    assert len(rows) == 3 and all(isclose(sum(r[i] for r in rows if r[i] is not None), 1) for i in (4, 6, 8))
    assert any(r[3:5] == [None, None] for r in rows)


def test_regular_chat_card_resume_cancel_and_sources_are_isolated(app, product_source, monkeypatch):
    cid = app.session_state["active_conversation_id"]
    sid = chat_db.add_data_source("Synthetic", product_source["file_path"], source_type="sqlite")
    chat_db.link_conversation_data_source(cid, sid)
    chat_db.save_business_profile(cid, sid, "Ads", product_source["business_profiles"]["Ads"])
    never = Mock(side_effect=AssertionError("Scoped product analysis stays local"))
    monkeypatch.setattr(agent, "_call_llm", never)
    app.run()
    app.chat_input[0].set_value("琥珀小光瓶 Y25 整体投资金额").run()
    pending_id, pending = active_task(chat_db.get_messages(cid))
    assert pending["groups"][0]["selected"] == [0] and not app.exception
    app.run()
    app.chat_input[0].set_value("确认自然年并接受部分覆盖，记住此映射").run()
    result = chat_db.get_messages(cid)[-1]
    assert result["chart_payload"]["product_evidence"]["products"][0]["total"] == 150
    assert not save_resume(cid, pending_id, pending)
    app.chat_input[0].set_value("按 Media Type 拆一下").run()
    assert len(chat_db.get_messages(cid)[-1]["chart_payload"]["query_table"]["rows"]) == 2
    app.chat_input[0].set_value("再拆到 Media 和 Format").run()
    assert active_task(chat_db.get_messages(cid))[1]["dimensions"] == ["media_type", "media", "format"]
    app.chat_input[0].set_value("取消任务").run()
    assert active_task(chat_db.get_messages(cid)) == (None, None)
    other = chat_db.create_conversation("隔离会话")
    chat_db.link_conversation_data_source(other, sid)
    assert not chat_db.get_conversation_data_sources(other)[0].get("business_profiles")
    assert not app.exception
    never.assert_not_called()


def test_confirmation_card_validates_manual_values_and_remembers_products(app, product_source):
    cid = app.session_state["active_conversation_id"]
    sid = chat_db.add_data_source("Synthetic", product_source["file_path"], source_type="sqlite")
    chat_db.link_conversation_data_source(cid, sid)
    app.run()
    question = "Orchid方瓶 2025年7–8月 投了多少"
    app.chat_input[0].set_value(question).run()
    pending_id, pending = active_task(chat_db.get_messages(cid))
    key = f"product.{cid}.{pending_id}"
    assert len(pending["groups"][0]["candidates"]) == 3
    app.text_input(key=key+".brand.0").set_value("Orchid")
    app.text_input(key=key+".manual.0").set_value("不存在")
    next(b for b in app.button if b.label == "确认并继续查询").click().run()
    assert any("没有这组" in e.value for e in app.error)
    assert active_task(chat_db.get_messages(cid))[0] == pending_id
    app.text_input(key=key+".manual.0").set_value("雾感粉底")
    app.radio(key=key+".remember").set_value("记住此映射")
    next(b for b in app.button if b.label == "确认并继续查询").click().run()
    last = chat_db.get_messages(cid)[-1]
    assert last["chart_payload"]["product_evidence"]["products"][0]["total"] == 200
    app.chat_input[0].set_value(question).run()
    assert chat_db.get_messages(cid)[-1]["chart_payload"]["product_evidence"]["products"][0]["total"] == 200
    next(b for b in app.button if b.label == "更正产品映射").click().run()
    assert active_task(chat_db.get_messages(cid))[1]["groups"][0]["selected"] == []


@pytest.mark.parametrize("template, period_kind", [
    ("{} Y25 by Media Type 金额", None),
    ("{}2025年按 Media Type 分别金额是多少？", "natural"),
])
def test_product_amount_grouping_uses_confirmed_scope(app, product_source, monkeypatch, template, period_kind):
    path = product_source["file_path"]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('ALTER TABLE Ads ADD COLUMN "日期" TEXT')
        db.execute('UPDATE Ads SET "日期" = ? WHERE Brand = ?', ("2025-07-15", "Ámber"))
        db.execute('INSERT INTO Ads SELECT Brand, ?, NULL, "Product Line", CY, MM, FY, ?, ?,'
                   '"Media Type", Media, "媒体点位", "媒体点位类型", "媒体点位子类", "日期" '
                   'FROM Ads WHERE Brand = ?', ("光感粉底饼", 900, .9, "Ámber"))
    cid = app.session_state["active_conversation_id"]
    sid = chat_db.add_data_source("Synthetic", path, source_type="sqlite")
    chat_db.link_conversation_data_source(cid, sid)
    chat_db.save_business_profile(cid, sid, "Ads", product_source["business_profiles"]["Ads"])
    model = Mock(side_effect=AssertionError("Products with confirmed scope must use local SQL"))
    monkeypatch.setattr(agent, "_call_llm", model)
    app.run()

    def ask(text):
        app.chat_input[0].set_value(text).run()
        assert not app.exception
        return chat_db.get_messages(cid)[-1]

    pending = ask(template.format("琥珀光感粉底"))
    task = pending["chart_payload"]["task_pending"]
    assert not pending["sql"] and task["dimensions"] == ["media_type"]
    assert task["groups"][0]["original"] == "琥珀光感粉底"
    assert task["groups"][0]["selected"] == [0]
    assert (task["period"] or {}).get("kind") == period_kind
    assert task["coverage_options"]["natural"]["months"] == ["2025-07", "2025-08", "2025-09"]
    result = ask("确认采用 2025年7–12月，使用 spd")
    payload = result["chart_payload"]
    products = payload["product_evidence"]["products"]
    assert [(p["matched_rows"], p["total"]) for p in products] == [(2, 150)]
    assert dict(payload["query_table"]["rows"]) == {"Social": 100, "Display": 50}
    assert 'business_month(t."CY", t."MM") BETWEEN ? AND ?' in result["sql"]
    assert 't."Brand" COLLATE BINARY = c.brand AND t."Product" COLLATE BINARY = c.product' in result["sql"]
    assert "日期" not in result["sql"] and "LIKE" not in result["sql"].upper()
    assert "光感粉底饼" not in payload["sql_parameters"]
    assert payload["sql_parameters"][-3:] == [1, "2025-07", "2025-12"]

    media = ask("by Media")
    assert media["chart_payload"]["product_evidence"]["dimensions"] == ["Media Type", "Media"]
    fmt = ask("by Format")
    assert not fmt["sql"] and fmt["chart_payload"]["task_pending"]["dimensions"] == ["media_type", "media", "format"]
    confirmed = ask("选择媒体点位")
    assert confirmed["chart_payload"]["product_evidence"]["dimensions"] == ["Media Type", "Media", "媒体点位"]
    model.assert_not_called()


@pytest.mark.parametrize("first,second", [(0, 1), (1, 0)])
def test_formats_and_original_question_routes_with_other_schema(app, tmp_path, monkeypatch, first, second):
    path = tmp_path / "other.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE Other(品牌 TEXT, 标准品名 TEXT, 年份 INTEGER, 月份编号 INTEGER,
                       投放花费 REAL, 渠道类型 TEXT, 渠道 TEXT, "广告形式" TEXT, "落地页形式" TEXT,
                       "媒体点位" TEXT, "媒体点位类型" TEXT, "媒体点位子类" TEXT)""")
        db.executemany("INSERT INTO Other VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", [
            ("Acme", "晴日防晒", 2025, 7, 40, "Video", "Stream", "Clip", "Shop", "Pre", "X", "A"),
            ("Acme", "晴日防晒", 2025, 7, 20, "Video", "Stream", "Clip", "Shop", "  ", "X", "A"),
            ("Acme", "晴日防晒", 2025, 8, 30, "Video", "Stream", "Clip", "Shop", None, "X", "A"),
            ("Acme", "防晒啫喱", 2025, 7, 999, "Video", "Stream", "Clip", "Shop", "Pre", "X", "A"),
        ])
    cid = app.session_state["active_conversation_id"]
    sid = chat_db.add_data_source("Other", str(path), source_type="sqlite")
    chat_db.link_conversation_data_source(cid, sid)
    model = Mock(side_effect=AssertionError("Structured request must stay in the local flow"))
    monkeypatch.setattr(agent, "_call_llm", model)
    app.run()

    def ask(text):
        app.chat_input[0].set_value(text).run()
        assert not app.exception
        return chat_db.get_messages(cid)[-1]

    questions = [p.replace("兰蔻持妆粉底液", "Acme晴日防晒") for p in ORIGINAL_QUESTIONS]
    msg = ask(questions[first])
    task = msg["chart_payload"]["task_pending"]
    assert not msg["sql"] and problems(task) == ["统计期间", "Format 对应字段"]
    assert task["scope"]["dimensions"] == {"media_type": "渠道类型", "media": "渠道"}
    assert task["coverage_options"]["natural"]["months"] == ["2025-07", "2025-08"]
    expected_formats = {"广告形式", "落地页形式", "媒体点位", "媒体点位类型", "媒体点位子类"}
    assert set(task["scope"]["formats"]) == expected_formats
    format_widget = next(w for w in app.selectbox if w.label == "Format 对应字段")
    assert {label.split(" · ")[0] for label in format_widget.options} == expected_formats
    msg = ask("确认自然年并接受部分覆盖")
    assert not msg["sql"] and problems(msg["chart_payload"]["task_pending"]) == ["Format 对应字段"]
    assert not any(w.label == "统计期间" for w in app.selectbox)
    msg = ask("选择媒体点位或媒体点位类型")
    assert not msg["sql"] and problems(msg["chart_payload"]["task_pending"]) == ["Format 对应字段"]
    msg = ask("选择媒体点位")
    followup = ask(questions[second])
    for result in (msg, followup):
        payload = result["chart_payload"]
        details = payload["product_evidence"]
        assert payload["query_table"]["columns"] == ["渠道类型", "渠道", "媒体点位", "金额"]
        assert sorted((r[2], r[3]) for r in payload["query_table"]["rows"]) == [("Pre", 40), ("（未填写）", 50)]
        assert details["blank_dimensions"]["媒体点位"] == 2
        assert details["validation"]["row_counts_match"]
        assert details["validation"]["amounts_match"] == [True]
        assert details["products"][0]["independent_total"] == 90
        assert payload["sql_parameters"][:4] == [0, "Acme", "晴日防晒", 1]
        assert payload["query_diagnostic"]["retries"] == 0
        assert not payload.get("spec")
    model.assert_not_called()


def test_saved_product_format_is_revalidated_after_cache_revision(product_source):
    from src.query_confirmation import source_revision
    from src.query_engine import build_schema_info

    sources = [product_source]
    profile = product_source["business_profiles"]["Ads"]
    profile["product_scope_revision"] = source_revision(sources, build_schema_info(sources))
    profile["product_format"] = "媒体点位"
    profile["product_periods"] = {"2025": {"period": {"kind": "custom", "start": "2025-07", "end": "2025-08"},
                                           "accepted": True}}
    question = "琥珀小光瓶 Y25 by media type→by media→by format金额，整理成表格"
    assert not problems(start_task(question, sources, []))
    with closing(sqlite3.connect(product_source["file_path"])) as db, db:
        db.execute('ALTER TABLE Ads RENAME COLUMN "媒体点位" TO "placement"')
    pending = start_task(question, sources, [])
    assert problems(pending) == ["统计期间", "Format 对应字段"]
    assert "媒体点位" not in pending["scope"]["formats"] and "placement" in pending["scope"]["formats"]


@pytest.mark.parametrize("question, products, dimensions, wants_share", [
    ("比较NOVA水瓶与琥珀小光瓶于2025/07至2025/08的投放金额。按 Media Type 分组，用一张表展示。",
     ["NOVA水瓶", "琥珀小光瓶"], ["Media Type"], False),
    ("琥珀小光瓶在2025年8月的投放金额。沿用 spd 原口径，按媒体类型、媒体及媒体点位（Format）分组。",
     ["琥珀小光瓶"], ["Media Type", "Media", "媒体点位"], False),
    ("在2025年7月至8月比较琥珀小光瓶和NOVA水瓶的投放金额。按 Media Type → Media → 媒体点位分组。"
     "展示占各款同期总花费的比例。",
     ["琥珀小光瓶", "NOVA水瓶"], ["Media Type", "Media", "媒体点位"], True),
])
def test_comparison_rewrites_use_same_scope(product_source, question, products, dimensions, wants_share):
    task = start_task(question, [product_source], [])
    assert not problems(task)
    _, sql, _, payload = finish(task, [product_source])
    assert sql and [g["original"] for g in task["groups"]] == products
    assert payload["product_evidence"]["dimensions"] == dimensions
    assert bool(payload["product_evidence"]["denominator"]) == wants_share


def test_multiproduct_confirmation_only_asks_for_missing_mapping(app, product_source, monkeypatch):
    cid = app.session_state["active_conversation_id"]
    sid = chat_db.add_data_source("Synthetic", product_source["file_path"], source_type="sqlite")
    chat_db.link_conversation_data_source(cid, sid)
    profile = product_source["business_profiles"]["Ads"]
    chat_db.save_business_profile(cid, sid, "Ads", profile)
    model = Mock(side_effect=AssertionError("Structured product comparisons must stay local"))
    monkeypatch.setattr(agent, "_call_llm", model)
    app.run()
    query = "比较NOVA水瓶、Orchid方瓶和琥珀小光瓶在2025年7–9月的投放结构。使用 CY/MM 和 spd 原口径。" \
            "按 Media Type → Media → 媒体点位（Format）分组，列出金额及占各自同期总投放金额的比例。用表格展示。"
    app.chat_input[0].set_value(query).run()
    _, pending = active_task(chat_db.get_messages(cid))
    assert problems(pending) == ["标准品牌 / 产品"]
    assert [g["selected"] for g in pending["groups"]] == [[0], [], [0]]
    assert pending["period"]["end"] == "2025-09" and pending["basis"] == "pair"
    assert (pending["amount"], pending["format"], pending["share"]) == ("spd", "媒体点位", "own")
    assert len(app.multiselect) == 1
    assert not any(w.label in {"统计期间", "金额字段", "Format 对应字段", "占比分母"} for w in app.selectbox)
    app.chat_input[0].set_value("确认雾感粉底和雾感轻盈粉底，记住此映射").run()
    result = chat_db.get_messages(cid)[-1]
    assert result["sql"] and not app.exception
    app.chat_input[0].set_value(query).run()
    later = chat_db.get_messages(cid)[-1]
    assert later["sql"] == result["sql"] and active_task(chat_db.get_messages(cid)) == (None, None)
    payload = later["chart_payload"]
    assert payload["sql_parameters"][-3:] == [1, "2025-07", "2025-09"]
    assert [g["total"] for g in payload["product_evidence"]["products"]] == [100, 230, 150]
    assert all(isclose(g["share_sum"], 1) for g in payload["product_evidence"]["products"])
    model.assert_not_called()


def test_share_distinguishes_absent_zero_and_zero_denominator(product_source):
    with closing(sqlite3.connect(product_source["file_path"])) as db, db:
        db.execute("""INSERT INTO Ads(Brand,Product,CY,MM,spd,"spd'000","Media Type",Media,"媒体点位")
                      VALUES ('Nova','水润粉底',2025,9,10,.01,'Video','D','Pre')""")
    sources = [product_source]
    text = "对比NOVA水瓶和琥珀小光瓶在2025年9月的投放结构。按 Media Type 分组，给出各自同期总花费的占比。"
    task = start_task(text, sources, [])
    assert not problems(task)
    _, _, _, payload = finish(task, sources)
    rows = {r[0]: r[1:] for r in payload["query_table"]["rows"]}
    assert rows["Social"] == [0, 0, None, None] and rows["Video"] == [10, 1, None, None]
    with closing(sqlite3.connect(product_source["file_path"])) as db, db:
        db.execute('DELETE FROM Ads WHERE Media = ? AND Brand = ?', ("D", "Nova"))
    task = start_task("NOVA水瓶在2025年9月的投放结构。按 Media Type 分组，给出占自身总额的比例。", sources, [])
    _, _, _, payload = finish(task, sources)
    assert payload["query_table"]["rows"] == [["Social", 0, None]]
    outcome = payload["result_status"]
    assert outcome["execution"] == "SUCCEEDED" and outcome["matches"] == "MATCHED"
    assert [(item["metric"], item["available"], item["reason"]) for item in outcome["metrics"]] == [
        ("spend", True, None), ("share", False, "ZERO_DENOMINATOR"),
    ]


def test_comma_delimited_scope_and_single_product_with_literal_conjunction(product_source):
    with closing(sqlite3.connect(product_source["file_path"])) as db, db:
        db.execute("""INSERT INTO Ads(Brand,Product,CY,MM,spd,"spd'000","Media Type",Media,"媒体点位")
                      VALUES ('Nova','露和霜',2025,9,10,.01,'Video','D','Pre')""")
    sources = [product_source]
    task = start_task("NOVA露和霜在2025-09的投放金额，使用 spd 原口径，按 Media Type 分组，仅列金额。", sources, [])
    assert not problems(task)
    _, _, _, payload = finish(task, sources)
    assert payload["query_table"]["rows"] == [["Video", 10]]
    question = ("比较琥珀小光瓶与NOVA水瓶于2025年7月到8月的投放金额，沿用 CY/MM 和 spd 原口径，"
                "按 Media Type 汇总。相同媒体类型并排放在一行。请整理成一张表，并列出各款合计。")
    task = start_task(question, sources, [])
    assert not problems(task)
    assert [g["original"] for g in task["groups"]] == ["琥珀小光瓶", "NOVA水瓶"]
    assert task["basis"] == "pair" and task["amount"] == "spd" and task["raw_amount"]
    assert task["table_only"]
    _, _, _, payload = finish(task, sources)
    assert payload["query_table"]["columns"] == ["Media Type", "光感粉底 / 光感粉底 金额", "水润粉底 金额"]
    assert len(payload["query_table"]["rows"]) == 2
    assert [g["total"] for g in payload["product_evidence"]["products"]] == [150, 100]


def test_comparison_product_count_boundary_on_one_authorized_table(product_source):
    names = [f"样品{i}" for i in range(1, 8)]
    with closing(sqlite3.connect(product_source["file_path"])) as db, db:
        db.executemany(
            """INSERT INTO Ads(Brand,Product,CY,MM,spd,"spd'000","Media Type",Media,"媒体点位")
               VALUES ('TestLab',?,2025,9,10,.01,'Video','D','Pre')""",
            [(name,) for name in names],
        )
    sources = [product_source]
    request = "对比{}在2025年9月的投放金额。按 Media Type → Media → 媒体点位（Format）分组。"
    products = [f"TestLab{name}" for name in names]
    accepted = start_task(request.format("、".join(products[:6])), sources, [])
    assert not problems(accepted)
    _, sql, _, payload = finish(accepted, sources)
    assert sql and [g["original"] for g in payload["product_evidence"]["products"]] == products[:6]
    assert payload["query_table"]["rows"] == [["Video", "D", "Pre", *([10] * 6)]]
    rejected = start_task(request.format("、".join(products)), sources, [])
    assert "最多六款" in rejected["error"]
