"""初始化或迁移 chat_history.db 的表结构。

幂等且数据无损：
- 表不存在时按最终 schema 创建。
- 表已存在但缺少外键/主键约束时，通过「建新表 → 复制数据 → 换名」迁移；
  迁移前会校验数据完整性，发现孤儿记录或重复关联时中止并报错，不强行迁移。

用法：
    python -m src.init_chat_db
"""
import sqlite3
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "chat_history.db"

# 最终 schema（conversations / data_sources 沿用原结构，不加 NOT NULL 以降低迁移风险）
CREATE_CONVERSATIONS = """
CREATE TABLE IF NOT EXISTS conversations (
    conversation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT,
    created_at TEXT,
    is_pinned INTEGER DEFAULT 0,
    is_archived INTEGER DEFAULT 0
)
"""

CREATE_DATA_SOURCES = """
CREATE TABLE IF NOT EXISTS data_sources (
    data_source_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    file_path TEXT,
    source_type TEXT,
    cache_path TEXT,
    table_name TEXT,
    file_hash TEXT,
    created_at TEXT
)
"""

# {table} 用于迁移时生成 messages_new 等临时表名
MESSAGES_DDL = """
CREATE TABLE {table} (
    message_id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL,
    role TEXT,
    content TEXT,
    sql TEXT,
    created_at TEXT,
    truncated INTEGER NOT NULL DEFAULT 0,
    chart_payload TEXT,
    FOREIGN KEY (conversation_id) REFERENCES conversations(conversation_id) ON DELETE CASCADE
)
"""

CONVERSATION_DATA_SOURCES_DDL = """
CREATE TABLE {table} (
    conversation_id INTEGER NOT NULL,
    data_source_id INTEGER NOT NULL,
    PRIMARY KEY (conversation_id, data_source_id),
    FOREIGN KEY (conversation_id) REFERENCES conversations(conversation_id) ON DELETE CASCADE,
    FOREIGN KEY (data_source_id) REFERENCES data_sources(data_source_id) ON DELETE CASCADE
)
"""

MANIFEST_DDL = """
CREATE TABLE IF NOT EXISTS data_source_tables (
    id INTEGER PRIMARY KEY,
    data_source_id INTEGER NOT NULL REFERENCES data_sources(data_source_id) ON DELETE CASCADE,
    sheet_index INTEGER NOT NULL CHECK(sheet_index >= 0),
    original_name TEXT NOT NULL,
    table_name TEXT NOT NULL COLLATE NOCASE,
    header_row INTEGER NOT NULL CHECK(header_row >= 1),
    row_count INTEGER NOT NULL CHECK(row_count >= 0),
    column_count INTEGER NOT NULL CHECK(column_count > 0),
    sheet_kind TEXT NOT NULL DEFAULT 'unknown',
    columns_json TEXT NOT NULL,
    type_profile_json TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(data_source_id, sheet_index),
    UNIQUE(data_source_id, table_name)
)
"""

INDEX_DDL = [
    "CREATE INDEX IF NOT EXISTS idx_messages_conversation_id ON messages(conversation_id)",
    "CREATE INDEX IF NOT EXISTS idx_conversations_created_at ON conversations(created_at)",
]


def _connect(db_path):
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _table_names(conn):
    return {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}


def _has_foreign_keys(conn, table):
    return bool(list(conn.execute(f"PRAGMA foreign_key_list({table})")))


def _has_primary_key(conn, table):
    return any(col[5] > 0 for col in conn.execute(f"PRAGMA table_info({table})"))


def _migrate_messages(conn):
    """为 messages 表补充外键 + conversation_id NOT NULL（数据无损）。"""
    orphan = conn.execute(
        "SELECT COUNT(*) FROM messages "
        "WHERE conversation_id IS NULL "
        "   OR conversation_id NOT IN (SELECT conversation_id FROM conversations)"
    ).fetchone()[0]
    if orphan:
        raise RuntimeError(
            f"messages 表存在 {orphan} 条孤儿消息（conversation_id 不存在），无法安全迁移"
        )

    conn.execute(MESSAGES_DDL.format(table="messages_new"))
    conn.execute(
        "INSERT INTO messages_new (message_id, conversation_id, role, content, sql, created_at) "
        "SELECT message_id, conversation_id, role, content, sql, created_at FROM messages"
    )
    conn.execute("DROP TABLE messages")
    conn.execute("ALTER TABLE messages_new RENAME TO messages")


def _migrate_conversation_data_sources(conn):
    """为 conversation_data_sources 补充复合主键 + 外键（数据无损）。"""
    dup = conn.execute(
        "SELECT COUNT(*) FROM ("
        "  SELECT conversation_id, data_source_id FROM conversation_data_sources "
        "  GROUP BY conversation_id, data_source_id HAVING COUNT(*) > 1"
        ")"
    ).fetchone()[0]
    if dup:
        raise RuntimeError(
            f"conversation_data_sources 表存在 {dup} 组重复关联，无法安全迁移"
        )

    orphan = conn.execute(
        "SELECT COUNT(*) FROM conversation_data_sources "
        "WHERE conversation_id NOT IN (SELECT conversation_id FROM conversations) "
        "   OR data_source_id NOT IN (SELECT data_source_id FROM data_sources)"
    ).fetchone()[0]
    if orphan:
        raise RuntimeError(
            f"conversation_data_sources 表存在 {orphan} 条孤儿关联，无法安全迁移"
        )

    conn.execute(CONVERSATION_DATA_SOURCES_DDL.format(table="conversation_data_sources_new"))
    conn.execute(
        "INSERT INTO conversation_data_sources_new (conversation_id, data_source_id) "
        "SELECT conversation_id, data_source_id FROM conversation_data_sources"
    )
    conn.execute("DROP TABLE conversation_data_sources")
    conn.execute("ALTER TABLE conversation_data_sources_new RENAME TO conversation_data_sources")


def _migrate_conversations(conn):
    """为 conversations 补充 is_pinned / is_archived 列（数据无损）。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(conversations)")}
    if "is_pinned" not in cols:
        conn.execute("ALTER TABLE conversations ADD COLUMN is_pinned INTEGER DEFAULT 0")
    if "is_archived" not in cols:
        conn.execute("ALTER TABLE conversations ADD COLUMN is_archived INTEGER DEFAULT 0")


def _migrate_data_sources(conn):
    """为 data_sources 补充 cache_path / table_name / file_hash 列（数据无损）。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(data_sources)")}
    for col in ("cache_path", "table_name", "file_hash"):
        if col not in cols:
            conn.execute(f"ALTER TABLE data_sources ADD COLUMN {col} TEXT")


def _migrate_messages_truncated(conn):
    """为 messages 补充 truncated 列（数据无损，默认 0）。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    if "truncated" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN truncated INTEGER NOT NULL DEFAULT 0")


def _migrate_messages_chart_payload(conn):
    """为 messages 补充 chart_payload 列（数据无损，默认 NULL）。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    if "chart_payload" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN chart_payload TEXT")


def init_db(db_path=None):
    """创建或迁移 chat_history.db 到最终 schema。

    参数 db_path：数据库文件路径；缺省用 data/chat_history.db。
    返回 None；结构不满足且无法安全迁移时抛 RuntimeError。
    """
    path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)

    conn = _connect(path)
    try:
        # 父表（幂等）先于迁移存在，避免外键引用悬空
        conn.execute(CREATE_CONVERSATIONS)
        conn.execute(CREATE_DATA_SOURCES)

        tables = _table_names(conn)

        # 用显式事务包裹多步建表/迁移，失败时整体回滚，避免中间状态
        conn.execute("BEGIN")
        try:
            _migrate_conversations(conn)
            _migrate_data_sources(conn)
            conn.execute(MANIFEST_DDL)
            conn.execute("""CREATE TABLE IF NOT EXISTS audit_records (
                audit_id TEXT PRIMARY KEY,
                conversation_id INTEGER NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
                timestamp TEXT NOT NULL,
                payload TEXT NOT NULL
            )""")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_conversation "
                         "ON audit_records(conversation_id, timestamp)")
            conn.execute("""CREATE TABLE IF NOT EXISTS agent_runs (
                run_id TEXT PRIMARY KEY,
                conversation_id INTEGER NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
                payload TEXT NOT NULL
            )""")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_runs_conversation "
                         "ON agent_runs(conversation_id)")
            conn.execute("""CREATE TABLE IF NOT EXISTS business_profiles (
                conversation_id INTEGER NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
                data_source_id INTEGER NOT NULL REFERENCES data_sources(data_source_id) ON DELETE CASCADE,
                table_name TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY(conversation_id, data_source_id, table_name)
            )""")
            conn.execute("""CREATE TABLE IF NOT EXISTS analysis_reports (
                run_id TEXT PRIMARY KEY REFERENCES agent_runs(run_id) ON DELETE CASCADE,
                payload TEXT NOT NULL
            )""")

            if "messages" not in tables:
                conn.execute(MESSAGES_DDL.format(table="messages"))
            elif not _has_foreign_keys(conn, "messages"):
                _migrate_messages(conn)
            _migrate_messages_truncated(conn)
            _migrate_messages_chart_payload(conn)

            if "conversation_data_sources" not in tables:
                conn.execute(CONVERSATION_DATA_SOURCES_DDL.format(table="conversation_data_sources"))
            elif not _has_primary_key(conn, "conversation_data_sources"):
                _migrate_conversation_data_sources(conn)

            for ddl in INDEX_DDL:
                conn.execute(ddl)

            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


if __name__ == "__main__":
    init_db()
    print("chat history database schema is up to date")
