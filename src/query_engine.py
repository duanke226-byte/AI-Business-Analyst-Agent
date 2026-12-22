"""多数据源统一查询引擎。

职责：
- 建立内存 SQLite 连接，用只读 URI（mode=ro）ATTACH 多个授权数据库。
- 动态识别各数据库的表结构（表名、列名、列类型）。
- 用 ``set_authorizer`` + ``PRAGMA query_only=ON`` 实现多层只读与访问控制。
- 执行单条 SELECT / 只读 WITH-SELECT 查询，并限制返回行数。

安全边界（多层防护）：
1. 所有外部数据库以 ``mode=ro`` 只读 ATTACH。
2. 连接启用 ``PRAGMA query_only=ON``。
3. Authorizer 采用允许列表：只读授权表、安全内置函数、只读递归 CTE；
   拒绝 INSERT/UPDATE/DELETE、DDL、ATTACH/DETACH、PRAGMA、事务/SAVEPOINT、
   系统表（sqlite_master 等）、未授权数据库。
4. 单条语句由 sqlite3 执行接口强制（多语句会被 prepare 阶段拒绝）。
"""
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager
from functools import lru_cache
from tempfile import TemporaryDirectory
from pathlib import Path

from src.exceptions import DataSourceError, QueryExecutionError, QueryRejectedError
from src.query_semantics import business_category, business_date, business_month, confirmed_aliases

MAX_RESULT_ROWS = 1000

# 结果被截断时展示给用户的提示文案
TRUNCATION_NOTICE = "查询结果超过 1000 行，已截断。当前只展示或分析前 1000 行。"

# Value Hints 提取上限（控制发送给 LLM 的数据范围）
VALUE_HINT_MAX_SAMPLES = 200   # 每个字段最多抽样行数
VALUE_HINT_MAX_VALUES = 20     # 每个字段最多提供的不同值数量
VALUE_HINT_MAX_LEN = 80        # 单个值最大字符数

# 视为敏感、不提取值参考的字段关键词（小写匹配）
SENSITIVE_FIELD_KEYWORDS = (
    "email", "phone", "mobile", "address", "addr", "password", "passwd",
    "account", "card", "ssn", "social", "identity", "passport",
    "身份证", "邮箱", "电话", "手机", "地址", "密码", "账户", "证件",
)

# 允许的安全内置函数（允许列表，拒绝 load_extension 等危险函数）
SAFE_FUNCTIONS = {
    # 聚合
    "avg", "count", "group_concat", "max", "min", "sum", "total",
    # 字符串
    "length", "lower", "upper", "substr", "substring", "trim", "ltrim",
    "rtrim", "replace", "instr", "like", "glob", "coalesce", "ifnull",
    "nullif", "printf", "format", "round", "hex", "quote", "unicode", "char",
    # 数学
    "abs", "ceil", "ceiling", "floor", "trunc", "mod", "sqrt", "pow", "power",
    "exp", "ln", "log", "log10", "sign",
    # 日期时间
    "date", "time", "datetime", "julianday", "strftime", "unixepoch",
    # 类型
    "cast", "typeof",
    # 窗口
    "row_number", "rank", "dense_rank", "ntile", "lag", "lead",
    "first_value", "last_value", "nth_value",
    # 其它
    "iif", "if",
}


def _readonly_uri(db_path):
    """把文件路径转成只读 SQLite URI。"""
    return Path(db_path).resolve().as_uri() + "?mode=ro"


def quote_identifier(name):
    if not isinstance(name, str) or not name or chr(0) in name:
        raise ValueError("Invalid SQLite identifier")
    return '"' + name.replace('"', '""') + '"'


def _read_user_tables(db_path):
    """读取某数据库的用户表名（排除 sqlite_ 系统表）。"""
    conn = sqlite3.connect(_readonly_uri(db_path), uri=True)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT GLOB 'sqlite_*'"
        )
        return [row[0] for row in cur.fetchall()]
    finally:
        conn.close()


def _read_table_columns(db_path, table_name):
    """读取某数据库某表的列（name, type）列表。"""
    conn = sqlite3.connect(_readonly_uri(db_path), uri=True)
    try:
        cur = conn.cursor()
        cur.execute(f"PRAGMA table_info({quote_identifier(table_name)})")
        return [(row[1], row[2]) for row in cur.fetchall()]
    finally:
        conn.close()


def _resolve_db_path(source):
    """确定数据源用于查询的实际 SQLite 文件路径。"""
    source_type = source.get("source_type")
    if source_type == "sales_db":
        return source["file_path"]
    return source.get("cache_path") or source["file_path"]


def _authorized_table_names(source, db_path):
    physical = _read_user_tables(db_path)
    manifest = source.get("manifest", [])
    if manifest or source.get("source_type") in {"workbook", "xlsb"}:
        selected = [entry["table_name"] for entry in manifest]
    elif source.get("source_type") in {"csv", "xlsx"} and source.get("table_name"):
        selected = [source["table_name"]]
    else:
        return physical
    if not set(selected).issubset(physical):
        raise DataSourceError("Authorized table missing from source cache")
    return selected


def build_schema_info(sources):
    """读取各数据源的表结构，返回 schema_info 列表。

    每个元素含 alias、name、db_path、tables（{表名: [(列名, 类型), ...]}）。
    数据源文件不存在时抛 DataSourceError。
    """
    schema_info = []
    for i, source in enumerate(sources, start=1):
        db_path = _resolve_db_path(source)
        if not db_path or not Path(db_path).exists():
            raise DataSourceError(f"数据源「{source.get('name')}」的数据库文件不存在：{db_path}")
        tables = {}
        for table_name in _authorized_table_names(source, db_path):
            tables[table_name] = _read_table_columns(db_path, table_name)
        schema_info.append({
            "alias": f"source_{i}",
            "name": source.get("name", f"数据源{i}"),
            "db_path": db_path,
            "tables": tables,
            "original_names": {entry["table_name"]: entry["original_name"]
                               for entry in source.get("manifest", [])},
        })
    return schema_info


OVERVIEW_COLUMNS = ("文件名", "原始 Sheet", "SQL 表名", "行数", "列数", "全部字段和类型")


def source_metadata(sources, *, include_counts):
    """Read only the tables authorized by the current source descriptors."""
    tables = []
    for source, info in zip(sources, build_schema_info(sources)):
        manifest = {entry["table_name"]: entry for entry in source.get("manifest", ())}
        for table, columns in info["tables"].items():
            entry = manifest.get(table, {})
            path = Path(source["file_path"])
            row_count = entry.get("row_count")
            if include_counts and row_count is None:
                with closing(sqlite3.connect(_readonly_uri(info["db_path"]), uri=True)) as db:
                    row_count = db.execute(f"SELECT count(*) FROM {quote_identifier(table)}").fetchone()[0]
            tables.append({
                "filename": source.get("name") or path.name,
                "format": path.suffix.removeprefix(".").upper() or source.get("source_type") or "未声明",
                "sheet": entry.get("original_name", "—"),
                "sql_table": f"{info['alias']}.{table}",
                "row_count": row_count,
                "columns": columns,
                "original_columns": {c["sql_name"]: c["original_name"] for c in entry.get("columns", ())},
            })
    return tables


def source_overview(sources, *, display=False):
    """Exact import counts for immutable caches, direct read-only counts otherwise."""
    rows = []
    for source, info in zip(sources, build_schema_info(sources)):
        manifest = {entry["table_name"]: entry for entry in source.get("manifest", ())}
        with closing(sqlite3.connect(_readonly_uri(info["db_path"]), uri=True)) as db:
            for table, columns in info["tables"].items():
                entry = manifest.get(table, {})
                size = entry.get("row_count")
                if size is None:
                    size = db.execute(f"SELECT count(*) FROM {quote_identifier(table)}").fetchone()[0]
                original = entry.get("original_name", "—")
                qualified = f"{info['alias']}.{table}"
                fields = "、".join(f"{name} ({kind or '未声明'})" for name, kind in columns)
                if display:
                    rows.append((source.get("name") or Path(source["file_path"]).name,
                                 original, qualified, size, len(columns), fields))
                else:
                    rows.append((info["name"], qualified, original, len(columns), size, fields))
    return rows


def _is_sensitive_column(col_name):
    """判断字段是否属于个人敏感信息，敏感则不提取值参考。"""
    name = (col_name or "").lower()
    for kw in SENSITIVE_FIELD_KEYWORDS:
        if kw in name:
            return True
    # "name" 单独处理：排除姓名列，但保留 product_name / item_name 等
    if "name" in name:
        for safe in ("product", "item", "category", "region", "country", "city", "brand"):
            if safe in name:
                return False
        return True
    return False


def _is_hint_candidate(col_name, col_type):
    """判断字段是否适合提供值参考：只提取低基数文本分类字段。"""
    type_upper = (col_type or "").upper()
    if "TEXT" not in type_upper and "CHAR" not in type_upper and "VARCHAR" not in type_upper:
        return False  # 非文本类型（数值/日期等）不提取
    if _is_sensitive_column(col_name):
        return False
    return True


def _distinct_column_values(db_path, table_name, col_name, max_samples):
    """读取某字段最多 max_samples 条源样本，并在 Python 端去重（保持首次出现顺序）。

    注意：这是有上限的抽样（LIMIT 提前终止，不做完整 DISTINCT），去重在内存完成。
    """
    conn = sqlite3.connect(_readonly_uri(db_path), uri=True)
    try:
        cur = conn.cursor()
        quoted_table = quote_identifier(table_name)
        quoted_col = quote_identifier(col_name)
        cur.execute(
            f"SELECT {quoted_col} FROM {quoted_table} "
            f"WHERE {quoted_col} IS NOT NULL LIMIT ?", (max_samples,),
        )
        raw = [row[0] for row in cur.fetchall()]
    finally:
        conn.close()

    seen = set()
    unique_values = []
    for value in raw:
        if value is None:
            continue
        if value not in seen:
            seen.add(value)
            unique_values.append(value)
    return unique_values


def build_value_hints(schema_info,
                      max_samples=VALUE_HINT_MAX_SAMPLES,
                      max_values=VALUE_HINT_MAX_VALUES,
                      max_len=VALUE_HINT_MAX_LEN):
    """从授权数据源提取字段值参考，返回 {别名: {表名: {列名: [值, ...]}}}。

    对每个候选文本字段最多读取 VALUE_HINT_MAX_SAMPLES 条源记录（LIMIT 提前终止），
    在 Python 端去重后，仅当样本不同值数不超过 VALUE_HINT_MAX_VALUES 时提供。
    这是基于有限样本的低基数判断，不代表对完整数据集的准确基数统计。
    """
    hints = {}
    for info in schema_info:
        table_hints = {}
        for table_name, columns in info["tables"].items():
            col_hints = {}
            for col_name, col_type in columns:
                if not _is_hint_candidate(col_name, col_type):
                    continue
                values = _distinct_column_values(
                    info["db_path"], table_name, col_name, max_samples
                )
                if not values:
                    continue
                if len(values) > max_values:
                    continue  # 高基数字段，不提供完整列表
                cleaned = []
                for v in values:
                    if v is None:
                        continue
                    s = str(v)
                    if not s.strip():
                        continue
                    cleaned.append(s[:max_len])
                if not cleaned:
                    continue
                col_hints[col_name] = cleaned
            if col_hints:
                table_hints[table_name] = col_hints
        if table_hints:
            hints[info["alias"]] = table_hints
    return hints


def _make_authorizer(allowed_tables, unique_names, scalar_functions=()):
    """Use physical-name uniqueness when SQLite omits the database for COUNT(*)."""
    def authorizer(action, arg1, arg2, db_name, trigger):
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK

        if action == sqlite3.SQLITE_READ:
            # arg1 = 表名, arg2 = 列名, db_name = 数据库别名
            if (db_name, arg1) in allowed_tables:
                return sqlite3.SQLITE_OK
            if db_name is None and arg2 == "" and arg1 in unique_names:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        if action == sqlite3.SQLITE_FUNCTION:
            # 函数名在 arg2（arg1 为 None）
            if (arg2 or "").lower() in SAFE_FUNCTIONS or (arg2 or "").lower() in scalar_functions:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        if action == sqlite3.SQLITE_RECURSIVE:
            # 只读递归 CTE
            return sqlite3.SQLITE_OK

        # 其余一律拒绝：写、DDL、ATTACH、DETACH、PRAGMA、事务、SAVEPOINT 等
        return sqlite3.SQLITE_DENY

    return authorizer


class _QueryConnection(sqlite3.Connection):
    """Own any filtered attachments until the query connection closes."""
    scratch = None

    def close(self):
        try:
            super().close()
        finally:
            if self.scratch is not None:
                self.scratch.cleanup()
                self.scratch = None


def _attachment_path(conn, info, physical_counts):
    # SQLite does not always emit a READ event for every input to a JOIN.
    # Keep unselected relations outside the query connection altogether.
    path = info["db_path"]
    with closing(sqlite3.connect(_readonly_uri(path), uri=True)) as source:
        relations = {name for name, in source.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view') "
            "AND name NOT GLOB 'sqlite_*'"
        )}
        physical_counts.update(name.casefold() for name in relations)
        hidden = relations.difference(info["tables"])
        if not hidden:
            return path
        if conn.scratch is None:
            conn.scratch = TemporaryDirectory(prefix="workbook-query-")
        projection = Path(conn.scratch.name) / (info["alias"] + ".db")
        # Preserve table affinity, collation and indexes in the authorized copy.
        with closing(sqlite3.connect(projection)) as target:
            source.backup(target)
            objects = target.execute(
                "SELECT name, type FROM sqlite_master WHERE type IN ('view','table') "
                "ORDER BY type DESC"
            ).fetchall()
            with target:
                for name, kind in objects:
                    if name not in info["tables"] and not name.startswith("sqlite_"):
                        target.execute(f"DROP {kind.upper()} IF EXISTS {quote_identifier(name)}")
        return projection


def build_multi_source_connection(sources, *, value_semantics=False):
    """建立内存连接，只读 ATTACH 所有授权数据库，启用只读保护。

    返回 (conn, schema_info)。调用方负责 conn.close()。
    """
    schema_info = build_schema_info(sources)

    allowed_tables = set()
    for info in schema_info:
        for table_name in info["tables"]:
            allowed_tables.add((info["alias"], table_name))

    # 必须 uri=True，否则 ATTACH 的 filename 不会被当作 URI 解析（mode=ro 失效）
    conn = sqlite3.connect(":memory:", uri=True, factory=_QueryConnection)
    try:
        # 1. ATTACH 只读数据库（在 authorizer 启用前完成，alias 由程序生成）
        physical_counts = Counter()
        for info in schema_info:
            alias = quote_identifier(info["alias"])
            try:
                uri = _readonly_uri(_attachment_path(conn, info, physical_counts))
                conn.execute(f"ATTACH DATABASE ? AS {alias}", (uri,))
            except sqlite3.Error as exc:
                raise DataSourceError(f"数据源「{info['name']}」无法接入（ATTACH 失败）") from exc
        # 2. 启用只读保护
        conn.execute("PRAGMA query_only = ON")
        # 3. 设置 authorizer（此后禁止 ATTACH/DETACH/写/DDL/系统表/未授权库）
        unique_names = {name for _, name in allowed_tables if physical_counts[name.casefold()] == 1}
        scalar_functions = ()
        if value_semantics:
            aliases = confirmed_aliases(sources, schema_info)
            scalar_functions = ("business_date", "business_category", "business_month")
            conn.create_function("business_date", 1, lru_cache(maxsize=2048)(business_date), deterministic=True)
            month_key = lru_cache(maxsize=2048)(business_month)
            conn.create_function("business_month", 1, month_key, deterministic=True)
            conn.create_function("business_month", 2, lambda y, m: month_key(y, m) if m is not None else None,
                                 deterministic=True)
            conn.create_function("business_category", 1, business_category, deterministic=True)
            conn.create_function("business_category", 4,
                                 lambda value, schema, table, col: business_category(
                                     value, aliases.get((schema, table, col))), deterministic=True)
        conn.set_authorizer(_make_authorizer(allowed_tables, unique_names, scalar_functions))
    except Exception:
        conn.close()
        raise

    return conn, schema_info


@contextmanager
def read_query_cursor(conn, sql, parameters=()):
    """Apply the shared read-only checks to preparation and row fetching."""
    stripped = sql.strip().lstrip()
    upper = stripped.upper()
    if not (upper.startswith("SELECT") or upper.startswith("WITH")):
        raise QueryRejectedError("拒绝执行：只允许 SELECT 或只读 WITH 查询")

    try:
        with closing(conn.execute(sql, parameters)) as cursor:
            yield cursor
    except sqlite3.Error as exc:
        msg = str(exc).lower()
        if getattr(conn, "scratch", None) is not None and msg.startswith("no such table:"):
            raise QueryRejectedError("查询表未获授权或不存在") from exc
        if "not authorized" in msg or "prohibited" in msg or "one statement at a time" in msg:
            raise QueryRejectedError("查询被安全策略拒绝") from exc
        raise QueryExecutionError("SQL 执行失败") from exc


def _execute_read_query_internal(conn, sql, parameters=()):
    """Return bounded rows and column names in SELECT order, even for an empty result."""
    with read_query_cursor(conn, sql, parameters) as cursor:
        rows = cursor.fetchmany(MAX_RESULT_ROWS + 1)
        columns = [col[0] for col in (cursor.description or [])]

    truncated = len(rows) > MAX_RESULT_ROWS
    if truncated:
        rows = rows[:MAX_RESULT_ROWS]
    return rows, columns, truncated


def execute_read_query(conn, sql):
    """执行只读查询，返回 (rows, truncated)。兼容旧接口，忽略列名。"""
    rows, _columns, truncated = _execute_read_query_internal(conn, sql)
    return rows, truncated


def execute_read_query_with_columns(conn, sql, parameters=()):
    """执行只读查询，返回 (rows, columns, truncated)。

    columns 来自 cursor.description，顺序与 SELECT 一致；空结果也返回列名。
    """
    return _execute_read_query_internal(conn, sql, parameters)
