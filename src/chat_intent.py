"""Deterministic routes for explicit chat requests."""
import re

from src.query_reliability import sql_features
from src.query_confirmation import MONTH
from src.monthly_query import period_delta
from src.query_presentation import rank_limit

QUERY_ROUTING_REVISION = "V1.4.3 多产品验收"


def route_question(question, planner_enabled=False):
    if rank_limit(question) is not None:
        return "present"
    if (re.search(r"核对|对比|比较|差异|compare|reconcile", question, re.I)
            and re.search(r"CY\s*[/+、与和]\s*MM", question, re.I)
            and re.search(r"月份(?:字段|列)?|年月字段|日期字段", question)):
        return "month_compare"
    if re.fullmatch(r"\s*(?:(?:请|帮我|把上一轮结果|把上次结果|将结果)\s*)*"
                    r"(?:生成表格|转成表格|用表格展示|画(?:个)?图|绘图|生成图表|展示(?:全部|完整)结果)"
                    r"(?:吧|给我看看)?[。！？!?\s]*", question):
        return "present"
    if re.search(r"\bSQL\b|查询语句", question, re.I | re.ASCII) and re.search(
        r"上一[轮次条]|刚才|上一次|这条|该语句|历史|解释|怎么看|(?:查看|显示|给出|贴出).{0,12}SQL"
        r"|\b(?:last|previous|explain|show)\b", question, re.I
    ) and not re.search(r"重新执行|重跑|重新查询|生成.*SQL", question, re.I):
        return "history_sql"
    if re.search(r"(?:生成|导出|下载|查看|打开|制作|出一份).{0,16}报告(?![的中里])"
                 r"|\b(?:generate|export|download|view)\b.{0,35}\breport\b", question, re.I):
        return "report"
    if re.search(r"审计|复算|核对|校验.{0,8}(?:指标|填报)|(?:结案表|填报|汇总表).{0,16}(?:不同|不一致|差异)"
                 r"|(?:不同|不一致|差异).{0,16}(?:结案表|填报)|\baudit\b", question, re.I):
        return "audit"
    if (re.search(r"(?:哪些|什么|所有|全部|列出|显示|查看|展示).{0,8}(?:字段|列名)|字段(?:清单|列表)"
                  r"|(?:字段|列名).{0,5}(?:有哪些|是什么)|\b(?:list|show)\s+(?:the\s+)?(?:fields|columns)\b",
                  question, re.I) and not re.search(r"哪些表|显示.{0,8}(?:记录|结果)|按.{0,6}字段.{0,6}(?:汇总|计算)", question)):
        return "fields"
    if re.search(r"数据源(?:的)?(?:概况|概览|概述|基本情况|基本信息|结构|清单|总览)"
                 r"|(?:介绍|概述|概览).{0,16}(?:数据源|工作簿)|(?:数据源|工作簿).{0,12}(?:包含|包括|有什么)"
                 r"|表结构|有哪些(?:表|字段|列|数据源)|表名|字段名|列名"
                 r"|(?:多少|几个|几张|几列)(?:个)?(?:字段|表|列|数据源)|字段(?:类型|列表)"
                 r"|(?:工作簿|数据源|每张表|各表).{0,16}(?:行数|多少行|数据规模)"
                 r"|\b(?:source overview|list tables|schema overview|show columns)\b", question, re.I):
        return "overview"
    if re.search(r"(?:全部|所有|完整)(?:的)?(?:结果|明细|行|记录|数据|表格)|\b(?:all rows|full results)\b",
                 question, re.I):
        return "query"
    if MONTH.search(question) or period_delta(question):
        return "query"
    return "audit" if planner_enabled else "query"


def history_sql(messages, runs, planner_enabled=False):
    ordinary = next((m for m in reversed(messages) if m["role"] == "assistant" and m.get("sql")), None)
    run = runs[0] if runs else None
    if ordinary and run:
        submitted = run.get("submitted_at")
        use_planner = submitted > ordinary["created_at"] if submitted else planner_enabled
    else:
        use_planner = bool(run)
    if use_planner:
        statements = [query for step in run["step_execution_records"] for query in step.get("sql_queries", ())]
    else:
        statements = [{"sql": ordinary["sql"], "parameters": (ordinary.get("chart_payload") or {}).get(
            "sql_parameters", [])}] if ordinary else []
    if not statements:
        return "当前会话没有这次操作已保存的 SQL。", None
    operations = dict.fromkeys(op for query in statements for op in sql_features(query["sql"]))
    explanation = "已读取当前会话保存的原始 SQL。" + (" 语句包含" + "、".join(operations) + "。" if operations else "")
    scope = (ordinary.get("chart_payload") or {}).get("query_intent") if ordinary and not use_planner else None
    if scope and scope.get("version") == 1:
        group = "、".join(scope["dimensions"])
        explanation += f" 年月为 {scope['year']}-{scope['month']:02}，金额字段为 {scope['metric_column']}。"
        if group:
            explanation += f" 按 {group} 分组并按金额降序排列。"
        if scope.get("currency"):
            explanation += f" 金额按确认倍率 {scope['multiplier']:g} 计算，币种为 {scope['currency']}。"
    return explanation, {"history_sql": statements}
