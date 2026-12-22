"""Deterministic advertising semantics. Match source labels, retain SQLite identifiers."""
import re
import unicodedata
from dataclasses import dataclass


ALIASES = {
    "brand": ("品牌",),
    "campaign": ("活动", "广告活动"),
    "campaign_name": ("活动名称", "广告活动名称"),
    "date": ("日期",), "year": ("年份",), "month": ("月份",),
    "media": ("媒体", "渠道", "channel"), "media_type": ("媒体类型", "渠道类型"),
    "product": ("产品", "标准品名", "产品名称"), "product_line": ("产品线",),
    "product_nickname": ("产品昵称", "产品别名", "product alias", "product nickname"),
    "spend": ("spending", "cost", "media cost", "花费", "投放花费", "消耗", "投放金额", "spd", "spd'000"),
    "impressions": ("imp", "impression", "曝光", "曝光量"),
    "clicks": ("click", "点击", "点击量"),
    "sales_amount": ("sales", "sales amount", "销售额", "销售金额"),
    "revenue": ("收入", "营收"), "uv": ("unique visitors", "独立访客"),
    "add_to_cart": ("加购", "加购次数"),
}


def normalize_dimension_value(value: str, *, aliases=None) -> str:
    """Optional entity aliases are explicitly supplied, keyed by normalized value."""
    key = " ".join(unicodedata.normalize("NFKC", value).casefold().split())
    return aliases.get(key, key) if aliases else key


def normalize_column(value: str) -> str:
    key = normalize_dimension_value(value).replace("’", "'").replace("‘", "'")
    return re.sub(r"[\s_.\-‐‑–—/]+", " ", key).strip()


@dataclass(frozen=True)
class FieldSemantic:
    actual_column: str
    original_column: str
    unit: str | None = None
    unit_status: str = "unknown"

    def __post_init__(self):
        if self.unit_status not in {"unknown", "inferred", "confirmed"}:
            raise ValueError("Invalid unit status")
        if (self.unit_status == "unknown") != (self.unit is None):
            raise ValueError("Unit and status must agree")

    @property
    def normalized_column(self):
        return normalize_column(self.original_column)


@dataclass(frozen=True)
class FieldMatchResult:
    concept: str
    actual_column: str | None
    original_column: str | None
    normalized_column: str | None
    match_method: str
    confidence: str
    candidates: tuple[FieldSemantic, ...]
    warnings: tuple[str, ...]


def match_field(concept, columns):
    keys = {normalize_column(alias) for alias in (*ALIASES[concept], concept)}
    candidates = tuple(col for col in columns if col.normalized_column in keys)
    if len(candidates) != 1:
        method = "ambiguous" if candidates else "not_found"
        return FieldMatchResult(concept, None, None, None, method, "low", candidates,
                                (f"{concept}: {method}",))
    col, = candidates
    if col.original_column == concept:
        method = "exact"
    elif col.normalized_column == normalize_column(concept):
        method = "normalized"
    else:
        method = "alias"
    warnings = ()
    if concept == "spend" and col.normalized_column == "spd'000" and col.unit_status != "confirmed":
        warnings = ("Spend scale requires confirmation",)
    return FieldMatchResult(concept, col.actual_column, col.original_column,
                            col.normalized_column, method, "medium" if warnings else "high",
                            candidates, warnings)
