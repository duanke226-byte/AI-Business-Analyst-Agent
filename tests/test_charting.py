"""charting 模块的自动化测试（纯 Python 数据，不依赖真实 API / 数据库）。"""
import json

import pytest

from src.charting import (
    ChartingError,
    is_chart_suitable,
    parse_chart_spec,
    validate_chart_spec,
    build_chart_payload,
    MAX_CATEGORIES,
    MAX_CHART_POINTS,
)


# 常用测试数据
COLUMNS = ["product", "total_sales"]
ROWS = [("Laptop", 1200), ("Keyboard", 300), ("Phone", 800)]


# ---------------------------------------------------------------------------
# 适用性判断
# ---------------------------------------------------------------------------

def test_suitable_normal_data():
    assert is_chart_suitable(COLUMNS, ROWS) is True


def test_suitable_empty_result():
    assert is_chart_suitable(COLUMNS, []) is False


def test_suitable_single_column():
    assert is_chart_suitable(["product"], ROWS) is False


def test_suitable_no_numeric_column():
    assert is_chart_suitable(["a", "b"], [("x", "y"), ("p", "q")]) is False


def test_suitable_none_or_incomplete():
    assert is_chart_suitable(None, None) is False
    assert is_chart_suitable([], []) is False
    assert is_chart_suitable(COLUMNS, [None, ("x", 1)]) is True  # None 行被跳过，仍有数值


# ---------------------------------------------------------------------------
# Chart Spec 解析
# ---------------------------------------------------------------------------

def test_parse_valid_json_string():
    spec = parse_chart_spec('{"type": "bar", "x": "product", "y": "total_sales", "title": "各产品销售额"}')
    assert spec == {"type": "bar", "x": "product", "y": "total_sales", "title": "各产品销售额"}


def test_parse_markdown_fence():
    spec = parse_chart_spec('```json\n{"type": "line", "x": "region", "y": "sales"}\n```')
    assert spec["type"] == "line"


def test_parse_python_dict():
    spec = parse_chart_spec({"type": "pie", "x": "product", "y": "sales"})
    assert spec["type"] == "pie"


def test_parse_invalid_json():
    assert parse_chart_spec("not json") is None


def test_parse_missing_fields():
    assert parse_chart_spec('{"type": "bar"}') is None
    assert parse_chart_spec('{"x": "a", "y": "b"}') is None


def test_parse_invalid_type():
    assert parse_chart_spec('{"type": "scatter", "x": "a", "y": "b"}') is None


def test_parse_invalid_title():
    assert parse_chart_spec('{"type": "bar", "x": "a", "y": "b", "title": ""}') is None
    long_title = "x" * 101
    assert parse_chart_spec(f'{{"type": "bar", "x": "a", "y": "b", "title": "{long_title}"}}') is None


def test_parse_ignores_extra_fields():
    spec = parse_chart_spec(
        '{"type": "bar", "x": "a", "y": "b", "code": "os.system(...)", "expr": "1+1"}'
    )
    assert spec == {"type": "bar", "x": "a", "y": "b", "title": None}
    assert "code" not in spec and "expr" not in spec


# ---------------------------------------------------------------------------
# 字段验证
# ---------------------------------------------------------------------------

def test_validate_correct_fields():
    valid, reason = validate_chart_spec(
        {"type": "bar", "x": "product", "y": "total_sales", "title": None}, COLUMNS, ROWS
    )
    assert valid is True


def test_validate_x_missing():
    valid, reason = validate_chart_spec(
        {"type": "bar", "x": "not_exist", "y": "total_sales"}, COLUMNS, ROWS
    )
    assert valid is False


def test_validate_y_missing():
    valid, reason = validate_chart_spec(
        {"type": "bar", "x": "product", "y": "not_exist"}, COLUMNS, ROWS
    )
    assert valid is False


def test_validate_y_text():
    valid, reason = validate_chart_spec(
        {"type": "bar", "x": "product", "y": "name"},
        ["product", "name"],
        [("Laptop", "abc")],
    )
    assert valid is False


def test_validate_y_all_null():
    valid, reason = validate_chart_spec(
        {"type": "bar", "x": "product", "y": "sales"},
        ["product", "sales"],
        [("Laptop", None), ("Phone", None)],
    )
    assert valid is False


def test_validate_y_mixed_type():
    valid, reason = validate_chart_spec(
        {"type": "bar", "x": "product", "y": "sales"},
        ["product", "sales"],
        [("Laptop", 1200), ("Phone", "abc")],
    )
    assert valid is False


def test_validate_y_aggregate_alias():
    valid, reason = validate_chart_spec(
        {"type": "bar", "x": "product", "y": "total_sales"},
        COLUMNS, ROWS,
    )
    assert valid is True


def test_validate_duplicate_columns():
    valid, reason = validate_chart_spec(
        {"type": "bar", "x": "a", "y": "b"},
        ["a", "a", "b"],
        [("x", "y", 1)],
    )
    assert valid is False


def test_validate_row_length_mismatch():
    valid, reason = validate_chart_spec(
        {"type": "bar", "x": "product", "y": "total_sales"},
        COLUMNS,
        [("Laptop", 1200, "extra")],
    )
    assert valid is False


# ---------------------------------------------------------------------------
# 图表限制
# ---------------------------------------------------------------------------

def test_validate_too_many_points():
    rows = [("p", i) for i in range(MAX_CHART_POINTS + 1)]
    valid, reason = validate_chart_spec(
        {"type": "bar", "x": "p", "y": "v"}, ["p", "v"], rows
    )
    assert valid is False


def test_validate_bar_too_many_categories():
    rows = [(f"c{i}", i) for i in range(MAX_CATEGORIES + 1)]
    valid, reason = validate_chart_spec(
        {"type": "bar", "x": "c", "y": "v"}, ["c", "v"], rows
    )
    assert valid is False


def test_validate_pie_too_many_categories():
    rows = [(f"c{i}", i) for i in range(MAX_CATEGORIES + 1)]
    valid, reason = validate_chart_spec(
        {"type": "pie", "x": "c", "y": "v"}, ["c", "v"], rows
    )
    assert valid is False


def test_validate_pie_negative():
    valid, reason = validate_chart_spec(
        {"type": "pie", "x": "p", "y": "v"},
        ["p", "v"],
        [("a", -1), ("b", 2)],
    )
    assert valid is False


def test_validate_pie_zero_total():
    valid, reason = validate_chart_spec(
        {"type": "pie", "x": "p", "y": "v"},
        ["p", "v"],
        [("a", 0), ("b", 0)],
    )
    assert valid is False


# ---------------------------------------------------------------------------
# Payload 构建
# ---------------------------------------------------------------------------

def test_build_bar_payload():
    payload = build_chart_payload(
        {"type": "bar", "x": "product", "y": "total_sales", "title": "各产品销售额"},
        COLUMNS, ROWS,
    )
    assert payload["version"] == 1
    assert payload["spec"]["type"] == "bar"
    assert payload["columns"] == ["product", "total_sales"]
    assert payload["data"] == [["Laptop", 1200], ["Keyboard", 300], ["Phone", 800]]


def test_build_line_payload():
    payload = build_chart_payload(
        {"type": "line", "x": "region", "y": "sales", "title": None},
        ["region", "sales"],
        [("Japan", 100), ("USA", 200)],
    )
    assert payload["spec"]["type"] == "line"
    assert payload["data"] == [["Japan", 100], ["USA", 200]]


def test_build_pie_payload():
    payload = build_chart_payload(
        {"type": "pie", "x": "product", "y": "sales", "title": None},
        ["product", "sales"],
        [("Laptop", 1200), ("Keyboard", 300)],
    )
    assert payload["spec"]["type"] == "pie"
    assert payload["data"] == [["Laptop", 1200], ["Keyboard", 300]]


def test_build_payload_keeps_only_xy():
    # 查询结果有三列，但 payload 只保留 x/y 两列
    payload = build_chart_payload(
        {"type": "bar", "x": "product", "y": "sales", "title": None},
        ["product", "region", "sales"],
        [("Laptop", "Japan", 1200), ("Phone", "China", 800)],
    )
    assert payload["columns"] == ["product", "sales"]
    assert payload["data"] == [["Laptop", 1200], ["Phone", 800]]


def test_build_payload_chinese_preserved():
    payload = build_chart_payload(
        {"type": "bar", "x": "产品", "y": "销售额", "title": "各产品销售额"},
        ["产品", "销售额"],
        [("笔记本", 1200)],
    )
    text = json.dumps(payload, ensure_ascii=False)
    assert "各产品销售额" in text
    assert "笔记本" in text


def test_build_payload_json_serializable():
    payload = build_chart_payload(
        {"type": "bar", "x": "product", "y": "sales", "title": None},
        ["product", "sales"],
        ROWS,
    )
    json.dumps(payload)  # 不抛异常


def test_build_payload_rejects_invalid():
    with pytest.raises(ChartingError):
        build_chart_payload(
            {"type": "bar", "x": "not_exist", "y": "sales"},
            ["product", "sales"],
            ROWS,
        )


def test_build_payload_does_not_mutate_rows():
    rows = [("Laptop", 1200), ("Keyboard", 300)]
    original = [list(r) for r in rows]
    build_chart_payload(
        {"type": "bar", "x": "product", "y": "sales", "title": None},
        ["product", "sales"],
        rows,
    )
    assert [list(r) for r in rows] == original  # 原始 rows 未被修改
