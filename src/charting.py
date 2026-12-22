"""图表核心逻辑：适用性判断、Chart Spec 解析与验证、Chart Payload 构建。

纯函数设计，不依赖 Streamlit / Altair / Plotly 或真实 LLM API。
本模块不执行任何模型生成的代码，只接受结构化 Chart Spec。
"""
import json
import math
from typing import Any, Optional

CHART_TYPES = ("bar", "line", "pie")
MAX_CHART_POINTS = 1000
MAX_CATEGORIES = 50
MAX_CHART_TITLE_LENGTH = 100


class ChartingError(Exception):
    """图表构建失败（供 Agent 层捕获并降级为无图表）。"""


# ---------------------------------------------------------------------------
# 数值与序列化辅助
# ---------------------------------------------------------------------------

def _is_number(value: Any) -> bool:
    """判断值是否为有效数值（int/float，排除 bool/NaN/Infinity）。"""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return not (math.isnan(value) or math.isinf(value))
    return False


def _is_json_serializable(value: Any) -> bool:
    """判断值是否能被 json.dumps 安全序列化。"""
    if value is None:
        return True
    if isinstance(value, str):
        return True
    if isinstance(value, bool):
        return True
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return not (math.isnan(value) or math.isinf(value))
    return False


def _column_has_valid_number(rows: list, col_index: int) -> bool:
    """判断某列是否至少含一个有效数值。"""
    for row in rows:
        if not isinstance(row, (list, tuple)):
            continue
        if col_index < len(row) and _is_number(row[col_index]):
            return True
    return False


def _find_column_index(columns: list, name: str) -> int:
    """返回 name 在 columns 中的唯一索引；不存在或重复时返回 -1。"""
    indices = [i for i, c in enumerate(columns) if c == name]
    if len(indices) == 1:
        return indices[0]
    return -1


# ---------------------------------------------------------------------------
# 适用性判断
# ---------------------------------------------------------------------------

def is_chart_suitable(columns: list, rows: list) -> bool:
    """初步判断查询结果是否适合生成图表。

    要求：结果非空、至少两列、至少一行、至少存在一个含有效数值的列。
    """
    if not columns or not rows:
        return False
    if len(columns) < 2:
        return False
    for col_index in range(len(columns)):
        if _column_has_valid_number(rows, col_index):
            return True
    return False


# ---------------------------------------------------------------------------
# Chart Spec 解析
# ---------------------------------------------------------------------------

def parse_chart_spec(raw: Any) -> Optional[dict]:
    """解析 Chart Spec，返回规范化 dict 或 None。

    支持 Python dict、JSON 字符串、Markdown JSON 代码围栏。
    只提取 type/x/y/title，丢弃其它字段（不执行模型传入的任何代码）。
    """
    if isinstance(raw, dict):
        data = raw
    elif isinstance(raw, str):
        text = raw.strip().replace("```json", "").replace("```", "").strip()
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return None
    else:
        return None

    if not isinstance(data, dict):
        return None

    chart_type = data.get("type")
    if chart_type not in CHART_TYPES:
        return None

    x = data.get("x")
    y = data.get("y")
    if not isinstance(x, str) or not x.strip():
        return None
    if not isinstance(y, str) or not y.strip():
        return None

    title = data.get("title")
    if title is not None:
        if not isinstance(title, str):
            return None
        if len(title) == 0 or len(title) > MAX_CHART_TITLE_LENGTH:
            return None

    return {
        "type": chart_type,
        "x": x.strip(),
        "y": y.strip(),
        "title": title,
    }


# ---------------------------------------------------------------------------
# Chart Spec 验证
# ---------------------------------------------------------------------------

def validate_chart_spec(spec: dict, columns: list, rows: list) -> tuple:
    """验证 Chart Spec 能否安全应用于真实查询结果，返回 (valid, reason)。"""
    if not isinstance(spec, dict):
        return False, "chart spec 不是 dict"

    chart_type = spec.get("type")
    if chart_type not in CHART_TYPES:
        return False, f"非法图表类型: {chart_type}"

    x = spec.get("x")
    y = spec.get("y")
    if not isinstance(x, str) or not x.strip():
        return False, "x 字段为空"
    if not isinstance(y, str) or not y.strip():
        return False, "y 字段为空"

    if not columns:
        return False, "查询结果无列名"
    if not rows:
        return False, "查询结果为空"

    x_idx = _find_column_index(columns, x)
    if x_idx < 0:
        return False, f"x 字段不存在或重复: {x}"
    y_idx = _find_column_index(columns, y)
    if y_idx < 0:
        return False, f"y 字段不存在或重复: {y}"

    # 数据完整性：每行列数一致
    n_cols = len(columns)
    for row in rows:
        if len(row) != n_cols:
            return False, "数据行列数不一致"

    # 数据量限制
    if len(rows) > MAX_CHART_POINTS:
        return False, f"数据点超过 {MAX_CHART_POINTS}"

    # Y 轴数值验证：收集有效数值，拒绝非数值内容
    y_values = []
    for row in rows:
        v = row[y_idx]
        if v is None:
            continue
        if not _is_number(v):
            return False, "y 轴包含非数值内容"
        y_values.append(v)
    if not y_values:
        return False, "y 轴全部为 NULL 或非数值"

    # 类别数量限制（bar / pie）
    if chart_type in ("bar", "pie"):
        categories = {row[x_idx] for row in rows}
        if len(categories) > MAX_CATEGORIES:
            return False, f"类别数量超过 {MAX_CATEGORIES}"

    # 饼图特殊规则
    if chart_type == "pie":
        if any(v < 0 for v in y_values):
            return False, "饼图 y 轴不能出现负数"
        if sum(y_values) <= 0:
            return False, "饼图 y 轴总值必须大于零"

    return True, None


# ---------------------------------------------------------------------------
# Chart Payload 构建
# ---------------------------------------------------------------------------

def build_chart_payload(spec: dict, columns: list, rows: list) -> dict:
    """把验证通过的 Chart Spec 与查询数据组合成可持久化的 Chart Payload。

    验证失败抛 ChartingError（供 Agent 层捕获并降级）。只保留 X/Y 两列，
    保持原始顺序，不修改原始 rows。
    """
    valid, reason = validate_chart_spec(spec, columns, rows)
    if not valid:
        raise ChartingError(reason)

    x_idx = _find_column_index(columns, spec["x"])
    y_idx = _find_column_index(columns, spec["y"])

    data = []
    for row in rows:
        x_val = row[x_idx]
        y_val = row[y_idx]
        if not _is_json_serializable(x_val) or not _is_json_serializable(y_val):
            raise ChartingError("数据包含无法 JSON 序列化的值")
        data.append([x_val, y_val])

    payload = {
        "version": 1,
        "spec": {
            "type": spec["type"],
            "x": spec["x"],
            "y": spec["y"],
            "title": spec.get("title"),
        },
        "columns": [spec["x"], spec["y"]],
        "data": data,
    }

    # 确保整体可 JSON 序列化
    try:
        json.dumps(payload, ensure_ascii=False)
    except (TypeError, ValueError):
        raise ChartingError("payload 无法 JSON 序列化")

    return payload
