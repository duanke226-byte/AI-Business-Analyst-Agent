from io import BytesIO

from golden_workbook import golden_workbook
from test_workbook_ui import app, confirm
from src import chat_db


def test_confirm_compare_and_restore(app):
    stream = BytesIO()
    golden_workbook().save(stream)
    app.file_uploader[0].upload("Golden.xlsx", stream.getvalue()).run()
    app.multiselect[0].set_value([0, 1]).run()
    confirm(app).click().run()
    cid = app.session_state["active_conversation_id"]
    book, = chat_db.get_conversation_data_sources(cid)
    sid = book["data_source_id"]
    raw, summary = [e["table_name"] for e in book["manifest"]]
    key = f"audit.{cid}.{sid}"
    app.toggle(key=f"audit.open.{cid}").set_value(True).run()
    app.selectbox(key=f"audit.book.{cid}").set_value(sid).run()
    app.selectbox(key=key+".raw").set_value(raw).run()
    app.selectbox(key=key+".ref").set_value(summary).run()
    app.selectbox(key=key+".metric").set_value("cpm").run()
    key += f".{raw}.{summary}.cpm"
    app.selectbox(key=key+".reported").set_value("Reported CPM")
    app.text_input(key=key+".reported_unit").set_value("USD")
    app.selectbox(key=key+".channel").set_value("Channel")
    app.selectbox(key=key+".grain").set_value("整体")
    app.selectbox(key=key+".refgrain").set_value("整体")
    app.multiselect(key=key+".reference.filters").set_value(["Channel"]).run()
    app.text_input(key=key+".reference.eq.Channel").set_value("Total").run()
    assert app.button(key=key+".run").disabled
    assert any("spend 基准货币单位" in message.value for message in app.warning)
    assert not chat_db.list_audit_records(cid)
    assert app.selectbox(key=key+".spend.column").value == "Spend"
    app.text_input(key=key+".spend.unit").set_value("USD").run()
    assert not app.button(key=key+".run").disabled
    app.button(key=key+".run").click().run()
    assert not app.exception and not app.error
    assert any("简单算术平均一致" in message.value for message in app.info)
    app.run()
    record, = chat_db.list_audit_records(cid)
    spend, impressions = record["semantic_confirmations"]
    assert (spend["actual_column"], spend["unit"], spend["multiplier"], spend["status"]) == (
        "Spend", "USD", 1, "USER_CONFIRMED")
    assert impressions["actual_column"] == "IMP" and impressions["status"] == "AUTO_CONFIRMED"
    assert record["analysis_scope"]["reported_unit"] == "USD"
    result = record["audit_result"]
    assert (result["calculated_value"], result["reported_value"], result["relative_difference"]) == (16, 15, .0625)
    assert result["explanation_code"] == "WEIGHTED_VS_SIMPLE_AVERAGE"
