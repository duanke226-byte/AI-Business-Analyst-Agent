"""Local, read-only value grounding for conversational queries."""
from datetime import date
import json
from pathlib import Path
import re

from src.business_semantics import ALIASES, FieldSemantic, match_field, normalize_dimension_value


CATEGORY_CONCEPTS = ("brand", "campaign", "campaign_name", "media", "media_type",
                     "product", "product_line")
AMOUNT_CONCEPTS = ("spend", "sales_amount", "revenue")
FIELD_CONCEPTS = (*CATEGORY_CONCEPTS, "date", *AMOUNT_CONCEPTS)
ALIAS_CONFIG = Path(__file__).resolve().parents[1] / "data" / "confirmed_value_aliases.json"


def semantic_columns(source, table, columns):
    entry = next((item for item in source.get("manifest", ()) if item["table_name"] == table), {})
    original = {col["sql_name"]: col["original_name"] for col in entry.get("columns", ())}
    return tuple(FieldSemantic(name, original.get(name, name)) for name, _ in columns)


def business_date(value):
    """Map unambiguous calendar-date encodings to ISO without guessing date order."""
    if not isinstance(value, (str, int)):
        return None
    value = str(value).strip()
    parts = re.fullmatch(
        r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})(?:日)?"
        r"(?:[T ](?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?",
        value, re.ASCII,
    )
    if parts:
        year, month, day = map(int, parts.groups())
    elif re.fullmatch(r"[0-9]{8}", value):
        year, month, day = int(value[:4]), int(value[4:6]), int(value[6:])
    else:
        parts = re.fullmatch(r"([0-9]{1,2})[/-]([0-9]{1,2})[/-]([0-9]{4})", value)
        if not parts:
            return None
        first, second, year = map(int, parts.groups())
        if first <= 12 and second <= 12 and first != second:
            return None
        month, day = (second, first) if first > 12 else (first, second)
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def business_month(value, month=None):
    """Year-aware month keys. Month-only values need an explicit year field."""
    if value is None:
        return None
    text = str(value).strip()
    if month is not None:
        number = re.fullmatch(r"(0?[1-9]|1[0-2])(?:\.0+|月)?", str(month).strip())
        year = re.fullmatch(r"(19\d{2}|20\d{2})(?:\.0+)?", text)
        return f"{year[1]}-{int(number[1]):02}" if year and number else None
    key = re.fullmatch(r"(19\d{2}|20\d{2})[-/.年 ]?(0?[1-9]|1[0-2])月?", text)
    if key:
        return f"{key[1]}-{int(key[2]):02}"
    day = business_date(value)
    return day[:7] if day else None


def confirmed_aliases(sources, schema, path=None):
    """Load explicit local alias groups, bound to the imported file hash and column."""
    try:
        entries = json.loads((path or ALIAS_CONFIG).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        entries = []
    if not isinstance(entries, list):
        entries = []
    mappings = {}
    conflicted = set()
    for source, info in zip(sources, schema):
        configured = [entry for entry in entries if isinstance(entry, dict) and source.get("file_hash")
                      and entry.get("file_hash") == source["file_hash"]]
        saved = [dict(table=table, column=column, canonical=canonical, variants=variants)
                 for table, profile in source.get("business_profiles", {}).items()
                 for column, groups in profile.get("aliases", {}).items()
                 for canonical, variants in groups.items()]
        overridden = {(item["table"], item["column"]) for item in saved}
        for entry in [e for e in configured if (str(e.get("table")), str(e.get("column"))) not in overridden] + saved:
            table, column = entry.get("table"), entry.get("column")
            if not isinstance(table, str) or not isinstance(column, str):
                continue
            if column not in dict(info["tables"].get(table, ())):
                continue
            target, variants = entry.get("canonical"), entry.get("variants")
            if not isinstance(target, str) or not isinstance(variants, list):
                continue
            if not target.strip() or not variants or not all(isinstance(v, str) and v.strip() for v in variants):
                continue
            key = info["alias"], table, column
            group = mappings.setdefault(key, {})
            canonical = normalize_dimension_value(target)
            for raw in [target, *variants]:
                value = normalize_dimension_value(raw)
                if group.setdefault(value, canonical) != canonical:
                    conflicted.add(key)
    return {key: group for key, group in mappings.items() if key not in conflicted}


def business_category(value, aliases=None):
    return normalize_dimension_value(value, aliases=aliases) if isinstance(value, str) else value


def field_guidance(sources, schema):
    lines = []
    for source, info in zip(sources, schema):
        for table, columns in info["tables"].items():
            namespace = f"{info['alias']}.{table}"
            fields = semantic_columns(source, table, columns)
            for concept in FIELD_CONCEPTS:
                approved = source.get("business_profiles", {}).get(table, {}).get("amounts", {}).get(concept)
                if approved and approved["column"] in dict(columns):
                    lines.append(f"{namespace} {concept}: 已确认字段 {approved['column']}，"
                                 f"原始单位 {approved['original_unit']}，同币种倍率 "
                                 f"{approved['multiplier']} 至 {approved['currency']}。")
                    continue
                match = match_field(concept, fields)
                if match.candidates:
                    names = ", ".join(f"{c.actual_column}（原字段 {c.original_column}）" for c in match.candidates)
                    status = {"high": "唯一匹配", "medium": "金额单位或倍率待确认",
                              "low": "存在歧义，需要明确字段"}[match.confidence]
                    lines.append(f"{namespace} {concept}: {names}（{status}）")
    return "\n".join(lines[:100]) or "（无）"


def resolve_field(label, fields):
    key = normalize_dimension_value(label)
    concepts = [concept for concept in FIELD_CONCEPTS
                if key in {normalize_dimension_value(name) for name in (concept, *ALIASES[concept])}]
    if len(concepts) != 1:
        return None
    match = match_field(concepts[0], fields)
    return match.actual_column if match.confidence == "high" else None
