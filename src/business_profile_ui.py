"""Explicit, editable business declarations for an authorized conversation table."""
from math import isfinite
import re
import sqlite3

import streamlit as st

from src.chat_db import save_business_profile
from src.month_comparison import compare_month
from src.exceptions import DataSourceError
from src.query_engine import build_schema_info
from src.query_semantics import AMOUNT_CONCEPTS


def render_business_profiles(cid, sources):
    if not sources or not st.toggle("编辑已确认业务口径", key=f"profile.open.{cid}"):
        return False
    options = [(source, table, [name for name, _ in columns])
               for source, info in zip(sources, build_schema_info(sources))
               for table, columns in info["tables"].items()]
    if not options:
        return False
    index = st.selectbox("口径适用的数据表", range(len(options)),
                         format_func=lambda i: f"{options[i][0]['name']} · {options[i][1]}")
    source, table, columns = options[index]
    profile = source.get("business_profiles", {}).get(table, {})
    amounts, aliases = dict(profile.get("amounts", {})), dict(profile.get("aliases", {}))
    section = st.radio("口径类型", ["指标字段与货币单位", "品牌别名"], horizontal=True)
    key = f"profile.{cid}.{source['data_source_id']}.{table}"
    if section == "指标字段与货币单位":
        labels = dict(zip(AMOUNT_CONCEPTS, ("花费", "销售额", "收入")))
        concept = st.selectbox("业务指标", AMOUNT_CONCEPTS, format_func=labels.__getitem__)
        current = amounts.get(concept, {})
        with st.form(f"{key}.{concept}"):
            field = st.selectbox("对应原始字段", columns, index=columns.index(current["column"])
                                 if current.get("column") in columns else None)
            original = st.text_input("原始金额单位", value=current.get("original_unit", ""),
                                     placeholder="例如千美元")
            currency = st.text_input("同币种基准单位（币种代码）", value=current.get("currency", ""),
                                      placeholder="例如 USD")
            scale = st.number_input("原单位到同币种基准单位的倍率", min_value=1e-9,
                                    value=current.get("multiplier", 1.0))
            save = st.form_submit_button("确认并保存指标口径")
        if not save:
            return False
        if not field or not original.strip() or not re.fullmatch(r"[A-Z]{3}", currency.strip().upper()) or not isfinite(scale):
            st.error("请选择字段，填写原始单位、三字母币种代码和有效倍率。倍率只改变同币种计量单位。")
            return False
        amounts[concept] = dict(column=field, original_unit=original.strip(),
                                currency=currency.strip().upper(), multiplier=scale)
    else:
        field = st.selectbox("品牌对应字段", columns, index=None)
        if not field:
            return False
        groups = dict(aliases.get(field, {}))
        group = st.selectbox("要编辑的品牌", [None, *groups], format_func=lambda x: x or "新增品牌")
        with st.form(f"{key}.alias.{field}.{group}"):
            canonical = group or st.text_input("标准品牌名")
            variants = st.text_area("已确认的别名，每行一个。留空可删除已有规则。",
                                    value="\n".join(groups.get(group, [])))
            save = st.form_submit_button("确认并保存品牌别名")
        if not save:
            return False
        if not canonical.strip():
            st.error("请填写已确认的标准品牌名。")
            return False
        if values := [v.strip() for v in variants.splitlines() if v.strip()]:
            groups[canonical.strip()] = values
        else:
            groups.pop(canonical, None)
        aliases[field] = groups
    save_business_profile(cid, source["data_source_id"], table, {"amounts": amounts, "aliases": aliases})
    return True


def render_month_comparison(cid, sources):
    if not sources or not st.toggle("核对 CY/MM 与月份字段", key=f"month.open.{cid}"):
        return
    options = [(info["alias"], table, [col for col, _ in columns])
               for info in build_schema_info(sources) for table, columns in info["tables"].items()]
    if not options:
        return
    index = st.selectbox("月份核对用表", range(len(options)),
                         format_func=lambda i: ".".join(options[i][:2]))
    alias, table, columns = options[index]
    with st.form(f"month.{cid}.{alias}.{table}"):
        year = st.selectbox("年份字段（CY）", columns, index=None)
        mm = st.selectbox("月份编号字段（MM）", columns, index=None)
        full = st.selectbox("含年份的日期或月份字段", columns, index=None)
        amount = st.selectbox("按原单位汇总的金额字段", columns, index=None)
        month = st.text_input("目标年月", placeholder="YYYY-MM")
        filter_col = st.selectbox("两侧共用的筛选字段（可选）", columns, index=None)
        filter_value = st.text_input("原始筛选值（可选）")
        submit = st.form_submit_button("核对两种年月口径")
    if not submit:
        return
    if not all((year, mm, full, amount, month)) or (filter_col is None) != (filter_value == ""):
        st.error("请填全年月与金额字段。如需筛选，请同时选择字段并填写原始值。")
        return
    try:
        result = compare_month(sources, alias, table, year, mm, full, amount, month, filter_col, filter_value)
    except (ValueError, sqlite3.Error, DataSourceError):
        st.error("无法完成核对，请检查年月格式、字段选择和数据源。")
        return
    st.caption(f"共同范围 {result['scope_rows']:,} 行。金额使用原始单位。")
    st.table([{"口径": label, "匹配行": result["matched"][i], "仅该口径匹配": result["exclusive"][i],
               "共同范围内无法解析年月": result["unparsed"][i], "可汇总行": result["numeric_rows"][i],
               "可汇总金额合计": result["totals"][i]} for i, label in enumerate(("CY/MM", "日期或月份字段"))])
    if result["difference"] is not None:
        st.write(f"合计差（CY/MM 减日期或月份字段）为 {result['difference']:,}。")
    else:
        st.warning("至少一侧没有完整可汇总的金额，合计差待确认。")
    if any(result["exclusive"]) or any(result["unparsed"]):
        st.warning("两种口径覆盖不同或存在无法解析的行。请确认采用哪一侧，普通查询不会合并两侧。")
