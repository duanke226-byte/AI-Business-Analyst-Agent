"""agent 模块的自动化测试。

使用 mock 模拟 DeepSeek API 与 sqlite3，不发起真实网络请求、不依赖真实 sales.db 数据。
"""
import json
from unittest.mock import MagicMock

import pytest

import src.agent as agent


def _resp(content):
    """构造形如 response.choices[0].message.content 的 mock 对象。"""
    resp = MagicMock()
    resp.choices[0].message.content = content
    return resp


def _plan(sql):
    """构造 can_answer=true 的计划 JSON 字符串。"""
    return json.dumps({"can_answer": True, "sql": sql, "reason": None})


# ---------------------------------------------------------------------------
# 历史上下文
# ---------------------------------------------------------------------------

def test_history_passed_in_order(tmp_path, monkeypatch):
    from src.data_source_manager import create_data_source_from_upload

    meta = create_data_source_from_upload(
        b"product,price\nA,1\n", "a.csv",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    s1 = {"data_source_id": 1, "name": "a.csv", "source_type": "csv",
          "file_path": meta["file_path"], "cache_path": meta["cache_path"],
          "table_name": meta["table_name"]}

    calls = []

    def fake_create(**kwargs):
        calls.append(kwargs["messages"])
        if len(calls) == 1:
            return _resp(_plan("SELECT * FROM source_1.uploaded_data"))
        return _resp("答案")

    monkeypatch.setattr(agent.client.chat.completions, "create", fake_create)

    history = [
        {"role": "user", "content": "第一个问题"},
        {"role": "assistant", "content": "第一个回答"},
        {"role": "user", "content": "第二个问题"},
    ]
    agent.analyze_multi_source("当前问题", [s1], history)

    system_content = calls[0][0]["content"]
    assert (
        system_content.index("第一个问题")
        < system_content.index("第一个回答")
        < system_content.index("第二个问题")
    )


def test_format_history_ignores_sql():
    history = [
        {"role": "user", "content": "问题"},
        {"role": "assistant", "content": "回答", "sql": "SELECT 1 FROM x"},
    ]
    text = agent._format_history(history)
    assert "问题" in text
    assert "回答" in text
    assert "SELECT 1 FROM x" not in text


def test_format_history_empty():
    assert agent._format_history([]) == "（无）"
    assert agent._format_history(None) == "（无）"


# ---------------------------------------------------------------------------
# 持久化缓存分析
# ---------------------------------------------------------------------------

def test_analyze_sqlite_source_reads_cache(tmp_path, monkeypatch):
    from src.data_source_manager import create_data_source_from_upload

    meta = create_data_source_from_upload(
        b"name,value\na,1\nb,2\n", "f.csv",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    monkeypatch.setattr(
        agent.client.chat.completions, "create",
        MagicMock(side_effect=[
            _resp(_plan("SELECT * FROM source_1.uploaded_data;")),
            _resp("分析结果"),
        ]),
    )
    source = {
        "file_path": meta["file_path"],
        "source_type": "csv",
        "cache_path": meta["cache_path"],
        "table_name": meta["table_name"],
    }

    result = agent.analyze_sqlite_source("哪个 value 最大？", source)

    assert isinstance(result, tuple)
    assert len(result) == 3
    answer, sql, truncated = result
    assert answer == "分析结果"
    assert sql == "SELECT * FROM source_1.uploaded_data;"
    assert truncated is False


def test_repeated_query_does_not_reimport(tmp_path, monkeypatch):
    from pathlib import Path

    from src.data_source_manager import create_data_source_from_upload

    meta = create_data_source_from_upload(
        b"name,value\na,1\nb,2\n", "f.csv",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    cache_path = Path(meta["cache_path"])
    before = cache_path.read_bytes()

    monkeypatch.setattr(
        agent.client.chat.completions, "create",
        MagicMock(side_effect=[
            _resp(_plan("SELECT * FROM source_1.uploaded_data;")),
            _resp("ok"),
            _resp(_plan("SELECT COUNT(*) FROM source_1.uploaded_data;")),
            _resp("ok"),
        ]),
    )
    source = {
        "file_path": meta["file_path"],
        "source_type": "csv",
        "cache_path": meta["cache_path"],
        "table_name": meta["table_name"],
    }

    agent.analyze_sqlite_source("查询1", source)
    agent.analyze_sqlite_source("查询2", source)

    assert cache_path.read_bytes() == before  # 缓存未被修改（只读查询，未重新导入）


# ---------------------------------------------------------------------------
# 多数据源分析
# ---------------------------------------------------------------------------

def test_analyze_multi_source_returns_tuple(tmp_path, monkeypatch):
    from src.data_source_manager import create_data_source_from_upload

    meta1 = create_data_source_from_upload(
        b"product,price\nA,1\nB,2\n", "a.csv",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    meta2 = create_data_source_from_upload(
        b"product,sales\nA,10\nB,20\n", "b.csv",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    s1 = {"data_source_id": 1, "name": "a.csv", "source_type": "csv",
          "file_path": meta1["file_path"], "cache_path": meta1["cache_path"],
          "table_name": meta1["table_name"]}
    s2 = {"data_source_id": 2, "name": "b.csv", "source_type": "csv",
          "file_path": meta2["file_path"], "cache_path": meta2["cache_path"],
          "table_name": meta2["table_name"]}

    monkeypatch.setattr(
        agent.client.chat.completions, "create",
        MagicMock(side_effect=[
            _resp(_plan(
                "SELECT source_1.uploaded_data.product, source_2.uploaded_data.sales "
                "FROM source_1.uploaded_data "
                "JOIN source_2.uploaded_data "
                "ON source_1.uploaded_data.product = source_2.uploaded_data.product"
            )),
            _resp("跨库结果"),
        ]),
    )

    result = agent.analyze_multi_source("哪个产品销售额最高？", [s1, s2])

    assert isinstance(result, tuple)
    assert len(result) == 3
    answer, sql, truncated = result
    assert answer == "跨库结果"
    assert "source_1" in sql and "source_2" in sql
    assert truncated is False


def test_multi_source_passes_history(tmp_path, monkeypatch):
    from src.data_source_manager import create_data_source_from_upload

    meta1 = create_data_source_from_upload(
        b"product,price\nA,1\n", "a.csv",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    s1 = {"data_source_id": 1, "name": "a.csv", "source_type": "csv",
          "file_path": meta1["file_path"], "cache_path": meta1["cache_path"],
          "table_name": meta1["table_name"]}

    calls = []

    def fake_create(**kwargs):
        calls.append(kwargs["messages"])
        if len(calls) == 1:
            return _resp(_plan("SELECT * FROM source_1.uploaded_data"))
        return _resp("ok")

    monkeypatch.setattr(agent.client.chat.completions, "create", fake_create)

    history = [
        {"role": "user", "content": "上一个问题"},
        {"role": "assistant", "content": "上一个回答"},
    ]
    agent.analyze_multi_source("当前问题", [s1], history)

    system_content = calls[0][0]["content"]
    assert "上一个问题" in system_content
    assert "上一个回答" in system_content


def test_analyze_multi_source_passes_truncated(tmp_path, monkeypatch):
    import sqlite3

    cache = tmp_path / "big.db"
    conn = sqlite3.connect(str(cache))
    conn.execute("CREATE TABLE uploaded_data (val INTEGER)")
    conn.executemany("INSERT INTO uploaded_data VALUES (?)", [(i,) for i in range(1200)])
    conn.commit()
    conn.close()
    source = {"data_source_id": 1, "name": "big.csv", "source_type": "csv",
              "file_path": str(cache), "cache_path": str(cache),
              "table_name": "uploaded_data"}

    monkeypatch.setattr(
        agent.client.chat.completions, "create",
        MagicMock(side_effect=[
            _resp(_plan("SELECT * FROM source_1.uploaded_data")),
            _resp("完整数据"),
        ]),
    )

    answer, sql, truncated = agent.analyze_multi_source("查全部", [source])

    assert truncated is True
    assert answer == "完整数据"


def test_build_schema_prompt_includes_types():
    schema_info = [
        {
            "alias": "source_1",
            "name": "sales.db",
            "tables": {
                "products": [("product_id", "INTEGER"), ("product_name", "TEXT"), ("price", "REAL")],
            },
        },
        {
            "alias": "source_2",
            "name": "test.csv",
            "tables": {
                "uploaded_data": [("product", "TEXT"), ("sales", "INTEGER")],
            },
        },
    ]
    text = agent._build_schema_prompt(schema_info)

    assert "INTEGER" in text
    assert "TEXT" in text
    assert "REAL" in text
    assert "source_1" in text
    assert "source_2" in text
    # 列名与类型同时出现
    assert "product_name TEXT" in text
    assert "price REAL" in text
    assert "sales INTEGER" in text


# ---------------------------------------------------------------------------
# Schema 意图匹配
# ---------------------------------------------------------------------------

def test_parse_plan_can_answer_true():
    can, sql, reason, chart = agent._parse_plan_response(
        json.dumps({"can_answer": True, "sql": "SELECT 1", "reason": None})
    )
    assert can is True
    assert sql == "SELECT 1"
    assert reason is None
    assert chart is None  # 缺省 chart 为 None


def test_parse_plan_can_answer_false():
    can, sql, reason, chart = agent._parse_plan_response(
        json.dumps({"can_answer": False, "sql": None, "reason": "缺少客户字段"})
    )
    assert can is False
    assert sql is None
    assert "客户" in reason
    assert chart is None


def test_parse_plan_markdown_fence():
    can, sql, _, chart = agent._parse_plan_response(
        '```json\n{"can_answer": true, "sql": "SELECT 1", "reason": null}\n```'
    )
    assert can is True
    assert sql == "SELECT 1"
    assert chart is None


def test_parse_plan_bar_chart():
    can, sql, reason, chart = agent._parse_plan_response(
        json.dumps({"can_answer": True, "sql": "SELECT 1", "reason": None,
                    "chart": {"type": "bar", "x": "product", "y": "sales"}})
    )
    assert can is True
    assert chart == {"type": "bar", "x": "product", "y": "sales"}


def test_parse_plan_line_chart():
    can, sql, reason, chart = agent._parse_plan_response(
        json.dumps({"can_answer": True, "sql": "SELECT 1", "reason": None,
                    "chart": {"type": "line", "x": "date", "y": "sales"}})
    )
    assert chart["type"] == "line"


def test_parse_plan_pie_chart():
    can, sql, reason, chart = agent._parse_plan_response(
        json.dumps({"can_answer": True, "sql": "SELECT 1", "reason": None,
                    "chart": {"type": "pie", "x": "product", "y": "sales"}})
    )
    assert chart["type"] == "pie"


def test_parse_plan_chart_null():
    can, sql, reason, chart = agent._parse_plan_response(
        json.dumps({"can_answer": True, "sql": "SELECT 1", "reason": None, "chart": None})
    )
    assert can is True
    assert chart is None


def test_parse_plan_invalid_chart_ignored():
    # chart 非法（非 dict）不影响合法 SQL 规划
    can, sql, reason, chart = agent._parse_plan_response(
        json.dumps({"can_answer": True, "sql": "SELECT 1", "reason": None, "chart": "not dict"})
    )
    assert can is True
    assert sql == "SELECT 1"
    assert chart is None


def test_parse_plan_invalid_raises():
    from src.exceptions import AgentResponseError

    with pytest.raises(AgentResponseError):
        agent._parse_plan_response("这不是 JSON")


def test_missing_field_cannot_answer(tmp_path, monkeypatch):
    import src.query_engine as qe
    from src.data_source_manager import create_data_source_from_upload

    meta = create_data_source_from_upload(
        b"product,region,sales\nA,North,100\n", "test_sales.csv",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    source = {"data_source_id": 1, "name": "test_sales.csv", "source_type": "csv",
              "file_path": meta["file_path"], "cache_path": meta["cache_path"],
              "table_name": meta["table_name"]}

    monkeypatch.setattr(agent, "_call_llm", MagicMock(return_value=_resp(
        json.dumps({"can_answer": False, "sql": None, "reason": "当前数据源没有客户信息"})
    )))
    executed = []
    monkeypatch.setattr(qe, "execute_read_query",
                        lambda conn, sql: (executed.append(sql), ([], False))[1])

    answer, sql, truncated = agent.analyze_multi_source("Alice 买了什么？", [source])

    assert truncated is False
    assert sql is None
    assert "客户" in answer
    assert executed == []  # 未执行 SQL


def test_can_answer_executes(tmp_path, monkeypatch):
    from src.data_source_manager import create_data_source_from_upload

    meta = create_data_source_from_upload(
        b"product,sales\nLaptop,100\n", "f.csv",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    source = {"data_source_id": 1, "name": "f.csv", "source_type": "csv",
              "file_path": meta["file_path"], "cache_path": meta["cache_path"],
              "table_name": meta["table_name"]}

    monkeypatch.setattr(agent, "_call_llm", MagicMock(side_effect=[
        _resp(json.dumps({
            "can_answer": True,
            "sql": "SELECT source_1.uploaded_data.product, source_1.uploaded_data.sales "
                   "FROM source_1.uploaded_data",
            "reason": None,
        })),
        _resp("Laptop 销售额 100"),
    ]))

    answer, sql, truncated = agent.analyze_multi_source("Laptop 销售额是多少？", [source])

    assert answer == "Laptop 销售额 100"
    assert "source_1" in sql
    assert truncated is False


def test_invalid_response_stops(tmp_path, monkeypatch):
    import src.query_engine as qe
    from src.data_source_manager import create_data_source_from_upload
    from src.exceptions import AgentResponseError

    meta = create_data_source_from_upload(
        b"product,sales\nA,1\n", "f.csv",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    source = {"data_source_id": 1, "name": "f.csv", "source_type": "csv",
              "file_path": meta["file_path"], "cache_path": meta["cache_path"],
              "table_name": meta["table_name"]}

    # 非法响应（非 JSON）
    monkeypatch.setattr(agent, "_call_llm", MagicMock(return_value=_resp("SELECT * FROM x")))
    executed = []
    monkeypatch.setattr(qe, "execute_read_query",
                        lambda conn, sql: (executed.append(sql), ([], False))[1])

    with pytest.raises(AgentResponseError):
        agent.analyze_multi_source("问题", [source])
    assert executed == []  # 未执行 SQL


# ---------------------------------------------------------------------------
# 历史上下文与当前 Schema 隔离
# ---------------------------------------------------------------------------

def test_prompt_isolates_history_from_schema(tmp_path, monkeypatch):
    """验证 prompt 明确区分当前 Schema 与历史上下文，并声明隔离规则。"""
    from src.data_source_manager import create_data_source_from_upload

    meta = create_data_source_from_upload(
        b"product,region,sales\nA,North,100\n", "test_sales.csv",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    source = {"data_source_id": 1, "name": "test_sales.csv", "source_type": "csv",
              "file_path": meta["file_path"], "cache_path": meta["cache_path"],
              "table_name": meta["table_name"]}

    captured = {}

    def fake_create(**kwargs):
        captured["messages"] = kwargs["messages"]
        return _resp(json.dumps({"can_answer": False, "sql": None, "reason": "缺少客户信息"}))

    monkeypatch.setattr(agent.client.chat.completions, "create", fake_create)

    history = [
        {"role": "user", "content": "Alice 买了什么？"},
        {"role": "assistant", "content": "Alice 买了 Laptop（之前使用了 customers 和 orders 表）"},
    ]
    agent.analyze_multi_source("Alice 买的产品总价是多少？", [source], history)

    system_content = captured["messages"][0]["content"]
    # 分区标记
    assert "当前授权数据源 Schema" in system_content
    assert "历史对话上下文" in system_content
    # 隔离规则
    assert "唯一有效" in system_content
    assert "不能作为当前数据库结构" in system_content
    # 历史内容确实作为上下文传入
    assert "customers" in system_content


def test_history_sql_not_in_prompt(tmp_path, monkeypatch):
    """历史消息中的 SQL 不进入 prompt（_format_history 只取 role/content）。"""
    from src.data_source_manager import create_data_source_from_upload

    meta = create_data_source_from_upload(
        b"product,sales\nA,1\n", "f.csv",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    source = {"data_source_id": 1, "name": "f.csv", "source_type": "csv",
              "file_path": meta["file_path"], "cache_path": meta["cache_path"],
              "table_name": meta["table_name"]}

    captured = {}

    def fake_create(**kwargs):
        captured["messages"] = kwargs["messages"]
        return _resp(json.dumps({"can_answer": False, "sql": None, "reason": "x"}))

    monkeypatch.setattr(agent.client.chat.completions, "create", fake_create)

    history = [
        {"role": "assistant", "content": "回答", "sql": "SELECT customer_id FROM customers"},
    ]
    agent.analyze_multi_source("问题", [source], history)

    system_content = captured["messages"][0]["content"]
    assert "SELECT customer_id FROM customers" not in system_content  # 历史 SQL 不进入
    assert "customer_id" not in system_content


def test_value_hints_in_prompt(tmp_path, monkeypatch):
    """Value Hints 进入规划 prompt，且包含实际存储值。"""
    from src.data_source_manager import create_data_source_from_upload

    meta = create_data_source_from_upload(
        b"product,region,sales\nLaptop,Japan,100\nPhone,USA,50\n",
        "test_sales.csv", uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    source = {"data_source_id": 1, "name": "test_sales.csv", "source_type": "csv",
              "file_path": meta["file_path"], "cache_path": meta["cache_path"],
              "table_name": meta["table_name"]}

    captured = {}

    def fake_create(**kwargs):
        captured["messages"] = kwargs["messages"]
        return _resp(json.dumps({"can_answer": False, "sql": None, "reason": "x"}))

    monkeypatch.setattr(agent.client.chat.completions, "create", fake_create)

    agent.analyze_multi_source("日本销售额", [source])

    system_content = captured["messages"][0]["content"]
    assert "字段值参考" in system_content
    assert "Japan" in system_content  # 实际存储值进入 prompt
    assert "USA" in system_content


def test_prompt_declares_intent_carryover(tmp_path, monkeypatch):
    """验证 prompt 明确声明查询意图继承、条件替换/新增、排名变化规则。"""
    from src.data_source_manager import create_data_source_from_upload

    meta = create_data_source_from_upload(
        b"product,region,sales\nLaptop,Japan,1200\n", "test_sales.csv",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    source = {"data_source_id": 1, "name": "test_sales.csv", "source_type": "csv",
              "file_path": meta["file_path"], "cache_path": meta["cache_path"],
              "table_name": meta["table_name"]}

    captured = {}

    def fake_create(**kwargs):
        captured["messages"] = kwargs["messages"]
        return _resp(json.dumps({"can_answer": False, "sql": None, "reason": "x"}))

    monkeypatch.setattr(agent.client.chat.completions, "create", fake_create)

    history = [
        {"role": "user", "content": "Japan 地区销售额最高的产品是谁？"},
        {"role": "assistant", "content": "Laptop，1200"},
    ]
    agent.analyze_multi_source("第三名呢？", [source], history)

    system_content = captured["messages"][0]["content"]
    # 意图继承规则存在
    assert "查询意图" in system_content
    assert "排名" in system_content
    assert "替换" in system_content
    assert "新增" in system_content
    assert "重新查询" in system_content
    # 历史内容仍作为上下文传入
    assert "Laptop" in system_content


# ---------------------------------------------------------------------------
# 图表生成（analyze_multi_source_with_chart）
# ---------------------------------------------------------------------------

def _make_csv_source(tmp_path, content):
    from src.data_source_manager import create_data_source_from_upload

    meta = create_data_source_from_upload(
        content, "test.csv", uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    return {"data_source_id": 1, "name": "test.csv", "source_type": "csv",
            "file_path": meta["file_path"], "cache_path": meta["cache_path"],
            "table_name": meta["table_name"]}


def test_with_chart_bar_generates_payload(tmp_path, monkeypatch):
    source = _make_csv_source(
        tmp_path,
        b"product,region,sales\nLaptop,Japan,1200\nKeyboard,Japan,300\nPhone,China,800\n",
    )
    monkeypatch.setattr(agent, "_call_llm", MagicMock(side_effect=[
        _resp(json.dumps({
            "can_answer": True,
            "sql": "SELECT product, SUM(sales) AS total_sales FROM source_1.uploaded_data GROUP BY product",
            "reason": None,
            "chart": {"type": "bar", "x": "product", "y": "total_sales", "title": "各产品销售额"},
        })),
        _resp("各产品销售额"),
    ]))

    answer, sql, truncated, chart_payload = agent.analyze_multi_source_with_chart(
        "各产品销售额", [source]
    )

    assert answer == "各产品销售额"
    assert truncated is False
    assert chart_payload is not None
    assert chart_payload["spec"]["type"] == "bar"
    assert chart_payload["columns"] == ["product", "total_sales"]
    assert len(chart_payload["data"]) == 3


def test_with_chart_null_returns_none(tmp_path, monkeypatch):
    source = _make_csv_source(tmp_path, b"product,sales\nLaptop,1200\n")
    monkeypatch.setattr(agent, "_call_llm", MagicMock(side_effect=[
        _resp(json.dumps({
            "can_answer": True, "sql": "SELECT * FROM source_1.uploaded_data",
            "reason": None, "chart": None,
        })),
        _resp("回答"),
    ]))

    answer, sql, truncated, chart_payload = agent.analyze_multi_source_with_chart(
        "查询", [source]
    )
    assert chart_payload is None


def test_with_chart_invalid_field_returns_none(tmp_path, monkeypatch):
    source = _make_csv_source(tmp_path, b"product,sales\nLaptop,1200\n")
    monkeypatch.setattr(agent, "_call_llm", MagicMock(side_effect=[
        _resp(json.dumps({
            "can_answer": True, "sql": "SELECT product, sales FROM source_1.uploaded_data",
            "reason": None,
            "chart": {"type": "bar", "x": "product", "y": "not_exist"},
        })),
        _resp("回答"),
    ]))

    answer, sql, truncated, chart_payload = agent.analyze_multi_source_with_chart(
        "查询", [source]
    )
    assert chart_payload is None  # 字段不存在，降级


def test_old_interface_returns_three_tuple(tmp_path, monkeypatch):
    source = _make_csv_source(tmp_path, b"product,sales\nLaptop,1200\n")
    monkeypatch.setattr(agent, "_call_llm", MagicMock(side_effect=[
        _resp(json.dumps({
            "can_answer": True, "sql": "SELECT * FROM source_1.uploaded_data",
            "reason": None, "chart": {"type": "bar", "x": "product", "y": "sales"},
        })),
        _resp("回答"),
    ]))

    result = agent.analyze_multi_source("查询", [source])
    assert isinstance(result, tuple)
    assert len(result) == 3  # 旧接口仍三元组


def test_new_interface_returns_four_tuple(tmp_path, monkeypatch):
    source = _make_csv_source(tmp_path, b"product,sales\nLaptop,1200\n")
    monkeypatch.setattr(agent, "_call_llm", MagicMock(side_effect=[
        _resp(json.dumps({
            "can_answer": True, "sql": "SELECT * FROM source_1.uploaded_data",
            "reason": None, "chart": None,
        })),
        _resp("回答"),
    ]))

    result = agent.analyze_multi_source_with_chart("查询", [source])
    assert isinstance(result, tuple)
    assert len(result) == 4  # 新接口四元组
