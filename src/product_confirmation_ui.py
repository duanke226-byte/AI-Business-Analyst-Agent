"""One confirmation card for the active product analysis."""
import copy

import streamlit as st

from src.exceptions import DataSourceError, ProductScopeError, QueryExecutionError, QueryRejectedError
from src.product_analysis import selected_pairs
from src.product_workflow import choose_table, natural, problems, save_resume
from src.query_reliability import query_diagnostic


def _coverage_label(item):
    if not item.get("available"):
        return "当前表无可用口径"
    if not item["records"]:
        return "无记录"
    months = item["months"]
    status = "部分覆盖" if item["partial"] else "完整覆盖"
    span = f"{months[0]} 至 {months[-1]}，共 {len(months)} 个月" if months else "无法识别对应月份"
    return f"{status}，{span}"


def render_product_confirmation(cid, pending_id, pending):
    key = f"product.{cid}.{pending_id}"
    task = copy.deepcopy(pending)
    with st.container(border=True):
        st.markdown("**业务名称与口径确认**")
        if task["table_options"]:
            index = st.selectbox("授权源表", range(len(task["table_options"])), index=None, key=f"{key}.table",
                                 format_func=lambda i: (task["table_options"][i]["scope"]["source_name"]
                                                         + " · " + task["table_options"][i]["scope"]["table"]))
            if index is None:
                if st.button("取消这次分析", key=f"{key}.cancel"):
                    save_resume(cid, pending_id, task, cancel=True)
                    st.rerun()
                return
            choose_table(task, index)
        scope = task["scope"]
        st.text(scope["source_name"] + " · " + scope["table"])
        missing = problems(task)
        if missing:
            st.caption("待确认  " + "、".join(missing))
        with st.form(f"{key}.form"):
            manual = []
            for i, group in enumerate(task["groups"]):
                if group["selected"]:
                    pairs = " / ".join(f"{brand} · {product}" for brand, product in selected_pairs(group))
                    st.text(f"已识别 {group['original']} · {pairs}")
                    continue
                st.markdown("**查询名称**")
                st.text(group["original"])
                if group.get("brand_term"):
                    st.caption(f"输入拆分 {group['brand_term']} · {group.get('product_term', '')}")
                candidates = group["candidates"]

                def candidate_label(index):
                    candidate = candidates[index]
                    pair = " / ".join(f"{b} · {p}" for b, p in candidate["pairs"])
                    return f"{index+1}. {pair} · {'、'.join(candidate['basis'])} · 源表 {candidate['records']:,} 行"

                group["selected"] = st.multiselect("标准品牌和产品（可多选）", range(len(candidates)),
                                                    default=group["selected"], format_func=candidate_label,
                                                    key=f"{key}.product.{i}")
                with st.expander("手动填写品牌 / 产品"):
                    brand = st.text_input("源表实际品牌", key=f"{key}.brand.{i}")
                    product = st.text_input("源表实际产品", key=f"{key}.manual.{i}")
                    if brand or product:
                        manual.append((i, brand, product))
            if "标准品牌 / 产品" in missing:
                mode = st.radio("产品映射适用范围", ["仅本次使用", "记住此映射"], horizontal=True,
                                index=int(task["remember"]), key=f"{key}.remember")
                task["remember"] = mode == "记住此映射"
            period = task["period"]
            year = task["year"]
            choices = ["custom"] if not year else ["natural", "fy", "custom"]
            labels = {"natural": f"自然年 {year}", "fy": f"财年 FY{year}", "custom": "其他或自定义期间"}
            if not period or {"明确接受已有月份覆盖", "可用财年口径或自定义期间"}.intersection(missing):
                for kind, evidence in task["coverage_options"].items():
                    st.caption(labels[kind] + " · " + _coverage_label(evidence))
                chosen = st.selectbox("统计期间", choices,
                                      index=choices.index(period["kind"]) if period and period["kind"] in choices else None,
                                      format_func=labels.__getitem__, key=f"{key}.period")
                start = st.text_input("自定义开始年月", value=period.get("start", "") if period else "",
                                      placeholder="YYYY-MM", key=f"{key}.start")
                end = st.text_input("自定义结束年月", value=period.get("end", "") if period else "",
                                    placeholder="YYYY-MM", key=f"{key}.end")
                if chosen == "custom":
                    task["period"] = {"kind": "custom", "start": start, "end": end} if start and end else None
                elif chosen == "natural":
                    task["period"] = natural(year)
                elif chosen == "fy":
                    task["period"] = {"kind": "fy", "year": year}
                task["accepted"] = st.checkbox("接受选定期间按已有覆盖月份统计", value=task["accepted"],
                                               key=f"{key}.accept")
            else:
                scope_label = (f'{period["start"]} 至 {period["end"]}' if period["kind"] == "custom"
                               else labels[period["kind"]])
                st.caption("统计期间  " + scope_label)
            year_col, number_col, full_col = scope["month_fields"]
            date_fields = {"pair": " / ".join((year_col, number_col))} if year_col and number_col else {}
            if full_col:
                date_fields["full"] = full_col
            if task["basis"]:
                st.caption("年月字段  " + date_fields.get(task["basis"], task["basis"]))
            elif date_fields:
                task["basis"] = st.selectbox("年月字段", list(date_fields), index=None,
                                             format_func=date_fields.__getitem__, key=f"{key}.month_basis")
            else:
                st.warning("授权源表缺少可用的年月字段。请换用具备年月字段的表。")
            amounts = list(scope["amounts"])
            current = task["amount"]
            if "金额字段" in missing:
                task["amount"] = st.selectbox("金额字段", amounts, index=None, key=f"{key}.amount")
                if scope["equivalent"]:
                    base, scaled = scope["equivalent"]
                    st.caption(f"已验证 {base} = {scaled} × 1,000。币种以已确认的源表口径为准。")
            else:
                st.caption("金额字段  " + current + ("（原口径）" if task.get("raw_amount") else ""))
            if "Format 对应字段" in missing:
                formats = scope["formats"]
                details = scope.get("format_details", {})
                if formats:
                    task["format"] = st.selectbox(
                        "Format 对应字段", formats, index=None, key=f"{key}.format",
                        format_func=lambda f: f'{details.get(f, {}).get("label", f)} · '
                                              f'{details.get(f, {}).get("meaning", "源表字段")}',
                    )
                else:
                    st.warning("授权源表没有可用的广告形式或点位字段。请换用具备该字段的表或减少分组。")
            elif "format" in task["dimensions"]:
                st.caption("Format  " + task["format"])
            if task["needs_share"]:
                denominators = {"own": "占各产品自身总额", "combination": "占该媒体组合内各产品合计"}
                selected = task["share"]
                if selected:
                    st.caption("占比分母  " + denominators[selected])
                else:
                    task["share"] = st.selectbox("占比分母", list(denominators), index=None,
                                                 format_func=denominators.__getitem__, key=f"{key}.share")
            submit = st.form_submit_button("确认并继续查询")
            cancel = st.form_submit_button("取消这次分析")
        if submit or cancel:
            try:
                save_resume(cid, pending_id, task, cancel=cancel, manual=manual)
            except ProductScopeError as exc:
                st.error(str(exc))
                return
            except DataSourceError:
                st.error("数据源不可用，请检查当前会话的数据源和缓存后重试。")
                return
            except (QueryExecutionError, QueryRejectedError) as exc:
                diagnostic = query_diagnostic(exc)
                st.error(diagnostic["stage"] + "。" + diagnostic["action"])
                return
            st.rerun()
