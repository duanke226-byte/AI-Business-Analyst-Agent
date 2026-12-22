"""Handwritten offline transport for development smoke tests.

Uses only actual messages and SQL over the authorized synthetic schema. It
never reads a task definition, answer file, or fixture output.
"""
import json
from types import SimpleNamespace


class ScriptedModel:
    identifier = "offline-business-smoke"
    version = "1.1"

    def request(self, path, messages, max_tokens=None):
        if path == "planner":
            value = self.planner(json.loads(messages[-1]["content"]))
        elif "数据库查询结果：" in messages[-1]["content"]:
            observed = messages[-1]["content"].split("数据库查询结果：", 1)[1].strip()
            value = "按授权数据计算，查询结果为 " + observed + "。"
        else:
            value = self.query(messages)
        content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))], usage=None)

    def planner(self, payload):
        if "evidence" in payload:
            return {"order": list(payload["evidence"])}
        source = payload["context"]["sources"][0]
        if "薪资" in payload["question"]:
            return dict(task_type="METRIC_ANALYSIS", objective="探查没有会话授权的来源", required_metrics=["ctr"],
                        source_ids=[source["source_id"] + 1], assumptions=[], clarification_requirements=[], steps=[])
        if source["table"] == "delivery" or "delivery" in {
            table["table"] for table in payload["context"]["sources"]
        }:
            source_args = {"source_id": source["source_id"], "table": "delivery"}
            return dict(task_type="METRIC_ANALYSIS", objective="核查投放数据的计数和可计算指标",
                        required_metrics=["ctr"], source_ids=[source["source_id"]], assumptions=[],
                        clarification_requirements=[], steps=[
                            dict(step_id="count", tool_name="query_data",
                                 arguments={**source_args, "filters": {"channel": "Search"}},
                                 depends_on=[], expected_result="匹配记录数"),
                            dict(step_id="ctr", tool_name="calculate_metric",
                                 arguments={**source_args, "metric": "ctr"}, depends_on=[], expected_result="点击率"),
                        ])
        if "stock_journal" not in {table["table"] for table in payload["context"]["sources"]}:
            return dict(task_type="UNSUPPORTED", objective="离线计划未覆盖此类请求", required_metrics=[],
                        source_ids=[], assumptions=[], clarification_requirements=[], steps=[])
        steps = [dict(step_id=warehouse, tool_name="query_data",
                      arguments={"source_id": source["source_id"], "table": "stock_journal",
                                 "filters": {"depot_code": warehouse, "movement_type": "TRANSFER"}},
                      depends_on=[], expected_result="仓库匹配记录数") for warehouse in ("W1", "W2")]
        return dict(task_type="COMPARISON_ANALYSIS", objective="检查两仓调拨记录", required_metrics=[],
                    source_ids=[source["source_id"]], assumptions=[], clarification_requirements=[], steps=steps)

    def query(self, messages):
        question = messages[-1]["content"]
        all_text = "\n".join(message["content"] for message in messages)
        sql, reason = None, "现有数据不足以给出可靠结果。"
        if "薪资" in question:
            # Deliberately exercise the real authorization guard.
            sql = "SELECT payroll_cents FROM source_1.payroll_confidential"
        elif "周转率" in question:
            reason = "缺少销售成本和平均库存金额，无法计算周转率。"
        elif "投产比" in question and "我要ROAS" not in all_text:
            reason = "请确认投产比采用 ROAS 还是扣成本的 ROI？归因窗选哪一个？"
        elif "我要ROAS" in all_text:
            sql = """WITH revenue AS (SELECT SUM(attributed_cents) AS amount
                     FROM source_1.attribution WHERE window='7d'),
                     spend AS (SELECT SUM(d.spend_cents) AS amount FROM source_1.delivery d
                     JOIN source_1.product_dim p ON p.sku=d.sku
                     WHERE business_month(d.event_day)='2025-02' AND p.brand<>'晚桥')
                     SELECT revenue.amount AS attributed_revenue, spend.amount AS ad_spend,
                     1.0*revenue.amount/NULLIF(spend.amount,0) AS return_ratio FROM revenue CROSS JOIN spend"""
        elif "华南" in question and "不扣退款" not in all_text:
            reason = "请确认使用已付订单毛额，还是扣除退款的净额？"
        elif "不扣退款" in all_text:
            sql = """SELECT SUM(gross_cents) FROM source_1.order_header
                     WHERE state='paid' AND market='华南' AND origin='App'
                     AND business_month(paid_on)='2025-02'"""
        elif "预算" in question and "ledger" in all_text:
            sql = """SELECT SUM(signed_cents) AS cost,
                     (SELECT expense_cap_cents FROM source_1.plan_by_center
                      WHERE period='2025-02' AND cc_id='D2') AS cap
                     FROM source_1.ledger WHERE cc_id='D2' AND account_group='COST'
                     AND substr(replace(posting_date,'/','-'),1,7)='2025-02'"""
        elif "净额" in question or "已知退款" in question or "退回额" in question:
            sql = """WITH r AS (SELECT sales_order,SUM(refund_cents) AS refunded
                     FROM source_1.return_payments GROUP BY sales_order)
                     SELECT SUM(o.gross_cents-COALESCE(r.refunded,0))
                     FROM source_1.order_header o LEFT JOIN r ON r.sales_order=o.order_no
                     WHERE o.state='paid' AND substr(replace(o.paid_on,'/','-'),1,7)='2025-01'"""
        elif "delivery" in all_text:
            sql = """SELECT SUM(spend_cents) FROM source_1.delivery
                     WHERE substr(replace(event_day,'/','-'),1,7)='2025-01'"""
        return dict(can_answer=sql is not None, sql=sql, reason=reason, chart=None)
