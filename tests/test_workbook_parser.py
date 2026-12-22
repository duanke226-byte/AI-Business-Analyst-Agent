"""Synthetic fixtures only. Binary reader tests exercise the native adapter boundary."""
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
from openpyxl import Workbook
from python_calamine import SheetTypeEnum, SheetVisibleEnum

from src import workbook_parser as wp
from src.exceptions import (CorruptWorkbookError, SheetReadError,
                            UnsupportedWorkbookError, WorkbookError)


@pytest.fixture
def xlsx(tmp_path):
    path = tmp_path / "sample.xlsx"
    book = Workbook()
    ws = book.active
    ws.title = "明细"
    ws.append(["日期", "flag", "category", None, "category"])
    ws.append([datetime(2020, 1, 1), True, "x", "=1+2", "x"])
    ws.append([42000.5, False, "y"])
    hidden = book.create_sheet("隐藏")
    hidden.sheet_state = "hidden"
    book.save(path)
    book.close()
    return path


def test_xlsx_preflight_and_inspect(xlsx):
    original = xlsx.read_bytes()
    with wp.open_workbook(xlsx) as reader:
        a, b = reader.list_sheets()
        assert reader.metadata.sheet_count == 2
        assert (a.sheet_index, a.original_name, a.row_count) == (0, "明细", None)
        assert b.visibility == "hidden"
        result = reader.inspect_sheet(0)
        assert (result.metadata.row_count, result.metadata.column_count) == (3, 5)
        assert result.metadata.header_row == 1
        assert result.header.duplicate_count == result.header.empty_count == 1
        assert "missing_formula_cache" in result.metadata.warnings
        profile = result.sample_profiles[0]
        assert profile["mixed_type"] and profile["datetime_count"] == profile["float_count"] == 1
        assert result.sample_profiles[1]["bool_count"] == 2
        assert result.preview[1][3] == ""
        assert reader.preview_rows(0, 1, 1) == result.preview[1:2]
        empty = reader.inspect_sheet(1)
        assert (empty.metadata.row_count, empty.metadata.column_count) == (0, 0)
        assert empty.metadata.header_row is None
    assert xlsx.read_bytes() == original


def test_close_and_invalid_indexes(xlsx):
    with wp.open_workbook(xlsx) as reader:
        stream = reader.iter_rows(0)
        next(stream)
        for index in (-1, 2, True):
            with pytest.raises(SheetReadError):
                reader.get_sheet_metadata(index)
    assert list(stream) == []
    reader.close()
    with pytest.raises(WorkbookError):
        reader.list_sheets()


def test_xlsx_limits_and_unknown_dimensions(tmp_path):
    path = tmp_path / "wide.xlsx"
    book = Workbook()
    ws = book.active
    ws.append(["x" * 400] * 140)
    for _ in range(120):
        ws.append(["y"])
    book.save(path)
    with wp.open_workbook(path) as reader:
        rows = reader.preview_rows(0, max_rows=500)
        assert len(rows) == wp.MAX_PREVIEW_ROWS
        assert len(rows[0]) == wp.MAX_PREVIEW_COLUMNS
        assert len(rows[0][0]) == wp.MAX_PREVIEW_CELL_CHARS
        assert reader.get_sheet_metadata(0).row_count is None
        assert reader.preview_rows(0, max_rows=0) == ()
        with pytest.raises(ValueError):
            reader.preview_rows(0, start_row=-1)


def test_bad_dimension_and_cached_formula(xlsx, tmp_path):
    path = tmp_path / "edited.xlsx"
    with ZipFile(xlsx) as src, ZipFile(path, "w") as dest:
        for part in src.namelist():
            data = src.read(part)
            if part == "xl/worksheets/sheet1.xml":
                tree = ElementTree.fromstring(data)
                tree.find("{*}dimension").set("ref", "A1:A1")
                tree.find(".//{*}c[@r='D2']/{*}v").text = "3"
                data = ElementTree.tostring(tree)
            dest.writestr(part, data)
    with wp.open_workbook(path) as reader:
        info = reader.inspect_sheet(0)
        assert info.metadata.declared_row_count == 1
        assert (info.metadata.row_count, info.metadata.column_count) == (3, 5)
        assert info.preview[1][3] == "3"
        assert "missing_formula_cache" not in info.metadata.warnings


def test_header_normalization():
    labels = [None, "  ", " 销售 ", "销售", "销售_2", "SELECT", "a'b", 'a"b',
              "x\u200by", "xy"]
    analysis = wp.analyze_header(labels)
    assert analysis == wp.analyze_header(labels)
    assert analysis.empty_count == analysis.whitespace_only_count == analysis.duplicate_count == 1
    assert analysis.leading_trailing_whitespace_count == 2
    assert [c.sql_name for c in analysis.columns] == [
        "col_001", "col_002", "销售", "销售_2", "销售_2_2", "SELECT", "a'b", 'a"b', "xy", "xy_2"]
    assert analysis.columns[2].original_name == " 销售 "
    assert all(c.ordinal == i and c.logical_type == "unknown" for i, c in enumerate(analysis.columns))


def test_type_observations():
    values = [None, "", True, 1, 45000.0, "date", date.today(), datetime.now(), b"binary"]
    profile, = wp.profile_sample_rows(((v,) for v in values), 1)
    assert profile["empty_count"] == 2 and profile["mixed_type"]
    assert all(profile[k + "_count"] == 1 for k in
               ("bool", "integer", "float", "string", "date", "datetime", "other"))
    assert wp._display_row((b"private", object())) == ("[binary]", "[unsupported]")


@pytest.fixture
def binary(tmp_path):
    path = tmp_path / "synthetic.xlsb"
    with ZipFile(path, "w") as z:
        z.writestr("xl/workbook.bin", b"stub")
        z.writestr("[Content_Types].xml", '<Types><Default Extension="bin" '
                   'ContentType="application/vnd.ms-excel.sheet.binary.macroEnabled.main"/></Types>')
    book = MagicMock()
    book.sheets_metadata = [SimpleNamespace(name=name, typ=SheetTypeEnum.WorkSheet,
                                            visible=SheetVisibleEnum.Visible)
                            for name in ("small_sheet", "huge_sheet")]
    sheet = book.get_sheet_by_name.return_value
    sheet.start, sheet.end = (0, 0), (3, 2)
    sheet.iter_rows.side_effect = lambda: iter([
        ["a", "", ""], [date(2020, 1, 1), True, 1], [42000.0, False, 2], ["date", None, 3]])
    with patch.object(wp, "CalamineWorkbook") as factory:
        factory.from_path.return_value = book
        yield path, book


def test_binary_directory_never_materializes_sheets(binary):
    path, book = binary
    with wp.open_workbook(path) as reader:
        assert [s.original_name for s in reader.list_sheets()] == ["small_sheet", "huge_sheet"]
        assert book.method_calls == []
    reader.close()
    book.close.assert_called_once_with()


def test_binary_inspection_and_iteration(binary):
    path, book = binary
    with wp.open_workbook(path) as reader:
        result = reader.inspect_sheet(1)
        book.get_sheet_by_name.assert_called_once_with("huge_sheet")
        assert result.metadata.row_count == 4 and result.metadata.column_count == 3
        assert result.metadata.header_row is None
        assert "poor_first_header" in result.metadata.warnings
        assert result.sample_profiles[0]["mixed_type"]
        native = list(reader.iter_rows(1))
        assert type(native[1][0]) is date and type(native[2][0]) is float
        assert reader.preview_rows(0, 2, 1) == (("42000.0", "False", "2"),)
        book.get_sheet_by_name.return_value.to_python.assert_not_called()


def test_binary_read_failure(binary):
    path, book = binary
    book.get_sheet_by_name.side_effect = RuntimeError("broken")
    with wp.open_workbook(path) as reader, pytest.raises(SheetReadError):
        reader.preview_rows(1)


@pytest.mark.parametrize("extension", [".xlsx", ".xlsb"])
def test_corrupt(tmp_path, extension):
    path = tmp_path / ("corrupt" + extension)
    path.write_bytes(b"broken")
    with pytest.raises(CorruptWorkbookError):
        wp.open_workbook(path)


def test_unsupported_missing_and_mismatch(xlsx):
    with pytest.raises(UnsupportedWorkbookError):
        wp.open_workbook(xlsx.with_suffix(".csv"))
    with pytest.raises(WorkbookError):
        wp.open_workbook(xlsx.with_name("missing.xlsx"))
    mismatch = xlsx.with_suffix(".xlsb")
    mismatch.write_bytes(xlsx.read_bytes())
    with pytest.raises(CorruptWorkbookError):
        wp.open_workbook(mismatch)


@pytest.mark.parametrize(("name", "expected"), [("区域透视表", "pivot"), ("汇总", "summary"),
                                                ("random", "unknown")])
def test_kind_is_advisory(name, expected):
    assert wp.suggest_sheet_kind(name, wp.analyze_header(["x", None, None]), True) == expected
