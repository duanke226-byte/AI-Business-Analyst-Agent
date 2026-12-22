"""Exercise the app's actual uploader with local synthetic data and isolated metadata."""
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

from openpyxl import Workbook
import pytest
from streamlit.testing.v1 import AppTest

from src import chat_db, data_source_manager as manager, init_chat_db, workbook_ui as ui
from src.workbook_parser import open_workbook


def spreadsheet():
    book = Workbook()
    book.active.title = "Detail"
    book.active.append(["id", "value"])
    book.active.append([1, "test"])
    grouped = book.create_sheet("Summary")
    grouped.append(["title"])
    grouped.append(["id", "label", "amount"])
    grouped.append([1, "x", 2])
    book.create_sheet("Empty")
    buf = BytesIO()
    book.save(buf)
    return buf.getvalue()


@pytest.fixture
def app(tmp_path, monkeypatch):
    metadata = tmp_path / "meta.db"
    monkeypatch.setattr(chat_db, "DEFAULT_DB_PATH", metadata)
    monkeypatch.setattr(init_chat_db, "DEFAULT_DB_PATH", metadata)
    monkeypatch.setattr(manager, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(manager, "UPLOADS_DIR", tmp_path / "archive")
    init_chat_db.init_db(metadata)
    at = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=30)
    at.run()
    at.button[0].click().run()
    assert not at.exception
    return at


def confirm(at):
    return next(b for b in at.button if b.label.startswith("确认表头"))


def test_upload_adjust_and_register(app, monkeypatch):
    stage = Mock(wraps=ui.stage_workbook_upload)
    register = Mock(wraps=ui.register_workbook)
    monkeypatch.setattr(ui, "stage_workbook_upload", stage)
    monkeypatch.setattr(ui, "register_workbook", register)
    app.file_uploader[0].upload("sample.xlsx", spreadsheet()).run()
    assert not app.exception
    assert app.multiselect[0].options == ["Detail", "Summary", "Empty"]
    assert confirm(app).disabled
    app.multiselect[0].set_value([0, 1]).run()
    assert not app.exception
    assert confirm(app).disabled  # sparse summary title needs an explicit header
    headers = [n for n in app.number_input if "表头" in n.label]
    headers[1].set_value(2).run()
    assert not confirm(app).disabled
    cid = app.session_state["active_conversation_id"]
    confirm(app).click().run()
    assert not app.exception and app.success
    plan, target = register.call_args.args
    assert target == cid
    assert [c.sql_name for c in plan.selected_sheets[1].column_plan] == ["id", "label", "amount"]
    assert plan.selected_sheets[1].header_row == 2
    source, = chat_db.get_conversation_data_sources(cid)
    assert source["name"] == "sample.xlsx" and len(source["manifest"]) == 2
    app.run()
    assert confirm(app).disabled
    assert register.call_count == stage.call_count == 1
    # A second conversation must explicitly confirm; registration reuses the same cache.
    next(b for b in app.button if "新建对话" in b.label).click().run()
    other = app.session_state["active_conversation_id"]
    assert other != cid and not chat_db.get_conversation_data_sources(other)
    assert not app.success
    app.file_uploader[0].upload("sample.xlsx", Path(source["file_path"]).read_bytes()).run()
    app.multiselect[0].set_value([0, 1]).run()
    [n for n in app.number_input if "表头" in n.label][1].set_value(2).run()
    confirm(app).click().run()
    assert "Cache Hit" in app.success[0].value
    assert chat_db.get_conversation_data_sources(other)[0]["data_source_id"] == source["data_source_id"]
    app.session_state["active_conversation_id"] = cid
    app.run()
    assert any("Detail" in c.value and "Summary" in c.value for c in app.caption)


def test_xlsb_lazy_error_and_empty(app, tmp_path, monkeypatch):
    fixture = tmp_path / "fixture.xlsx"
    fixture.write_bytes(spreadsheet())
    calls = []
    def fake_open(path):
        calls.append(path.suffix)
        return open_workbook(fixture)
    monkeypatch.setattr(ui, "open_workbook", fake_open)
    app.file_uploader[0].upload("mock.xlsb", b"fake binary").run()
    assert calls == [".xlsb"] and not app.exception
    app.multiselect[0].set_value([2]).run()
    assert confirm(app).disabled
    app.multiselect[0].set_value([0]).run()
    count = len(calls)
    app.run()
    assert len(calls) == count
    monkeypatch.setattr(ui, "register_workbook", Mock(side_effect=ValueError("private marker")))
    confirm(app).click().run()
    assert app.error and not app.success and "private marker" not in app.error[0].value
    assert not chat_db.get_conversation_data_sources(app.session_state["active_conversation_id"])


def test_csv_still_uses_legacy_path(app):
    app.file_uploader[0].upload("simple.csv", b"col\nvalue\n").run()
    assert not app.exception and not app.multiselect
    source, = chat_db.get_conversation_data_sources(app.session_state["active_conversation_id"])
    assert source["source_type"] == "csv" and not source["manifest"]


def test_second_sheet_failure_after_preview(app, monkeypatch):
    book = Workbook()
    first = book.active
    first.title = "First"
    first.append(["id"])
    first.append([1])
    late = book.create_sheet("Late")
    late.append(["id"])
    for _ in range(30):
        late.append([1])
    late.append([2, "late column"])
    buf = BytesIO()
    book.save(buf)
    book.close()
    phases = []
    original = ui.register_workbook
    def observed(*args, progress_callback, **kwargs):
        def forward(**event):
            phases.append((event["sheet_index"], event["phase"]))
            progress_callback(**event)
        return original(*args, progress_callback=forward, **kwargs)
    monkeypatch.setattr(ui, "register_workbook", observed)
    app.file_uploader[0].upload("late.xlsx", buf.getvalue()).run()
    app.multiselect[0].set_value([0, 1]).run()
    confirm(app).click().run()
    assert (0, "sheet_complete") in phases and (1, "batch_start") in phases
    assert app.error and not app.success and not app.exception
    assert not chat_db.get_conversation_data_sources(app.session_state["active_conversation_id"])
    assert not list(manager.CACHE_DIR.glob("*.db"))
