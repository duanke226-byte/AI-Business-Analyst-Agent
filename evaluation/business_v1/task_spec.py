"""Authoring helpers for benchmark tasks, shared across the two partitions."""

def task(id_, domain, skill, requests, tables, fields, entities, period, metric, outputs, *,
         paths=("nl2sql",), status="complete", confirmation=None, fault=None, intent="query"):
    """An output is (requirement description, reference SQL, status)."""
    return {
        "id": id_,
        "group": id_,
        "domain": domain,
        "skill": skill,
        "requests": requests,
        "tables": tables.split(),
        "fields": fields.split(),
        "entities": entities,
        "period": period,
        "metric": metric,
        "outputs": outputs,
        "paths": list(paths),
        "status": status,
        "confirmation": confirmation,
        "fault": fault,
        "intent": intent,
    }


def output(description, sql, state="value"):
    return {"requirement": description, "sql": sql, "state": state}


def month(column):
    return f"substr(replace({column}, '/', '-'), 1, 7)"


def ads(months, extra="1=1"):
    return f"{month('day')} IN ({months}) AND ({extra})"


def net_orders():
    return """WITH refunds_by_order AS (SELECT order_id, SUM(amount) AS refunded FROM refunds GROUP BY order_id),
    paid AS (SELECT o.*, o.gross - COALESCE(r.refunded, 0) AS net FROM orders o
    LEFT JOIN refunds_by_order r ON r.order_id=o.order_id WHERE o.status='paid')"""


def flows():
    return """WITH unique_flows AS (SELECT event_id, sku, wh, day, kind, qty
                                 FROM movements GROUP BY event_id, sku, wh, day, kind, qty)"""
