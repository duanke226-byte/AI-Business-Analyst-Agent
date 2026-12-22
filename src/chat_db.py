"""聊天历史数据库的持久化层。

提供会话、消息、数据源的读写函数。

约定：
- 默认操作 data/chat_history.db，也可通过 db_path 参数传入临时数据库路径（用于测试）。
- 所有 SQL 使用参数化查询，避免 SQL 注入。
- 每个连接启用 ``PRAGMA foreign_keys = ON``，确保级联删除与关联校验生效。
- 连接在函数返回前始终关闭（含异常路径）。
"""
import json
import logging
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from src.analysis_report import build_report

# 项目根目录（本文件位于 src/ 下，上级即项目根），不依赖终端当前工作目录。
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "chat_history.db"


def _resolve_path(db_path):
    """把传入的 db_path（str/Path/None）归一为 Path。"""
    return Path(db_path) if db_path is not None else DEFAULT_DB_PATH


def _connect(db_path=None):
    """建立连接，启用外键约束，返回带列名的 Row。"""
    conn = sqlite3.connect(str(_resolve_path(db_path)))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.row_factory = sqlite3.Row
    return conn


def _rows_to_dicts(rows):
    """把 sqlite3.Row 序列转为 dict 列表。"""
    return [dict(row) for row in rows]


def save_audit_record(conversation_id, record, db_path=None):
    payload = record.to_dict()
    scope = record.analysis_scope
    with closing(_connect(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        linked = {row[0] for row in conn.execute(
            "SELECT data_source_id FROM conversation_data_sources WHERE conversation_id=?",
            (conversation_id,))}
        if not {scope["source_id"], scope["comparison_source"]} <= linked:
            raise ValueError("Audit source no longer linked to conversation")
        conn.execute("INSERT INTO audit_records VALUES (?,?,?,?)",
                     (record.audit_result.audit_id, conversation_id, record.timestamp,
                      json.dumps(payload, ensure_ascii=False, allow_nan=False)))


def list_audit_records(conversation_id, db_path=None):
    with closing(_connect(db_path)) as conn:
        rows = conn.execute("SELECT payload FROM audit_records WHERE conversation_id=? "
                            "ORDER BY timestamp DESC", (conversation_id,))
        return [json.loads(row[0]) for row in rows]


def save_agent_run(record, db_path=None):
    payload = json.dumps(record.to_dict(), ensure_ascii=False, allow_nan=False)
    with closing(_connect(db_path)) as conn, conn:
        updated = conn.execute(
            "INSERT INTO agent_runs(run_id, conversation_id, payload) VALUES (?,?,?) "
            "ON CONFLICT(run_id) DO UPDATE SET payload=excluded.payload "
            "WHERE agent_runs.conversation_id=excluded.conversation_id",
            (record.run_id, record.conversation_id, payload))
        if updated.rowcount != 1:
            raise ValueError("Run belongs to another conversation")


def list_agent_runs(conversation_id, db_path=None):
    with closing(_connect(db_path)) as conn:
        rows = conn.execute("SELECT payload FROM agent_runs WHERE conversation_id=? "
                            "ORDER BY rowid DESC", (conversation_id,))
        return [json.loads(row[0]) for row in rows]


def list_analysis_reports(conversation_id, db_path=None):
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT report.run_id, report.payload FROM analysis_reports report "
            "JOIN agent_runs run USING (run_id) WHERE run.conversation_id=?",
            (conversation_id,))
        return {row["run_id"]: json.loads(row["payload"]) for row in rows}


def create_analysis_report(conversation_id, run_id, db_path=None):
    """Persist one immutable snapshot per run using only this conversation's saved evidence."""
    with closing(_connect(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT run.payload AS evidence, report.payload AS report "
            "FROM agent_runs run LEFT JOIN analysis_reports report USING (run_id) "
            "WHERE run.conversation_id=? AND run.run_id=?", (conversation_id, run_id)).fetchone()
        if row is None:
            raise ValueError("当前会话没有这次分析的记录。")
        if row["report"]:
            return json.loads(row["report"])
        report = build_report(json.loads(row["evidence"]))
        payload = json.dumps(report, ensure_ascii=False, allow_nan=False)
        conn.execute("INSERT INTO analysis_reports(run_id, payload) VALUES (?,?)", (run_id, payload))
        return json.loads(payload)


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------

def create_conversation(title, db_path=None):
    """创建会话，返回新会话的 conversation_id（int）。"""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO conversations (title, created_at, is_pinned, is_archived) "
            "VALUES (?, ?, 0, 0)",
            (title, datetime.now().isoformat()),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def get_conversation(conversation_id, db_path=None):
    """读取指定会话，返回 dict；不存在时返回 None。"""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT conversation_id, title, created_at, is_pinned, is_archived "
            "FROM conversations WHERE conversation_id = ?",
            (conversation_id,),
        )
        row = cur.fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def list_conversations(db_path=None, archived=False):
    """返回会话列表（list[dict]）。

    archived=False：返回未归档会话，置顶在前，其余按 created_at 倒序。
    archived=True：返回归档会话，按 created_at 倒序。
    """
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT conversation_id, title, created_at, is_pinned, is_archived "
            "FROM conversations WHERE is_archived = ? "
            "ORDER BY is_pinned DESC, created_at DESC, conversation_id DESC",
            (1 if archived else 0,),
        )
        return _rows_to_dicts(cur.fetchall())
    finally:
        conn.close()


def delete_conversation(conversation_id, db_path=None):
    """删除指定会话；消息与数据源关联由外键级联删除。返回是否删除了记录（bool）。"""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM conversations WHERE conversation_id = ?",
            (conversation_id,),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def update_conversation_title(conversation_id, title, db_path=None):
    """更新会话标题，返回是否更新了记录（bool）。

    会话不存在时返回 False。
    """
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "UPDATE conversations SET title = ? WHERE conversation_id = ?",
            (title, conversation_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def set_conversation_pinned(conversation_id, pinned, db_path=None):
    """设置会话置顶状态（pinned 为真值置顶，否则取消），返回是否更新（bool）。"""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "UPDATE conversations SET is_pinned = ? WHERE conversation_id = ?",
            (1 if pinned else 0, conversation_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def set_conversation_archived(conversation_id, archived, db_path=None):
    """设置会话归档状态（archived 为真值归档，否则恢复），返回是否更新（bool）。"""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "UPDATE conversations SET is_archived = ? WHERE conversation_id = ?",
            (1 if archived else 0, conversation_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 消息
# ---------------------------------------------------------------------------

def save_message(conversation_id, role, content, sql=None, truncated=False,
                 chart_payload=None, db_path=None):
    """保存一条消息，返回新消息的 message_id（int）。

    truncated 表示查询结果是否被截断（写入时转为 0/1）。
    chart_payload 为 dict 时序列化为 JSON 字符串（ensure_ascii=False），None 存 SQL NULL。
    若 conversation_id 不存在，因外键约束抛 sqlite3.IntegrityError。
    """
    with closing(_connect(db_path)) as conn, conn:
        return _insert_message(conn, conversation_id, role, content, sql, truncated, chart_payload)


def _insert_message(conn, conversation_id, role, content, sql, truncated, payload):
    serialized = json.dumps(payload, ensure_ascii=False) if payload is not None else None
    result = conn.execute(
        "INSERT INTO messages (conversation_id, role, content, sql, created_at, "
        "truncated, chart_payload) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (conversation_id, role, content, sql, datetime.now().isoformat(), int(bool(truncated)), serialized),
    )
    return result.lastrowid


def answer_pending_message(conversation_id, pending_id, build_response, db_path=None):
    """Execute a local read-only response once for the active pending message."""
    with closing(_connect(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("SELECT message_id, chart_payload FROM messages "
                            "WHERE conversation_id=? AND role='assistant' AND message_id>=? "
                            "ORDER BY message_id DESC", (conversation_id, pending_id))
        for row in rows:
            payload = _parse_chart_payload(row["chart_payload"]) or {}
            if payload.get("task_closed") or payload.get("task_pending"):
                if row["message_id"] != pending_id or not payload.get("task_pending"):
                    return None
                response = build_response()
                _insert_message(conn, conversation_id, "assistant", *response)
                return response
        return None


def _parse_chart_payload(raw):
    """把 chart_payload 的 JSON 字符串解析为 dict；None/空/损坏时安全降级为 None。"""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        logging.warning("chart_payload 解析失败，降级为 None", exc_info=True)
        return None
    return data if isinstance(data, dict) else None


def get_messages(conversation_id, db_path=None):
    """按 message_id 升序返回指定会话的全部消息（list[dict]）。

    每个 dict 含 message_id、conversation_id、role、content、sql、created_at、
    truncated（bool）、chart_payload（dict 或 None）。
    """
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT message_id, conversation_id, role, content, sql, created_at, "
            "truncated, chart_payload "
            "FROM messages WHERE conversation_id = ? ORDER BY message_id ASC",
            (conversation_id,),
        )
        messages = _rows_to_dicts(cur.fetchall())
    finally:
        conn.close()
    for message in messages:
        message["truncated"] = bool(message["truncated"])
        message["chart_payload"] = _parse_chart_payload(message.get("chart_payload"))
    return messages


# ---------------------------------------------------------------------------
# 数据源
# ---------------------------------------------------------------------------

def add_data_source(name, file_path, source_type=None, cache_path=None,
                    table_name=None, file_hash=None, db_path=None):
    """新增数据源元信息，返回新数据源的 data_source_id（int）。"""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO data_sources (name, file_path, source_type, cache_path, "
            "table_name, file_hash, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name, file_path, source_type, cache_path, table_name, file_hash,
             datetime.now().isoformat()),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def delete_data_source(data_source_id, db_path=None):
    """删除未被任何会话关联的数据源，返回是否删除了记录（bool）。

    若数据源仍被会话关联，返回 False 且不删除，避免误删共享数据源。
    """
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        link_count = cur.execute(
            "SELECT COUNT(*) FROM conversation_data_sources WHERE data_source_id = ?",
            (data_source_id,),
        ).fetchone()[0]
        if link_count > 0:
            return False
        cur.execute("DELETE FROM data_sources WHERE data_source_id = ?", (data_source_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def get_data_source(data_source_id, db_path=None):
    """读取指定数据源，返回 dict；不存在时返回 None。"""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT data_source_id, name, file_path, source_type, cache_path, "
            "table_name, file_hash, created_at "
            "FROM data_sources WHERE data_source_id = ?",
            (data_source_id,),
        )
        row = cur.fetchone()
        return _source_descriptor(conn, row) if row is not None else None
    finally:
        conn.close()


def list_data_sources(db_path=None):
    """返回所有数据源（list[dict]），按 data_source_id 升序。"""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT data_source_id, name, file_path, source_type, cache_path, "
            "table_name, file_hash, created_at "
            "FROM data_sources ORDER BY data_source_id ASC"
        )
        return [_source_descriptor(conn, row) for row in cur.fetchall()]
    finally:
        conn.close()


def save_business_profile(conversation_id, source_id, table, profile, db_path=None, *, merge=False):
    with closing(_connect(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM conversation_data_sources WHERE conversation_id=? "
                            "AND data_source_id=?", (conversation_id, source_id)).fetchone():
            raise ValueError("Data source is not linked to this conversation")
        prior = conn.execute("SELECT payload FROM business_profiles WHERE conversation_id=? "
                             "AND data_source_id=? AND table_name=?", (conversation_id, source_id, table)).fetchone()
        before = json.loads(prior[0]) if prior else {}
        if merge:
            profile = {**profile}
            if ("product_scope_revision" in profile
                    and before.get("product_scope_revision") != profile["product_scope_revision"]):
                for key in ("product_mappings", "product_periods", "product_amounts", "product_format"):
                    before.pop(key, None)
            for key in ("amounts", "product_mappings", "product_periods", "product_amounts"):
                if key in profile:
                    profile[key] = {**before.get(key, {}), **profile[key]}
        profile = {**before, **profile}
        conn.execute("INSERT INTO business_profiles VALUES (?,?,?,?) "
                     "ON CONFLICT(conversation_id,data_source_id,table_name) "
                     "DO UPDATE SET payload=excluded.payload",
                     (conversation_id, source_id, table, json.dumps(profile, ensure_ascii=False, allow_nan=False)))


def update_data_source_cache(data_source_id, cache_path=None, table_name=None,
                             file_hash=None, db_path=None):
    """更新数据源的缓存信息，返回是否更新了记录（bool）。"""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "UPDATE data_sources SET cache_path = ?, table_name = ?, file_hash = ? "
            "WHERE data_source_id = ?",
            (cache_path, table_name, file_hash, data_source_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def link_conversation_data_source(conversation_id, data_source_id, db_path=None):
    """将数据源关联到会话。

    重复关联（复合主键冲突）或外键不存在时抛 sqlite3.IntegrityError。
    """
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO conversation_data_sources (conversation_id, data_source_id) "
            "VALUES (?, ?)",
            (conversation_id, data_source_id),
        )
        conn.commit()
    finally:
        conn.close()


def unlink_conversation_data_source(conversation_id, data_source_id, db_path=None):
    """解除会话与数据源的关联，返回是否删除了记录（bool）。

    只删除关联关系，不删除数据源元信息或原始文件。
    """
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM conversation_data_sources "
            "WHERE conversation_id = ? AND data_source_id = ?",
            (conversation_id, data_source_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def get_conversation_data_sources(conversation_id, db_path=None):
    """返回指定会话关联的数据源列表（list[dict]），按 data_source_id 升序。"""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT ds.data_source_id, ds.name, ds.file_path, ds.source_type, "
            "ds.cache_path, ds.table_name, ds.file_hash, ds.created_at "
            "FROM conversation_data_sources cds "
            "JOIN data_sources ds ON cds.data_source_id = ds.data_source_id "
            "WHERE cds.conversation_id = ? "
            "ORDER BY ds.data_source_id ASC",
            (conversation_id,),
        )
        sources = [_source_descriptor(conn, row) for row in cur.fetchall()]
        try:
            profiles = conn.execute("SELECT data_source_id,table_name,payload FROM business_profiles "
                                    "WHERE conversation_id=?", (conversation_id,)).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table: business_profiles" not in str(exc):
                raise
            profiles = ()
        by_id = {s["data_source_id"]: s for s in sources}
        for profile in profiles:
            if profile["data_source_id"] in by_id:
                by_id[profile["data_source_id"]].setdefault("business_profiles", {})[
                    profile["table_name"]] = json.loads(profile["payload"])
        return sources
    finally:
        conn.close()

_LOGICAL_TYPES = {"text", "integer", "real", "date", "datetime", "boolean", "unknown"}
_COLUMN_KEYS = {"ordinal", "original_name", "sql_name", "display_name", "logical_type"}


def _validate_columns(columns, count):
    if not isinstance(columns, list) or len(columns) != count:
        raise ValueError("Column mapping length must match column_count")
    names = set()
    for index, column in enumerate(columns):
        if not isinstance(column, dict) or column.keys() != _COLUMN_KEYS:
            raise ValueError("Invalid column mapping fields")
        if type(column["ordinal"]) is not int or column["ordinal"] != index:
            raise ValueError("Column ordinals must start at zero and be contiguous")
        if not all(isinstance(column[k], str) for k in _COLUMN_KEYS - {"ordinal"}):
            raise ValueError("Column labels and logical type must be strings")
        name = column["sql_name"].casefold()
        if not name or "\x00" in name or name in names or column["logical_type"] not in _LOGICAL_TYPES:
            raise ValueError("Invalid SQL column name or logical type")
        names.add(name)


def _insert_manifest_table(conn, source_id, *, sheet_index, original_name, table_name,
                           header_row, row_count, column_count, columns, sheet_kind="unknown"):
    """Sheet index is zero-based, header row is the one-based Excel row number."""
    for value, minimum in ((sheet_index, 0), (header_row, 1), (row_count, 0), (column_count, 1)):
        if type(value) is not int or value < minimum:
            raise ValueError("Invalid manifest index or count")
    if not table_name or "\x00" in table_name or table_name.lower().startswith("sqlite_"):
        raise ValueError("Invalid manifest table name")
    _validate_columns(columns, column_count)
    return conn.execute(
        "INSERT INTO data_source_tables "
        "(data_source_id, sheet_index, original_name, table_name, header_row, row_count, "
        "column_count, sheet_kind, columns_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (source_id, sheet_index, original_name, table_name, header_row, row_count,
         column_count, sheet_kind, json.dumps(columns, ensure_ascii=False)),
    ).lastrowid


def add_data_source_table(data_source_id, *, db_path=None, **table):
    with closing(_connect(db_path)) as conn, conn:
        return _insert_manifest_table(conn, data_source_id, **table)


def replace_data_source_tables(data_source_id, tables, db_path=None):
    """Publish the entire replacement in one transaction, including validation."""
    with closing(_connect(db_path)) as conn, conn:
        conn.execute("DELETE FROM data_source_tables WHERE data_source_id=?", (data_source_id,))
        for table in tables:
            _insert_manifest_table(conn, data_source_id, **table)


def delete_data_source_tables(data_source_id, db_path=None):
    replace_data_source_tables(data_source_id, (), db_path)


def _manifest_columns(entry):
    try:
        columns = json.loads(entry.pop("columns_json"))
        _validate_columns(columns, entry["column_count"])
        return columns
    except (ValueError, TypeError, RecursionError):
        logging.warning("Invalid column metadata for manifest entry %s", entry["id"])
        return []


def list_data_source_tables(data_source_id, db_path=None):
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT * FROM data_source_tables WHERE data_source_id=? ORDER BY sheet_index",
            (data_source_id,),
        )
        result = []
        for row in rows:
            entry = dict(row)
            entry["columns"] = _manifest_columns(entry)
            result.append(entry)
        return result


def _source_descriptor(conn, row):
    source = dict(row)
    try:
        rows = conn.execute(
            "SELECT id, table_name, original_name, row_count, column_count, columns_json FROM data_source_tables "
            "WHERE data_source_id=? ORDER BY sheet_index", (source["data_source_id"],),
        )
    except sqlite3.OperationalError as exc:
        # Read-only V1.2 installations can open existing sources before migration.
        if str(exc) != "no such table: data_source_tables":
            raise
        rows = ()
    source["manifest"] = _rows_to_dicts(rows)
    for table in source["manifest"]:
        table["columns"] = _manifest_columns(table)
    return source


def publish_workbook_source(name, path, cache, digest, tables, conversation_id, db_path=None):
    """Publish or repair one complete manifest and its session link atomically."""
    with closing(_connect(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT data_source_id FROM data_sources WHERE source_type='workbook' "
            "AND cache_path=? AND file_hash=? ORDER BY data_source_id LIMIT 1",
            (str(cache), digest),
        ).fetchone()
        if row:
            sid = row[0]
            conn.execute("UPDATE data_sources SET file_path=? WHERE data_source_id=?", (str(path), sid))
            conn.execute("DELETE FROM data_source_tables WHERE data_source_id=?", (sid,))
        else:
            sid = conn.execute(
                "INSERT INTO data_sources(name,file_path,source_type,cache_path,file_hash,created_at) "
                "VALUES (?,?,'workbook',?,?,?)", (name, str(path), str(cache), digest, datetime.now().isoformat())
            ).lastrowid
        for entry, profile in tables:
            mid = _insert_manifest_table(conn, sid, **entry)
            conn.execute("UPDATE data_source_tables SET type_profile_json=? WHERE id=?",
                         (json.dumps(profile), mid))
        if conversation_id is not None:
            conn.execute("INSERT OR IGNORE INTO conversation_data_sources VALUES (?,?)",
                         (conversation_id, sid))
        return sid
