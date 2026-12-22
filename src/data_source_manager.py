"""数据源文件的持久化与缓存管理。

职责：
- 保存上传的原始 CSV / Excel 文件到 data/uploads/。
- 首次导入时生成持久化 SQLite 缓存到 data/source_cache/（后续查询直接读缓存）。
- 计算文件 SHA256，用于识别重复文件。
- 幂等注册内置的 sales.db 数据源。

所有路径基于本文件位置解析，不依赖终端当前工作目录。
"""
import hashlib
import json
import os
import shutil
from dataclasses import asdict, replace
from time import perf_counter
import logging
import sqlite3
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from src.chat_db import (
    add_data_source,
    delete_data_source,
    link_conversation_data_source,
    list_data_sources,
    list_data_source_tables,
    publish_workbook_source,
)
from src.workbook_importer import (
    DEFAULT_IMPORT_BATCH_SIZE, SheetImportResult, WorkbookImportResult,
    build_workbook_cache, cache_signature, check_cancel, valid_cache,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
UPLOADS_DIR = PROJECT_ROOT / "data" / "uploads"
CACHE_DIR = PROJECT_ROOT / "data" / "source_cache"
SALES_DB_PATH = PROJECT_ROOT / "data" / "sales.db"

# 缓存中的统一表名（不使用原始文件名，避免 SQL 注入与表名冲突）
CACHE_TABLE_NAME = "uploaded_data"
CSV_CHUNK_SIZE = 50000


def _detect_type(original_name):
    ext = Path(original_name).suffix.lower()
    if ext == ".csv":
        return "csv"
    if ext == ".xlsx":
        return "xlsx"
    raise ValueError(f"不支持的文件类型：{ext}（仅支持 .csv 和 .xlsx）")


def save_uploaded_file(uploaded_bytes, original_name, uploads_dir=None):
    """把上传的原始文件写入 uploads 目录，用 UUID 唯一命名，返回保存路径（Path）。"""
    uploads_dir = Path(uploads_dir) if uploads_dir else UPLOADS_DIR
    uploads_dir.mkdir(parents=True, exist_ok=True)

    ext = Path(original_name).suffix.lower()
    unique_name = f"{uuid.uuid4().hex}{ext}"
    dest = uploads_dir / unique_name
    dest.write_bytes(uploaded_bytes)
    return dest


def sha256_of_file(path):
    """计算文件 SHA256，返回十六进制字符串。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def _import_csv_chunked(csv_path, conn):
    """分块读取 CSV 并逐批写入 SQLite，避免一次性把大文件载入内存。"""
    imported = False
    for chunk in pd.read_csv(csv_path, chunksize=CSV_CHUNK_SIZE):
        chunk.to_sql(
            CACHE_TABLE_NAME,
            conn,
            if_exists="replace" if not imported else "append",
            index=False,
        )
        imported = True
    if not imported:
        # 空文件或仅表头：仍要创建表结构
        pd.read_csv(csv_path).to_sql(
            CACHE_TABLE_NAME, conn, if_exists="replace", index=False
        )


def build_cache(source_file_path, source_type, cache_dir=None):
    """把 CSV / Excel 导入为独立 SQLite 缓存。

    返回 (cache_path, table_name, row_count, columns)。失败时清理缓存文件。
    """
    cache_dir = Path(cache_dir) if cache_dir else CACHE_DIR
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"{uuid.uuid4().hex}.db"

    conn = sqlite3.connect(str(cache_path))
    try:
        if source_type == "csv":
            _import_csv_chunked(str(source_file_path), conn)
        elif source_type == "xlsx":
            df = pd.read_excel(str(source_file_path))
            df.to_sql(CACHE_TABLE_NAME, conn, if_exists="replace", index=False)
        else:
            raise ValueError(f"不支持的数据源类型：{source_type}")

        cur = conn.cursor()
        row_count = cur.execute(
            f"SELECT COUNT(*) FROM {CACHE_TABLE_NAME}"
        ).fetchone()[0]
        columns = [row[1] for row in cur.execute(f"PRAGMA table_info({CACHE_TABLE_NAME})")]
        conn.commit()
    except Exception:
        cache_path.unlink(missing_ok=True)
        raise
    finally:
        conn.close()

    return cache_path, CACHE_TABLE_NAME, row_count, columns


def create_data_source_from_upload(uploaded_bytes, original_name,
                                   uploads_dir=None, cache_dir=None):
    """处理上传文件：保存原始文件 + 构建缓存，返回元信息 dict。

    失败时清理已保存的原始文件，避免留下半成品。
    """
    source_type = _detect_type(original_name)
    file_path = save_uploaded_file(uploaded_bytes, original_name, uploads_dir)

    try:
        file_hash = sha256_of_file(file_path)
        cache_path, table_name, row_count, columns = build_cache(
            file_path, source_type, cache_dir
        )
    except Exception:
        file_path.unlink(missing_ok=True)
        raise

    return {
        "name": original_name,
        "file_path": str(file_path),
        "source_type": source_type,
        "cache_path": str(cache_path),
        "table_name": table_name,
        "file_hash": file_hash,
        "row_count": row_count,
        "columns": columns,
    }


def register_uploaded_data_source(uploaded_bytes, original_name, conversation_id,
                                  db_path=None, uploads_dir=None, cache_dir=None):
    """完整处理上传：保存文件 + 建缓存 + 登记元信息 + 关联会话。

    返回 (data_source_id, meta)。失败时补偿清理本次新建的文件、缓存和元信息，
    且不覆盖最初的失败异常。
    """
    meta = None
    data_source_id = None
    try:
        meta = create_data_source_from_upload(
            uploaded_bytes, original_name, uploads_dir, cache_dir
        )
        data_source_id = add_data_source(
            name=meta["name"],
            file_path=meta["file_path"],
            source_type=meta["source_type"],
            cache_path=meta["cache_path"],
            table_name=meta["table_name"],
            file_hash=meta["file_hash"],
            db_path=db_path,
        )
        link_conversation_data_source(conversation_id, data_source_id, db_path=db_path)
        return data_source_id, meta
    except Exception:
        # 补偿清理：只清理本次新建的资源，清理失败不覆盖最初异常
        try:
            if data_source_id is not None:
                delete_data_source(data_source_id, db_path=db_path)
        except Exception:
            logging.warning("清理孤儿数据源元信息失败", exc_info=True)
        try:
            if meta:
                Path(meta["file_path"]).unlink(missing_ok=True)
                if meta.get("cache_path"):
                    Path(meta["cache_path"]).unlink(missing_ok=True)
        except Exception:
            logging.warning("清理上传文件/缓存失败", exc_info=True)
        raise


def register_sales_db_source(db_path=None, sales_db_path=None):
    """幂等注册 sales.db 为内置数据源，返回其 data_source_id。

    重复调用不会创建重复记录。不会把该数据源自动关联到任何会话。
    """
    sales_db_path = Path(sales_db_path) if sales_db_path else SALES_DB_PATH

    for source in list_data_sources(db_path):
        if source.get("source_type") == "sales_db":
            return source["data_source_id"]

    return add_data_source(
        name="sales.db（内置业务库）",
        file_path=str(sales_db_path),
        source_type="sales_db",
        cache_path=None,
        table_name=None,
        file_hash=None,
        db_path=db_path,
    )


def _cached_workbook_tables(plan, path, db_path):
    if not path.is_file():
        return None
    sheets = sorted(plan.selected_sheets, key=lambda s: s.sheet_index)
    for source in list_data_sources(db_path):
        if (source["source_type"], source["file_hash"], source["cache_path"]) != (
                "workbook", plan.file_hash, str(path)):
            continue
        entries = list_data_source_tables(source["data_source_id"], db_path)
        if len(entries) != len(sheets):
            return None
        results = []
        for s, entry in zip(sheets, entries):
            if any(entry[k] != getattr(s, k) for k in
                   ("sheet_index", "table_name", "header_row", "original_name", "sheet_kind")):
                return None
            if entry["columns"] != [asdict(c) for c in s.column_plan]:
                return None
            try:
                profile = json.loads(entry["type_profile_json"])
                skipped = profile["rows_skipped_empty"]
                written = entry["row_count"]
                if len(profile["types"]) != len(s.column_plan) or len(profile["counts"]) != len(s.column_plan):
                    return None
                if any(sum(counts.values()) != written for counts in profile["counts"]):
                    return None
                results.append(SheetImportResult(s.sheet_index, s.original_name, s.table_name,
                    written + skipped, written, skipped, len(s.column_plan), tuple(profile["warnings"]), 0, profile))
            except (TypeError, ValueError, KeyError, AttributeError):
                return None
        return results if valid_cache(path, sheets, results) else None
    return None


def stage_workbook_upload(upload):
    """Return a session-owned scratch directory, private path and content digest."""
    suffix = Path(upload.name).suffix.lower()
    if suffix not in {".xlsx", ".xlsb"}:
        raise ValueError("Unsupported workbook")
    directory = TemporaryDirectory(prefix="workbook-upload-")
    path = Path(directory.name) / ("upload" + suffix)
    digest = hashlib.sha256()
    try:
        upload.seek(0)
        with path.open("xb") as out:
            while chunk := upload.read(1024 * 1024):
                digest.update(chunk)
                out.write(chunk)
        return directory, path, digest.hexdigest()
    except BaseException:
        directory.cleanup()
        raise


def register_workbook(plan, conversation_id=None, *, display_name=None, db_path=None, uploads_dir=None,
                      cache_dir=None, batch_size=DEFAULT_IMPORT_BATCH_SIZE,
                      cancel_check=None, progress_callback=None):
    """Archive the verified source, publish its selected sheets, then register metadata."""
    start = perf_counter()
    cache = Path(cache_dir or CACHE_DIR).resolve() / (cache_signature(plan) + ".db")
    source = Path(plan.source_path)
    check_cancel(cancel_check)
    digest = sha256_of_file(source)
    if digest != plan.file_hash:
        raise ValueError("Workbook content hash mismatch")
    uploads = Path(uploads_dir or UPLOADS_DIR).resolve()
    uploads.mkdir(parents=True, exist_ok=True)
    saved = uploads / (digest + source.suffix.lower())
    if not saved.exists() or sha256_of_file(saved) != digest:
        temporary = uploads / (".tmp_" + uuid.uuid4().hex)
        try:
            shutil.copyfile(source, temporary)
            if sha256_of_file(temporary) != digest:
                raise ValueError("Workbook changed while saving")
            os.replace(temporary, saved)
        finally:
            temporary.unlink(missing_ok=True)
    tables = _cached_workbook_tables(plan, cache, db_path)
    check_cancel(cancel_check)
    if tables is None:
        result = build_workbook_cache(replace(plan, source_path=saved), cache.parent, batch_size=batch_size,
                                      cancel_check=cancel_check, progress_callback=progress_callback)
    else:
        result = WorkbookImportResult(cache, digest, tables, 0, True)
    entries = []
    for sheet, imported in zip(sorted(plan.selected_sheets, key=lambda s: s.sheet_index), result.tables):
        entry = dict(sheet_index=sheet.sheet_index, original_name=sheet.original_name,
                     table_name=sheet.table_name, header_row=sheet.header_row, row_count=imported.rows_written,
                     column_count=imported.column_count, sheet_kind=sheet.sheet_kind,
                     columns=[asdict(c) for c in sheet.column_plan])
        entries.append((entry, imported.profile))
    sid = publish_workbook_source(display_name or source.name, saved, cache, digest, entries, conversation_id, db_path)
    result.elapsed_seconds = perf_counter() - start
    return sid, result
