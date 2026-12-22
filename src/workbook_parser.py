"""Read-only workbook preflight. Sheet indexes and preview offsets are zero-based."""
from abc import ABC, abstractmethod
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime
from itertools import islice
from pathlib import Path
import re
import unicodedata
from weakref import WeakSet
from xml.etree import ElementTree
from zipfile import ZipFile

from openpyxl import load_workbook
from python_calamine import CalamineWorkbook, PasswordError, SheetTypeEnum, SheetVisibleEnum

from src.exceptions import (
    WorkbookError, CorruptWorkbookError, EncryptedWorkbookError,
    SheetReadError, UnsupportedWorkbookError,
)

DEFAULT_PREVIEW_ROWS = 20
MAX_PREVIEW_ROWS = 100
MAX_PREVIEW_COLUMNS = 128
MAX_PREVIEW_CELL_CHARS = 256


@dataclass(frozen=True)
class SheetMetadata:
    sheet_index: int
    original_name: str
    visibility: str
    preview_available: bool = True
    row_count: int | None = None
    column_count: int | None = None
    declared_row_count: int | None = None
    declared_column_count: int | None = None
    sheet_kind: str = "unknown"
    header_row: int | None = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkbookMetadata:
    file_path: Path
    file_type: str
    file_size: int
    sheets: tuple[SheetMetadata, ...]

    @property
    def sheet_count(self):
        return len(self.sheets)


@dataclass(frozen=True)
class ColumnPlan:
    ordinal: int
    original_name: str
    sql_name: str
    display_name: str
    logical_type: str = "unknown"


@dataclass(frozen=True)
class HeaderAnalysis:
    column_count: int
    empty_count: int
    whitespace_only_count: int
    duplicate_count: int
    leading_trailing_whitespace_count: int
    special_character_count: int
    columns: tuple[ColumnPlan, ...]


@dataclass(frozen=True)
class SheetInspection:
    metadata: SheetMetadata
    header: HeaderAnalysis
    preview: tuple
    sample_profiles: tuple


def analyze_header(row):
    names = ["" if v is None else str(v) for v in row]
    used = set()
    suffixes = Counter()
    plans = []
    for i, original in enumerate(names):
        cleaned = "".join(c for c in original if not unicodedata.category(c).startswith("C"))
        display = cleaned.strip() or f"col_{i + 1:03d}"
        base = unicodedata.normalize("NFC", display)
        candidate = base
        key = base.casefold()
        while candidate.casefold() in used:
            suffixes[key] = max(2, suffixes[key] + 1)
            candidate = f"{base}_{suffixes[key]}"
        used.add(candidate.casefold())
        plans.append(ColumnPlan(i, original, candidate, display))
    labels = [s.strip().casefold() for s in names if s.strip()]
    return HeaderAnalysis(
        len(names), names.count(""), sum(s.isspace() for s in names),
        len(labels) - len(set(labels)), sum(s != s.strip() for s in names),
        sum(bool(re.search(r"[^\w\s]", s)) for s in names), tuple(plans),
    )


def _kind(value):
    if value is None or value == "":
        return "empty"
    return {str: "string", bool: "bool", int: "integer", float: "float",
            datetime: "datetime", date: "date"}.get(type(value), "other")


def profile_sample_rows(rows, width):
    """Bounded per-column observations; missing positions count as empty."""
    counts = [Counter() for _ in range(min(width, MAX_PREVIEW_COLUMNS))]
    for row in islice(rows, MAX_PREVIEW_ROWS):
        for i, count in enumerate(counts):
            count[_kind(row[i] if i < len(row) else None)] += 1
    return tuple({**{k + "_count": c[k] for k in (
        "string", "integer", "float", "date", "datetime", "bool", "empty", "other")},
        "mixed_type": len(c.keys() - {"empty"}) > 1} for c in counts)


def _poor_header(header):
    missing = header.empty_count + header.whitespace_only_count
    return not header.column_count or missing * 2 >= header.column_count


def suggest_sheet_kind(name, header, has_data):
    if not has_data:
        return "unknown"
    if _poor_header(header):
        if re.search(r"pivot|透视", name, re.I):
            return "pivot"
        if re.search(r"summary|汇总", name, re.I):
            return "summary"
    elif header.duplicate_count == header.empty_count == header.whitespace_only_count == 0:
        return "raw"
    return "unknown"


def _display_row(row):
    def display(value):
        if value is None:
            return ""
        if isinstance(value, (bytes, bytearray)):
            return "[binary]"
        if not isinstance(value, (str, int, float, date, bool)):
            return "[unsupported]"
        return str(value)[:MAX_PREVIEW_CELL_CHARS]

    return tuple(display(v) for v in row[:MAX_PREVIEW_COLUMNS])


def _preview_limit(number):
    if type(number) is not int or number < 0:
        raise ValueError("Preview length must be a nonnegative integer")
    return min(number, MAX_PREVIEW_ROWS)


class WorkbookReader(ABC):
    @abstractmethod
    def _load_sheet(self, meta):
        """Access just one worksheet."""

    @abstractmethod
    def _rows(self, sheet):
        """Yield native row values from A1."""

    @abstractmethod
    def _dimensions(self, sheet, sample, budget):
        """Return the last populated row and column, or unknown dimensions."""

    @abstractmethod
    def _warnings(self, sheet, sample, budget):
        """Collect format-specific inspection warnings."""

    def __init__(self, book, path, sheets):
        self._book = book
        self._streams = WeakSet()
        self.metadata = WorkbookMetadata(path, path.suffix.lower()[1:], path.stat().st_size,
                                         tuple(sheets))

    def __enter__(self):
        self.list_sheets()
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self._book is not None:
            for stream in list(self._streams):
                stream.close()
            self._book.close()
            self._book = None

    def list_sheets(self):
        if self._book is None:
            raise WorkbookError("Workbook is closed")
        return self.metadata.sheets

    def _metadata_at(self, index):
        sheets = self.list_sheets()
        if type(index) is not int or not 0 <= index < len(sheets):
            raise SheetReadError("Invalid sheet index")
        if not sheets[index].preview_available:
            raise SheetReadError("Not a worksheet")
        return sheets[index]

    @contextmanager
    def _reading(self, index):
        meta = self._metadata_at(index)
        try:
            sheet = self._load_sheet(meta)
            yield meta, sheet
        except Exception as exc:
            # Both backends can report format-specific native/parser exceptions.
            raise SheetReadError("Worksheet could not be read") from exc

    def iter_rows(self, sheet_index):
        """Native values in worksheet coordinates, including leading empty positions."""
        self._metadata_at(sheet_index)

        def stream():
            with self._reading(sheet_index) as (_, sheet):
                yield from self._rows(sheet)

        iterator = stream()
        self._streams.add(iterator)
        return iterator

    def preview_rows(self, sheet_index, start_row=0, max_rows=DEFAULT_PREVIEW_ROWS):
        if type(start_row) is not int or start_row < 0:
            raise ValueError("Invalid zero-based start row")
        limit = _preview_limit(max_rows)
        with closing(self.iter_rows(sheet_index)) as rows:
            if not limit:
                return ()
            return tuple(_display_row(row) for row in islice(rows, start_row, start_row + limit))

    def inspect_sheet(self, sheet_index, max_rows=DEFAULT_PREVIEW_ROWS, *, header_row=1):
        if type(header_row) is not int or header_row < 1:
            raise ValueError("Expected a one-based header row")
        limit = _preview_limit(max_rows)
        # One extra row distinguishes end-of-sheet from a bounded XLSX sample.
        budget = max(1, limit)
        with self._reading(sheet_index) as (meta, sheet):
            with closing(self._rows(sheet)) as rows:
                sample = list(islice(rows, header_row - 1, header_row + budget))
            height, width = self._dimensions(sheet, sample, budget)
            if header_row > 1 and self.metadata.file_type == "xlsx":
                height, width = None, None  # Earlier rows were skipped.
            warnings = self._warnings(sheet, sample, header_row + budget - 1)
        first = sample[0] if sample else ()
        observed_width = max((len(row) for row in sample), default=0)
        header_width = width if width is not None else observed_width
        header = analyze_header(tuple(first[:header_width]) + (None,) * max(0, header_width - len(first)))
        poor = _poor_header(header)
        if poor:
            warnings.append("poor_first_header")
        metadata = replace(meta, row_count=height, column_count=width,
                           sheet_kind=suggest_sheet_kind(meta.original_name, header, len(sample) > 1),
                           header_row=None if poor else header_row, warnings=tuple(warnings))
        return SheetInspection(metadata, header, tuple(_display_row(r) for r in sample[:limit]),
                               profile_sample_rows(sample[1:budget], header_width))

    def get_sheet_metadata(self, sheet_index):
        return self.inspect_sheet(sheet_index).metadata


class XlsxWorkbookReader(WorkbookReader):
    def __init__(self, book, path):
        sheets = []
        for index, name in enumerate(book.sheetnames):
            ws = book[name]
            readable = hasattr(ws, "iter_rows")
            sheets.append(SheetMetadata(index, name, ws.sheet_state, readable,
                                        declared_row_count=getattr(ws, "max_row", None),
                                        declared_column_count=getattr(ws, "max_column", None)))
        super().__init__(book, path, sheets)

    def _load_sheet(self, meta):
        ws = self._book[meta.original_name]
        ws.reset_dimensions()
        return ws

    def _rows(self, sheet):
        yield from sheet.iter_rows(min_row=1, min_col=1, values_only=True)

    def _dimensions(self, sheet, sample, budget):
        if len(sample) > budget:
            return None, None
        height = width = 0
        for index, row in enumerate(sample, 1):
            last = max((i for i, v in enumerate(row, 1) if v is not None and v != ""), default=0)
            if last:
                height, width = index, max(width, last)
        return height, width

    def _warnings(self, sheet, sample, budget):
        # data_only intentionally hides formula expressions. Inspect only the sampled
        # worksheet XML rows for a formula with an absent saved result.
        tag = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
        with sheet._get_source() as xml:
            for event, element in ElementTree.iterparse(xml, events=("start", "end")):
                if element.tag == tag + "row":
                    if int(element.get("r", "1")) > budget:
                        break
                    if event == "start":
                        continue
                    for cell in element.iterfind(tag + "c"):
                        if cell.find(tag + "f") is not None and not cell.findtext(tag + "v"):
                            return ["missing_formula_cache"]
                    element.clear()
        return []


class XlsbWorkbookReader(WorkbookReader):
    def __init__(self, book, path):
        def visibility(value):
            if value == SheetVisibleEnum.Visible:
                return "visible"
            if value == SheetVisibleEnum.Hidden:
                return "hidden"
            return "veryHidden" if value == SheetVisibleEnum.VeryHidden else "unknown"

        sheets = [SheetMetadata(i, item.name, visibility(item.visible),
                                item.typ == SheetTypeEnum.WorkSheet)
                  for i, item in enumerate(book.sheets_metadata)]
        super().__init__(book, path, sheets)

    def _load_sheet(self, meta):
        return self._book.get_sheet_by_name(meta.original_name)

    def _rows(self, sheet):
        # Calamine includes leading blank rows but omits leading blank columns.
        padding = (None,) * (sheet.start[1] if sheet.start else 0)
        for row in sheet.iter_rows():
            yield padding + tuple(row)

    def _dimensions(self, sheet, sample, budget):
        return (sheet.end[0] + 1, sheet.end[1] + 1) if sheet.end is not None else (0, 0)

    def _warnings(self, sheet, sample, budget):
        if any(_kind(v) == "empty" for row in sample[:budget] for v in row):
            return ["empty_cells_may_include_missing_formula_cache"]
        return []


def open_workbook(path):
    """Open workbook metadata only. Use as a context manager to release all streams."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in {".xlsx", ".xlsb"}:
        raise UnsupportedWorkbookError("Unsupported workbook extension")
    if not path.is_file():
        raise WorkbookError("Workbook file not found")
    book = None
    try:
        with ZipFile(path) as archive:
            part = "xl/workbook.xml" if suffix == ".xlsx" else "xl/workbook.bin"
            if archive.getinfo(part).flag_bits & 1:
                raise EncryptedWorkbookError("Encrypted workbook")
            with archive.open("[Content_Types].xml") as content_types:
                types = ElementTree.parse(content_types).getroot()
            target = next((e for e in types if e.get("PartName") == "/" + part), None)
            if target is None:
                target = next((e for e in types if e.get("Extension") == part.split(".")[-1]), None)
            expected = ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
                        if suffix == ".xlsx" else "application/vnd.ms-excel.sheet.binary.macroEnabled.main")
            if target is None or target.get("ContentType") != expected:
                raise CorruptWorkbookError("Workbook content type does not match extension")
        if suffix == ".xlsx":
            book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
            return XlsxWorkbookReader(book, path)
        book = CalamineWorkbook.from_path(str(path))
        return XlsbWorkbookReader(book, path)
    except WorkbookError:
        raise
    except PasswordError as exc:
        raise EncryptedWorkbookError("Encrypted workbook") from exc
    except Exception as exc:
        if book is not None:
            book.close()
        raise CorruptWorkbookError("Invalid or unreadable workbook package") from exc
