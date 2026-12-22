"""query_engine 多数据源统一查询与 SQL 安全的自动化测试。

全部使用 tmp_path 临时数据库，不触碰正式 sales.db、chat_history.db 或缓存。
"""
import sqlite3

import pytest

from src.exceptions import QueryRejectedError
from src.query_engine import (
    build_multi_source_connection,
    build_schema_info,
    build_value_hints,
    execute_read_query,
    execute_read_query_with_columns,
)


def _make_sqlite_db(path, table_name, columns, rows):
    """创建临时 SQLite 数据库，建表并插入数据。"""
    conn = sqlite3.connect(str(path))
    cols_ddl = ", ".join(f"{c} {t}" for c, t in columns)
    conn.execute(f"CREATE TABLE {table_name} ({cols_ddl})")
    placeholders = ", ".join("?" for _ in columns)
    conn.executemany(f"INSERT INTO {table_name} VALUES ({placeholders})", rows)
    conn.commit()
    conn.close()


def _source(data_source_id, name, source_type, db_path, table_name="uploaded_data"):
    """构造数据源元信息 dict。"""
    return {
        "data_source_id": data_source_id,
        "name": name,
        "source_type": source_type,
        "file_path": str(db_path),
        "cache_path": None if source_type == "sales_db" else str(db_path),
        "table_name": None if source_type == "sales_db" else table_name,
    }


def _two_sources(tmp_path):
    """创建两个数据源：source_1(products) + source_2(uploaded_data)。"""
    db1 = tmp_path / "db1.db"
    db2 = tmp_path / "db2.db"
    _make_sqlite_db(
        db1, "products",
        [("product_id", "INTEGER"), ("product_name", "TEXT"),
         ("category", "TEXT"), ("price", "REAL")],
        [(1, "Laptop", "Electronics", 1200.0), (2, "Phone", "Electronics", 800.0)],
    )
    _make_sqlite_db(
        db2, "uploaded_data",
        [("product", "TEXT"), ("region", "TEXT"), ("sales", "INTEGER")],
        [("Laptop", "North", 100), ("Phone", "South", 50)],
    )
    s1 = _source(1, "sales.db", "sales_db", db1)
    s2 = _source(2, "test_sales.csv", "csv", db2)
    return [s1, s2], db1, db2


# ---------------------------------------------------------------------------
# 多数据源查询
# ---------------------------------------------------------------------------

def test_attach_two_readonly_databases(tmp_path):
    sources, db1, db2 = _two_sources(tmp_path)
    conn, schema_info = build_multi_source_connection(sources)
    try:
        aliases = {info["alias"] for info in schema_info}
        assert aliases == {"source_1", "source_2"}
    finally:
        conn.close()


def test_cross_database_join(tmp_path):
    sources, db1, db2 = _two_sources(tmp_path)
    conn, schema_info = build_multi_source_connection(sources)
    try:
        sql = (
            "SELECT source_1.products.product_name, source_2.uploaded_data.sales "
            "FROM source_1.products "
            "JOIN source_2.uploaded_data "
            "ON source_1.products.product_name = source_2.uploaded_data.product "
            "ORDER BY source_1.products.product_name"
        )
        results, truncated = execute_read_query(conn, sql)
        assert not truncated
        assert results == [("Laptop", 100), ("Phone", 50)]
    finally:
        conn.close()


def test_same_table_name_distinguished(tmp_path):
    db1 = tmp_path / "db1.db"
    db2 = tmp_path / "db2.db"
    _make_sqlite_db(db1, "uploaded_data", [("val", "INTEGER")], [(1,), (2,)])
    _make_sqlite_db(db2, "uploaded_data", [("val", "INTEGER")], [(100,), (200,)])
    s1 = _source(1, "a.csv", "csv", db1)
    s2 = _source(2, "b.csv", "csv", db2)
    conn, _ = build_multi_source_connection([s1, s2])
    try:
        r1, _ = execute_read_query(conn, "SELECT source_1.uploaded_data.val FROM source_1.uploaded_data")
        r2, _ = execute_read_query(conn, "SELECT source_2.uploaded_data.val FROM source_2.uploaded_data")
        assert r1 == [(1,), (2,)]
        assert r2 == [(100,), (200,)]
    finally:
        conn.close()


def test_single_source_still_works(tmp_path):
    sources, db1, db2 = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection([sources[0]])
    try:
        results, _ = execute_read_query(conn, "SELECT COUNT(*) FROM source_1.products")
        assert results == [(2,)]
    finally:
        conn.close()


def test_group_by_and_with_query(tmp_path):
    sources, db1, db2 = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection(sources)
    try:
        results, _ = execute_read_query(
            conn,
            "SELECT source_1.products.category, COUNT(*) AS n "
            "FROM source_1.products GROUP BY source_1.products.category",
        )
        assert results == [("Electronics", 2)]

        results, _ = execute_read_query(
            conn,
            "WITH top AS (SELECT * FROM source_2.uploaded_data WHERE sales > 60) "
            "SELECT product FROM top",
        )
        assert results == [("Laptop",)]
    finally:
        conn.close()


def test_recursive_cte_allowed(tmp_path):
    db1 = tmp_path / "nums.db"
    _make_sqlite_db(db1, "nums", [("n", "INTEGER")], [(1,)])
    s1 = _source(1, "nums", "csv", db1, "nums")
    conn, _ = build_multi_source_connection([s1])
    try:
        results, _ = execute_read_query(
            conn,
            "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM cnt WHERE x<3) "
            "SELECT x FROM cnt",
        )
        assert results == [(1,), (2,), (3,)]
    finally:
        conn.close()


def test_source_isolation_by_session(tmp_path):
    sources, db1, db2 = _two_sources(tmp_path)
    # 只授权 source_1（模拟只关联一个数据源的会话）
    conn, _ = build_multi_source_connection([sources[0]])
    try:
        results, _ = execute_read_query(conn, "SELECT * FROM source_1.products")
        assert len(results) == 2
        # source_2 未 ATTACH，无法访问
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("SELECT * FROM source_2.uploaded_data")
    finally:
        conn.close()


def test_database_unchanged_after_query(tmp_path):
    sources, db1, db2 = _two_sources(tmp_path)
    before1 = db1.read_bytes()
    before2 = db2.read_bytes()
    conn, _ = build_multi_source_connection(sources)
    try:
        execute_read_query(conn, "SELECT * FROM source_1.products")
        execute_read_query(conn, "SELECT * FROM source_2.uploaded_data")
    finally:
        conn.close()
    assert db1.read_bytes() == before1
    assert db2.read_bytes() == before2


# ---------------------------------------------------------------------------
# SQL 安全
# ---------------------------------------------------------------------------

def test_reject_insert(tmp_path):
    sources, _, _ = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection(sources)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("INSERT INTO source_1.products VALUES (99, 'x', 'y', 1)")
        # execute_read_query 的预检也应拒绝
        with pytest.raises(QueryRejectedError):
            execute_read_query(conn, "INSERT INTO source_1.products VALUES (99, 'x', 'y', 1)")
    finally:
        conn.close()


def test_reject_update_delete(tmp_path):
    sources, _, _ = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection(sources)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("UPDATE source_1.products SET price = 0")
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("DELETE FROM source_2.uploaded_data")
    finally:
        conn.close()


def test_reject_ddl(tmp_path):
    sources, _, _ = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection(sources)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("DROP TABLE source_1.products")
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("CREATE TABLE source_1.evil (x INTEGER)")
    finally:
        conn.close()


def test_reject_pragma_attach_detach(tmp_path):
    sources, _, _ = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection(sources)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("PRAGMA table_info(source_1.products)")
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("ATTACH DATABASE 'x.db' AS evil")
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("DETACH DATABASE source_1")
    finally:
        conn.close()


def test_reject_multiple_statements(tmp_path):
    sources, _, _ = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection(sources)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("SELECT 1; SELECT 2")
    finally:
        conn.close()


def test_reject_system_tables(tmp_path):
    sources, _, _ = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection(sources)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("SELECT * FROM sqlite_master")
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("SELECT * FROM source_1.sqlite_master")
    finally:
        conn.close()


def test_reject_unattached_database(tmp_path):
    sources, _, _ = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection(sources)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("SELECT * FROM source_99.products")
    finally:
        conn.close()


def test_execute_read_query_truncates(tmp_path):
    db = tmp_path / "big.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE uploaded_data (val INTEGER)")
    conn.executemany("INSERT INTO uploaded_data VALUES (?)", [(i,) for i in range(1500)])
    conn.commit()
    conn.close()

    s1 = _source(1, "big", "csv", db)
    conn2, _ = build_multi_source_connection([s1])
    try:
        rows, truncated = execute_read_query(conn2, "SELECT * FROM source_1.uploaded_data")
        assert truncated is True
        assert len(rows) == 1000  # 最多返回 1000 行
    finally:
        conn2.close()


def test_execute_read_query_not_truncated(tmp_path):
    db = tmp_path / "small.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE uploaded_data (val INTEGER)")
    conn.executemany("INSERT INTO uploaded_data VALUES (?)", [(i,) for i in range(100)])
    conn.commit()
    conn.close()

    s1 = _source(1, "small", "csv", db)
    conn2, _ = build_multi_source_connection([s1])
    try:
        rows, truncated = execute_read_query(conn2, "SELECT * FROM source_1.uploaded_data")
        assert truncated is False
        assert len(rows) == 100
    finally:
        conn2.close()


def test_build_schema_info_reads_columns_and_types(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE products (id INTEGER, name TEXT, price REAL)")
    conn.commit()
    conn.close()

    s1 = _source(1, "products", "csv", db, "products")
    info = build_schema_info([s1])

    assert info[0]["alias"] == "source_1"
    assert "products" in info[0]["tables"]
    assert info[0]["tables"]["products"] == [("id", "INTEGER"), ("name", "TEXT"), ("price", "REAL")]


def test_reject_load_extension(tmp_path):
    sources, _, _ = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection(sources)
    try:
        with pytest.raises(QueryRejectedError):
            execute_read_query(conn, "SELECT load_extension('x')")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Value Hints
# ---------------------------------------------------------------------------

def test_build_value_hints_extracts_values(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE uploaded_data (product TEXT, region TEXT, sales INTEGER)")
    conn.executemany("INSERT INTO uploaded_data VALUES (?, ?, ?)", [
        ("Laptop", "Japan", 100), ("Phone", "USA", 50), ("Laptop", "China", 30),
    ])
    conn.commit()
    conn.close()

    s1 = _source(1, "test_sales.csv", "csv", db)
    hints = build_value_hints(build_schema_info([s1]))

    assert "region" in hints["source_1"]["uploaded_data"]
    assert set(hints["source_1"]["uploaded_data"]["region"]) == {"Japan", "USA", "China"}
    assert "product" in hints["source_1"]["uploaded_data"]
    # 数值列不提取
    assert "sales" not in hints["source_1"]["uploaded_data"]


def test_build_value_hints_skips_high_cardinality(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE t (id TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)", [(f"v{i}",) for i in range(50)])
    conn.commit()
    conn.close()

    s1 = _source(1, "f.csv", "csv", db, "t")
    hints = build_value_hints(build_schema_info([s1]))
    assert hints == {}  # 50 个不同值 > 20，跳过


def test_build_value_hints_skips_sensitive(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE t (email TEXT, product TEXT)")
    conn.executemany("INSERT INTO t VALUES (?, ?)", [("a@x.com", "Laptop")])
    conn.commit()
    conn.close()

    s1 = _source(1, "f.csv", "csv", db, "t")
    hints = build_value_hints(build_schema_info([s1]))
    assert "email" not in hints["source_1"]["t"]  # 敏感字段跳过
    assert "product" in hints["source_1"]["t"]


def test_build_value_hints_handles_nulls(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE t (region TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)", [("Japan",), (None,), ("",)])
    conn.commit()
    conn.close()

    s1 = _source(1, "f.csv", "csv", db, "t")
    hints = build_value_hints(build_schema_info([s1]))
    assert hints["source_1"]["t"]["region"] == ["Japan"]  # 空值被过滤


def test_build_value_hints_limits_samples(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE t (region TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)", [(f"r{i % 3}",) for i in range(500)])
    conn.commit()
    conn.close()

    s1 = _source(1, "f.csv", "csv", db, "t")
    hints = build_value_hints(build_schema_info([s1]))
    # 500 行但只抽 200 行样本，3 个不同值全部出现
    assert set(hints["source_1"]["t"]["region"]) == {"r0", "r1", "r2"}


def test_build_value_hints_only_authorized_sources(tmp_path):
    db1 = tmp_path / "a.db"
    db2 = tmp_path / "b.db"
    conn = sqlite3.connect(str(db1))
    conn.execute("CREATE TABLE uploaded_data (region TEXT)")
    conn.execute("INSERT INTO uploaded_data VALUES ('Japan')")
    conn.commit()
    conn.close()
    conn = sqlite3.connect(str(db2))
    conn.execute("CREATE TABLE uploaded_data (region TEXT)")
    conn.execute("INSERT INTO uploaded_data VALUES ('USA')")
    conn.commit()
    conn.close()

    s1 = _source(1, "a.csv", "csv", db1)
    s2 = _source(2, "b.csv", "csv", db2)
    # 只授权 s1
    hints = build_value_hints(build_schema_info([s1]))
    assert "source_1" in hints
    assert "source_2" not in hints  # 未授权数据源不提取


def test_value_hints_limits_source_rows(tmp_path):
    # 前 200 行值为 "early"，后 800 行值为 "late"；只读前 200 行样本，不读后续
    db = tmp_path / "t.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE t (region TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)", [("early",)] * 200 + [("late",)] * 800)
    conn.commit()
    conn.close()

    s1 = _source(1, "f.csv", "csv", db, "t")
    hints = build_value_hints(build_schema_info([s1]))
    assert hints["source_1"]["t"]["region"] == ["early"]


def test_value_hints_preserves_order(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE t (region TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)", [("B",), ("A",), ("B",), ("C",), ("A",)])
    conn.commit()
    conn.close()

    s1 = _source(1, "f.csv", "csv", db, "t")
    hints = build_value_hints(build_schema_info([s1]))
    assert hints["source_1"]["t"]["region"] == ["B", "A", "C"]  # 首次出现顺序


def test_value_hints_value_length_limit(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE t (region TEXT)")
    conn.execute("INSERT INTO t VALUES (?)", ("x" * 100,))
    conn.commit()
    conn.close()

    s1 = _source(1, "f.csv", "csv", db, "t")
    hints = build_value_hints(build_schema_info([s1]))
    assert hints["source_1"]["t"]["region"] == ["x" * 80]  # 截断到 80 字符


# ---------------------------------------------------------------------------
# COUNT(*) 兼容性
# ---------------------------------------------------------------------------

def test_count_star_single_source(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE uploaded_data (val INTEGER)")
    conn.executemany("INSERT INTO uploaded_data VALUES (?)", [(i,) for i in range(5)])
    conn.commit()
    conn.close()

    s1 = _source(1, "f.csv", "csv", db)
    conn2, _ = build_multi_source_connection([s1])
    try:
        rows, _ = execute_read_query(conn2, "SELECT COUNT(*) FROM source_1.uploaded_data")
        assert rows == [(5,)]
        # 无前缀 COUNT(*)（db_name=None 的唯一性判断）
        rows, _ = execute_read_query(conn2, "SELECT COUNT(*) FROM uploaded_data")
        assert rows == [(5,)]
    finally:
        conn2.close()


def test_count_star_multi_source(tmp_path):
    sources, _, _ = _two_sources(tmp_path)
    conn2, _ = build_multi_source_connection(sources)
    try:
        rows, _ = execute_read_query(conn2, "SELECT COUNT(*) FROM source_1.products")
        assert rows == [(2,)]
        rows, _ = execute_read_query(conn2, "SELECT COUNT(*) FROM source_2.uploaded_data")
        assert rows == [(2,)]
    finally:
        conn2.close()


def test_count_star_ambiguous_rejected(tmp_path):
    db1 = tmp_path / "a.db"
    db2 = tmp_path / "b.db"
    for db in (db1, db2):
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE uploaded_data (val INTEGER)")
        conn.execute("INSERT INTO uploaded_data VALUES (1)")
        conn.commit()
        conn.close()

    s1 = _source(1, "a.csv", "csv", db1)
    s2 = _source(2, "b.csv", "csv", db2)
    conn2, _ = build_multi_source_connection([s1, s2])
    try:
        # 无前缀 COUNT(*) 时 uploaded_data 在两个库中都存在 → 模糊拒绝
        with pytest.raises(QueryRejectedError):
            execute_read_query(conn2, "SELECT COUNT(*) FROM uploaded_data")
        # 有前缀仍正常
        rows, _ = execute_read_query(conn2, "SELECT COUNT(*) FROM source_1.uploaded_data")
        assert rows == [(1,)]
    finally:
        conn2.close()


# ---------------------------------------------------------------------------
# execute_read_query_with_columns（列名支持）
# ---------------------------------------------------------------------------

def test_with_columns_simple_select(tmp_path):
    sources, _, _ = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection(sources)
    try:
        rows, columns, truncated = execute_read_query_with_columns(
            conn, "SELECT product_id, product_name, price FROM source_1.products"
        )
        assert columns == ["product_id", "product_name", "price"]
        assert not truncated
        assert len(rows) == 2
    finally:
        conn.close()


def test_with_columns_alias_and_aggregate(tmp_path):
    sources, _, _ = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection(sources)
    try:
        rows, columns, _ = execute_read_query_with_columns(
            conn,
            "SELECT product, SUM(sales) AS total_sales "
            "FROM source_2.uploaded_data GROUP BY product",
        )
        assert columns == ["product", "total_sales"]
    finally:
        conn.close()


def test_with_columns_join(tmp_path):
    sources, _, _ = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection(sources)
    try:
        sql = (
            "SELECT source_1.products.product_name, source_2.uploaded_data.sales "
            "FROM source_1.products "
            "JOIN source_2.uploaded_data "
            "ON source_1.products.product_name = source_2.uploaded_data.product"
        )
        rows, columns, _ = execute_read_query_with_columns(conn, sql)
        assert columns == ["product_name", "sales"]
    finally:
        conn.close()


def test_with_columns_empty_result(tmp_path):
    sources, _, _ = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection(sources)
    try:
        rows, columns, truncated = execute_read_query_with_columns(
            conn, "SELECT product_name FROM source_1.products WHERE price > 99999"
        )
        assert columns == ["product_name"]  # 空结果也返回列名
        assert rows == []
        assert not truncated
    finally:
        conn.close()


def test_with_columns_truncated(tmp_path):
    db = tmp_path / "big.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE uploaded_data (val INTEGER)")
    conn.executemany("INSERT INTO uploaded_data VALUES (?)", [(i,) for i in range(1500)])
    conn.commit()
    conn.close()
    s1 = _source(1, "big", "csv", db)
    conn2, _ = build_multi_source_connection([s1])
    try:
        rows, columns, truncated = execute_read_query_with_columns(
            conn2, "SELECT val FROM source_1.uploaded_data"
        )
        assert truncated is True
        assert len(rows) == 1000
        assert columns == ["val"]
    finally:
        conn2.close()


def test_old_interface_returns_two_tuple(tmp_path):
    sources, _, _ = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection(sources)
    try:
        result = execute_read_query(conn, "SELECT product_id FROM source_1.products")
        assert len(result) == 2  # 二元组兼容
        rows, truncated = result
        assert not truncated
    finally:
        conn.close()


def test_new_interface_returns_three_tuple(tmp_path):
    sources, _, _ = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection(sources)
    try:
        result = execute_read_query_with_columns(conn, "SELECT product_id FROM source_1.products")
        assert len(result) == 3  # 三元组
        rows, columns, truncated = result
        assert columns == ["product_id"]
    finally:
        conn.close()


def test_new_and_old_interfaces_consistent(tmp_path):
    sources, _, _ = _two_sources(tmp_path)
    conn, _ = build_multi_source_connection(sources)
    try:
        sql = "SELECT product_id, product_name FROM source_1.products"
        old_rows, old_trunc = execute_read_query(conn, sql)
        new_rows, new_cols, new_trunc = execute_read_query_with_columns(conn, sql)
        assert old_rows == new_rows
        assert old_trunc == new_trunc
        assert new_cols == ["product_id", "product_name"]
    finally:
        conn.close()
