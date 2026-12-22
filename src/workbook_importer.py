"""Build a private workbook cache from explicitly selected sheets."""
from collections import Counter
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
import hashlib
from itertools import islice
import json
import math
import os
from pathlib import Path
import sqlite3
from time import perf_counter
from uuid import uuid4

from src.exceptions import WorkbookError
from src.query_engine import quote_identifier
from src.workbook_parser import ColumnPlan, analyze_header, open_workbook

DEFAULT_IMPORT_BATCH_SIZE = 5000
AFFINITY = {"boolean": "INTEGER", "integer": "INTEGER", "real": "REAL",
            "text": "TEXT", "unknown": "TEXT", "date": "TEXT", "datetime": "TEXT"}


class ImportCancelled(WorkbookError):
    """Caller requested cancellation before publication."""


@dataclass(frozen=True)
class SelectedSheet:
    sheet_index: int
    original_name: str
    header_row: int
    table_name: str
    column_plan: tuple[ColumnPlan, ...]
    sheet_kind: str = "unknown"


@dataclass(frozen=True)
class WorkbookImportPlan:
    source_path: Path
    file_hash: str
    selected_sheets: tuple[SelectedSheet, ...]


@dataclass
class SheetImportResult:
    sheet_index: int
    original_name: str
    table_name: str
    rows_read: int
    rows_written: int
    rows_skipped_empty: int
    column_count: int
    warnings: tuple
    elapsed_seconds: float
    profile: dict


@dataclass
class WorkbookImportResult:
    cache_path: Path
    file_hash: str
    tables: list[SheetImportResult]
    elapsed_seconds: float
    cache_hit: bool

    @property
    def total_rows(self):
        return sum(t.rows_written for t in self.tables)

    @property
    def warnings(self):
        return tuple(sorted({w for t in self.tables for w in t.warnings}))


def workbook_table_names(sheet_names):
    """Call with all workbook names in original order before selecting a subset."""
    return tuple("sheet_" + c.sql_name for c in analyze_header(sheet_names).columns)


def cache_signature(plan):
    sheets = sorted(plan.selected_sheets, key=lambda s: s.sheet_index)
    if not sheets or len({s.sheet_index for s in sheets}) != len(sheets):
        raise ValueError("Select distinct sheets")
    if len({s.table_name.casefold() for s in sheets}) != len(sheets):
        raise ValueError("Duplicate table names")
    for s in sheets:
        if s.sheet_index < 0 or s.header_row < 1 or not s.column_plan:
            raise ValueError("Invalid sheet or header selection")
        quote_identifier(s.table_name)
        if s.table_name.casefold().startswith("sqlite_"):
            raise ValueError("Reserved SQLite table")
        names = set()
        for i, c in enumerate(s.column_plan):
            quote_identifier(c.sql_name)
            if c.ordinal != i or c.sql_name.casefold() in names or c.logical_type not in AFFINITY:
                raise ValueError("Invalid column plan")
            names.add(c.sql_name.casefold())
    payload = [plan.file_hash, "normalization-1", "import-1", [asdict(s) for s in sheets]]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def check_cancel(callback):
    if callback and callback():
        raise ImportCancelled("Workbook import cancelled")


def _cell(value):
    if value is None or value == "":
        return "empty", None
    if isinstance(value, str):
        return "text", value
    if isinstance(value, bool):
        return "boolean", str(int(value))
    if isinstance(value, int):
        return "integer", str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return "text", repr(value)
        return "real", repr(value)
    if isinstance(value, datetime):
        return "datetime", value.isoformat()
    if isinstance(value, date):
        return "date", value.isoformat()
    if isinstance(value, (time, timedelta)):
        return "text", str(value)
    raise WorkbookError("Unsupported workbook cell type")


def _final_type(counts, large_int, outside_int64, hint):
    kinds = counts.keys() - {"empty"}
    if not kinds:
        return hint
    if outside_int64 or hint == "text":
        return "text"
    if kinds <= {"integer", "real"}:
        if "real" in kinds:
            return "text" if large_int else "real"
        return "integer"
    return next(iter(kinds)) if len(kinds) == 1 else "text"


def _import_sheet(db, book, sheet, batch_size, cancel, progress):
    start = perf_counter()
    cols = sheet.column_plan
    width = len(cols)
    names = [quote_identifier(c.sql_name) for c in cols]
    table = quote_identifier(sheet.table_name)
    counts = [Counter() for _ in cols]
    large = [False] * width
    overflow = [False] * width
    serial = [False] * width
    read = written = skipped = 0

    def report(phase):
        if progress:
            progress(phase=phase, sheet_index=sheet.sheet_index, sheet_name=sheet.original_name,
                     rows_processed=read, rows_written=written, estimated_total=None)
        check_cancel(cancel)

    if book.list_sheets()[sheet.sheet_index].original_name != sheet.original_name:
        raise WorkbookError("Workbook sheet does not match plan")
    report("sheet_start")
    db.execute("BEGIN")
    db.execute("CREATE TEMP TABLE staged (" + ", ".join(f"{n} TEXT" for n in names) + ")")
    insert = "INSERT INTO temp.staged VALUES (" + ",".join("?" for _ in cols) + ")"
    with closing(book.iter_rows(sheet.sheet_index)) as rows:
        header = next(islice(rows, sheet.header_row - 1, sheet.header_row), None)
        if header is None or any(v not in (None, "") for v in header[width:]):
            raise WorkbookError("Invalid workbook header")
        labels = ["" if v is None else str(v) for v in header[:width]]
        if labels + [""] * (width - len(labels)) != [c.original_name for c in cols]:
            raise WorkbookError("Header changed since selection")
        while True:
            report("batch_start")
            batch = []
            batch_read = 0
            for row in islice(rows, batch_size):
                read += 1
                batch_read += 1
                if any(v not in (None, "") for v in row[width:]):
                    raise WorkbookError("Data exceeds selected column plan")
                if not any(v not in (None, "") for v in row):
                    skipped += 1
                    continue
                converted = []
                for i in range(width):
                    value = row[i] if i < len(row) else None
                    kind, normalized = _cell(value)
                    counts[i][kind] += 1
                    if kind == "integer":
                        large[i] |= abs(value) > 2**53
                        overflow[i] |= not -2**63 <= value < 2**63
                    if kind == "real" and 20000 <= value <= 80000:
                        serial[i] = True
                    converted.append(normalized)
                batch.append(converted)
            db.executemany(insert, batch)
            written += len(batch)
            report("batch_end")
            if batch_read < batch_size:
                break
    types = [_final_type(c, big, over, col.logical_type)
             for c, big, over, col in zip(counts, large, overflow, cols)]
    ddl = ", ".join(f"{n} {AFFINITY[t]}" for n, t in zip(names, types))
    db.execute(f"CREATE TABLE main.{table} ({ddl})")
    db.execute(f"INSERT INTO main.{table} SELECT * FROM temp.staged")
    db.execute("DROP TABLE temp.staged")
    if db.execute(f"SELECT COUNT(*) FROM main.{table}").fetchone()[0] != written:
        raise WorkbookError("Imported row count mismatch")
    db.commit()
    warnings = set()
    for i, counter in enumerate(counts):
        if len(counter.keys() - {"empty"}) > 1:
            warnings.add("mixed_types")
        temporal = counter["date"] or counter["datetime"] or cols[i].logical_type in ("date", "datetime")
        if temporal and serial[i]:
            warnings.add("possible_excel_serial")
        if counter["empty"] or skipped:
            warnings.add("empty_cells_may_include_missing_formula_cache")
    report("sheet_complete")
    profile = dict(types=types, counts=[dict(c) for c in counts], rows_skipped_empty=skipped,
                   warnings=sorted(warnings))
    return SheetImportResult(sheet.sheet_index, sheet.original_name, sheet.table_name, read, written,
                             skipped, width, tuple(sorted(warnings)), perf_counter()-start, profile)


def valid_cache(path, sheets, results):
    if not path.is_file() or len(results) != len(sheets):
        return False
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                return False
            physical = set(db.execute("SELECT type,name FROM sqlite_master WHERE type IN ('table','view')"))
            if physical != {("table", s.table_name) for s in sheets}:
                return False
            for sheet, result in zip(sheets, results):
                table = quote_identifier(sheet.table_name)
                schema = [(r[1], r[2]) for r in db.execute(f"PRAGMA table_info({table})")]
                if schema != [(c.sql_name, AFFINITY[t]) for c,t in zip(sheet.column_plan, result.profile["types"])]:
                    return False
                if db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] != result.rows_written:
                    return False
            return True
    except (sqlite3.Error, KeyError, TypeError):
        return False


def build_workbook_cache(plan, directory, *, batch_size=DEFAULT_IMPORT_BATCH_SIZE,
                         cancel_check=None, progress_callback=None):
    start = perf_counter()
    if type(batch_size) is not int or batch_size <= 0:
        raise ValueError("Invalid batch size")
    final = Path(directory) / (cache_signature(plan) + ".db")
    final.parent.mkdir(parents=True, exist_ok=True)
    temp = final.with_name(".tmp_" + uuid4().hex + ".db")
    results = []
    sheets = sorted(plan.selected_sheets, key=lambda s: s.sheet_index)
    check_cancel(cancel_check)
    try:
        with closing(sqlite3.connect(temp)) as db, open_workbook(plan.source_path) as book:
            db.execute("PRAGMA temp_store=FILE")
            for sheet in sheets:
                results.append(_import_sheet(db, book, sheet, batch_size, cancel_check, progress_callback))
        if not valid_cache(temp, sheets, results):
            raise WorkbookError("Workbook cache validation failed")
        with temp.open("rb+") as file:
            os.fsync(file.fileno())
        check_cancel(cancel_check)
        if progress_callback:
            last = results[-1]
            progress_callback(phase="publish_cache", sheet_index=last.sheet_index,
                              sheet_name=last.original_name, rows_processed=last.rows_read,
                              rows_written=last.rows_written, estimated_total=None)
            check_cancel(cancel_check)
        os.replace(temp, final)
    finally:
        temp.unlink(missing_ok=True)
    return WorkbookImportResult(final, plan.file_hash, results, perf_counter()-start, False)
