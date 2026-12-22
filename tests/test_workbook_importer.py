"""Selected-sheet registration using synthetic workbooks and private test databases."""
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
import json
import sqlite3
from unittest.mock import patch

from openpyxl import Workbook
import pytest

from src import chat_db
from src import workbook_importer as wi
from src.data_source_manager import register_workbook, sha256_of_file
from src.init_chat_db import init_db
from src.query_engine import build_multi_source_connection
from src.workbook_parser import analyze_header


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "source.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "明细"
    header = ["key", "key", '带"引号', "date", "flag"]
    sheet.append(header)
    sheet.append([1, "001", 1, datetime(2025, 1, 1), True])
    sheet.append([None] * 5)
    sheet.append([2, "N/A", 1.25, 45000.5, False])
    sheet.append([None, None, None, "literal", None])
    sheet = book.create_sheet("lookup")
    sheet.append(["title"])
    sheet.append(["id"])
    sheet.append([1])
    book.create_sheet("unselected").append(["private"])
    book.save(path)
    book.close()
    sheets = (wi.SelectedSheet(0, "明细", 1, "sheet_明细", analyze_header(header).columns),
              wi.SelectedSheet(1, "lookup", 2, "select", analyze_header(["id"]).columns))
    plan = wi.WorkbookImportPlan(path, sha256_of_file(path), sheets)
    options = dict(db_path=tmp_path / "chat.db", uploads_dir=tmp_path / "uploads",
                   cache_dir=tmp_path / "cache", batch_size=2)
    init_db(options["db_path"])
    return plan, options


def test_registration_query_and_stats(project):
    plan, options = project
    cid = chat_db.create_conversation("test", options["db_path"])
    progress = []
    sid, result = register_workbook(plan, cid, progress_callback=lambda **e: progress.append(e), **options)
    assert result.total_rows == 4 and not result.cache_hit
    sheet, lookup = result.tables
    assert (sheet.rows_read, sheet.rows_written, sheet.rows_skipped_empty) == (4, 3, 1)
    assert "possible_excel_serial" in sheet.warnings
    assert sheet.profile["types"] == ["integer", "text", "real", "text", "boolean"]
    manifest = chat_db.list_data_source_tables(sid, options["db_path"])
    assert json.loads(manifest[0]["type_profile_json"]) == sheet.profile
    assert [e["phase"] for e in progress].count("sheet_complete") == 2
    assert progress[-1]["rows_written"] == 1
    sources = chat_db.get_conversation_data_sources(cid, options["db_path"])
    conn, _ = build_multi_source_connection(sources)
    with closing(conn):
        assert conn.scratch is None
        assert conn.execute('SELECT * FROM source_1.sheet_明细').fetchall() == [
            (1, "001", 1.0, "2025-01-01T00:00:00", 1),
            (2, "N/A", 1.25, "45000.5", 0), (None, None, None, "literal", None)]
        assert conn.execute('SELECT COUNT(*) FROM sheet_明细 JOIN "select" ON key=id').fetchone() == (1,)
    with closing(sqlite3.connect(result.cache_path)) as db:
        assert set(db.execute("SELECT name FROM sqlite_master WHERE type='table'")) == {
            (m["table_name"],) for m in manifest}


def test_cache_reuse_and_repair(project):
    plan, options = project
    plan = replace(plan, selected_sheets=plan.selected_sheets[:1])
    sid, first = register_workbook(plan, **options)
    with patch.object(wi, "open_workbook", side_effect=AssertionError):
        same, hit = register_workbook(plan, **options)
    assert same == sid and hit.cache_hit and len(hit.tables) == 1
    first.cache_path.write_bytes(b"invalid")
    same, repaired = register_workbook(plan, **options)
    assert same == sid and not repaired.cache_hit and repaired.total_rows == 3


def test_signature_and_normalization(project):
    plan, _ = project
    assert wi.workbook_table_names([" A", "A", "中文"]) == ("sheet_A", "sheet_A_2", "sheet_中文")
    assert wi.cache_signature(plan) == wi.cache_signature(replace(plan, selected_sheets=plan.selected_sheets[::-1]))
    assert wi.cache_signature(plan) != wi.cache_signature(replace(plan, selected_sheets=plan.selected_sheets[:1]))
    assert wi.cache_signature(plan) != wi.cache_signature(replace(plan, selected_sheets=(
        replace(plan.selected_sheets[0], header_row=3), plan.selected_sheets[1])))


@pytest.mark.parametrize("failure", ["second_sheet", "cancel", "metadata"])
def test_failure_boundaries(project, failure):
    plan, options = project
    completed = []
    def progress(**event):
        if event["phase"] == "sheet_complete":
            completed.append(event["sheet_index"])
    if failure == "second_sheet":
        plan = replace(plan, selected_sheets=(plan.selected_sheets[0], replace(plan.selected_sheets[1], header_row=1)))
    error = {"second_sheet": wi.WorkbookError, "cancel": wi.ImportCancelled,
             "metadata": sqlite3.IntegrityError}[failure]
    with pytest.raises(error):
        register_workbook(plan, 999 if failure == "metadata" else None,
                          cancel_check=lambda: failure == "cancel" and bool(completed),
                          progress_callback=progress, **options)
    caches = list(options["cache_dir"].iterdir())
    assert all(not p.name.startswith(".tmp_") for p in caches)
    assert len(caches) == int(failure == "metadata")
    assert completed[0] == 0
    with closing(sqlite3.connect(options["db_path"])) as db:
        for table in ("data_sources", "data_source_tables"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
    if failure == "metadata":
        assert not register_workbook(plan, **options)[1].cache_hit


def test_native_mixed_values(project, monkeypatch):
    plan, options = project
    sheet = wi.SelectedSheet(0, "明细", 1, "typed", analyze_header(["a","b","c","d"]).columns)
    plan = replace(plan, selected_sheets=(sheet,))
    def rows(self, index):
        yield ("a","b","c","d")
        yield (date(2020,1,1), 123, 2**63, 1)
        yield (None, "N/A", 0.5, 1.5)
    monkeypatch.setattr("src.workbook_parser.WorkbookReader.iter_rows", rows)
    _, result = register_workbook(plan, **options)
    with closing(sqlite3.connect(result.cache_path)) as db:
        assert db.execute("SELECT * FROM typed").fetchall() == [
            ("2020-01-01","123",str(2**63),1.0),(None,"N/A","0.5",1.5)]


def test_late_extra_column_preserves_previous_cache(project, monkeypatch):
    plan, options = project
    _, first = register_workbook(plan, **options)
    original = first.cache_path.read_bytes()
    def changed_rows(self, index):
        yield tuple(c.original_name for c in plan.selected_sheets[index].column_plan)
        yield (1,) if index == 0 else (2, "unexpected")
    monkeypatch.setattr("src.workbook_parser.WorkbookReader.iter_rows", changed_rows)
    with pytest.raises(wi.WorkbookError):
        wi.build_workbook_cache(plan, options["cache_dir"], batch_size=1)
    assert first.cache_path.read_bytes() == original
    assert list(options["cache_dir"].iterdir()) == [first.cache_path]


def test_stale_manifest_rebuilt(project):
    plan, options = project
    sid, _ = register_workbook(plan, **options)
    with closing(sqlite3.connect(options["db_path"])) as db, db:
        db.execute("UPDATE data_source_tables SET row_count=row_count+1")
    same, result = register_workbook(plan, **options)
    assert sid == same and not result.cache_hit
    assert result.total_rows == 4


def test_cancel_after_first_batch(project):
    plan, options = project
    stop = []
    def progress(**event):
        if event["phase"] == "batch_end":
            stop.append(True)
    with pytest.raises(wi.ImportCancelled):
        register_workbook(plan, progress_callback=progress, cancel_check=lambda: bool(stop), **options)
    assert list(options["cache_dir"].iterdir()) == []
    assert not chat_db.list_data_sources(options["db_path"])
