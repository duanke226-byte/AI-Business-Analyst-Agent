"""Exercise the published demo data through ordinary chat and chart history."""
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from golden_workbook import golden_workbook
from src import agent, chat_db, data_source_manager
from src.query_engine import quote_identifier
from test_workbook_ui import app, confirm


@pytest.fixture(autouse=True)
def missing_db(monkeypatch, tmp_path):
    missing_db = tmp_path / "missing-sales.db"
    monkeypatch.setattr(data_source_manager, "SALES_DB_PATH", missing_db)
    return missing_db


def test_public_demo_join_chart_and_history(app, monkeypatch, missing_db):
    cid = app.session_state["active_conversation_id"]
    assert not any(s["source_type"] == "sales_db" for s in chat_db.list_data_sources())
    # A stale entry in an existing installation must also stay out of the source picker.
    data_source_manager.register_sales_db_source(sales_db_path=missing_db)
    app.run()
    assert not any(w.label == "选择要关联的数据源" for w in app.selectbox)

    stream = BytesIO()
    golden_workbook().save(stream)
    app.file_uploader[0].upload("Golden.xlsx", stream.getvalue()).run()
    app.multiselect[0].set_value([0]).run()
    confirm(app).click().run()
    targets = Path(__file__).resolve().parents[1] / "demo" / "channel_targets.csv"
    app.file_uploader[0].upload(targets.name, targets.read_bytes()).run()

    raw, target = chat_db.get_conversation_data_sources(cid)
    raw_table = quote_identifier(raw["manifest"][0]["table_name"])
    target_table = quote_identifier(target["table_name"])
    sql = (
        f"SELECT r.Channel, r.Spend, t.TargetSpend FROM source_1.{raw_table} r "
        f"JOIN source_2.{target_table} t ON r.Channel=t.Channel ORDER BY r.Channel"
    )
    plan = json.dumps({"can_answer": True, "sql": sql, "chart": {
        "type": "bar", "x": "Channel", "y": "Spend", "title": "渠道花费",
    }})
    request = Mock(return_value=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=plan))]))
    monkeypatch.setattr(agent, "_call_llm", request)
    app.chat_input[0].set_value("关联渠道预算和实际花费，按渠道画实际花费柱状图。").run()
    assert not app.exception
    message = chat_db.get_messages(cid)[-1]
    assert message["sql"] == sql
    assert any(e.label == "查看SQL" for e in app.expander)
    assert [block.value for block in app.code] == [sql]
    assert "`Channel` = `A` · `Spend` = `100` · `TargetSpend` = `120`" in message["content"]
    assert "`Channel` = `B` · `Spend` = `300` · `TargetSpend` = `250`" in message["content"]
    assert message["chart_payload"]["data"] == [["A", 100], ["B", 300]]
    assert app.get("vega_lite_chart")
    assert not chat_db.list_agent_runs(cid)

    other = chat_db.create_conversation("Unlinked")
    app.session_state["active_conversation_id"] = other
    app.run()
    assert not chat_db.get_conversation_data_sources(other) and not app.get("vega_lite_chart")
    assert not app.code
    app.session_state["active_conversation_id"] = cid
    app.run()
    assert app.get("vega_lite_chart") and request.call_count == 1
    assert [block.value for block in app.code] == [sql]
