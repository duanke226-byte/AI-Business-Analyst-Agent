"""Synthetic Stage 2 metadata and authorization fixtures."""
from contextlib import closing
import sqlite3

import pytest

from src import chat_db as db
from src import query_engine as qe
from src.exceptions import DataSourceError, QueryRejectedError
from src.init_chat_db import init_db


def entry(index, name):
    column = dict(ordinal=0, original_name="分类", sql_name="category",
                  display_name="分类", logical_type="text")
    return dict(sheet_index=index, original_name=f"页 {index}", table_name=name,
                header_row=1, row_count=1, column_count=1, columns=[column])


@pytest.fixture
def workbook(tmp_path):
    metadata = tmp_path / "metadata.db"
    cache = tmp_path / "cache.db"
    init_db(metadata)
    with closing(sqlite3.connect(cache)) as conn, conn:
        for name in ("sheet_a", "sheet_b", "secret_table"):
            conn.execute(f"CREATE TABLE {qe.quote_identifier(name)} (category TEXT)")
            conn.execute(f"INSERT INTO {qe.quote_identifier(name)} VALUES (?)", ("sample",))
    sid = db.add_data_source("book", "unused", "workbook", str(cache), db_path=metadata)
    db.replace_data_source_tables(sid, [entry(1, "sheet_b"), entry(0, "sheet_a")], metadata)
    return metadata, sid


def test_v12_migration_preserves_history_and_links(tmp_path):
    path = tmp_path / "old.db"
    # V1.2 has these four tables, before manifest creation.
    from src.init_chat_db import (CREATE_CONVERSATIONS, CREATE_DATA_SOURCES,
                                  CONVERSATION_DATA_SOURCES_DDL, MESSAGES_DDL)
    with closing(sqlite3.connect(path)) as conn:
        for ddl in (CREATE_CONVERSATIONS, CREATE_DATA_SOURCES,
                    MESSAGES_DDL.format(table="messages"),
                    CONVERSATION_DATA_SOURCES_DDL.format(table="conversation_data_sources")):
            conn.execute(ddl)
    cid = db.create_conversation("old", path)
    sid = db.add_data_source("csv", "missing", "csv", "unavailable", "uploaded_data", db_path=path)
    db.link_conversation_data_source(cid, sid, path)
    db.save_message(cid, "assistant", "saved", truncated=True, chart_payload={"version": 1}, db_path=path)
    assert db.get_conversation_data_sources(cid, path)[0]["manifest"] == []
    for _ in range(2):
        init_db(path)
    assert db.get_conversation(cid, path)["title"] == "old"
    message, = db.get_messages(cid, path)
    assert (message["content"], message["chart_payload"], message["truncated"]) == ("saved", {"version": 1}, True)
    source, = db.get_conversation_data_sources(cid, path)
    assert source == db.get_data_source(sid, path)
    assert (source["table_name"], source["manifest"]) == ("uploaded_data", [])
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("conflict", [entry(0, "another"), entry(1, "SHEET_A")])
def test_atomic_conflict(workbook, conflict):
    path, sid = workbook
    before = db.list_data_source_tables(sid, path)
    assert [r["sheet_index"] for r in before] == [0, 1]
    with pytest.raises(sqlite3.IntegrityError):
        db.replace_data_source_tables(sid, [entry(0, "sheet_a"), conflict], path)
    assert db.list_data_source_tables(sid, path) == before


def test_delete_cascades(workbook):
    path, sid = workbook
    assert db.delete_data_source(sid, path)
    assert not db.list_data_source_tables(sid, path)


@pytest.mark.parametrize("change", [{"ordinal": 1}, {"logical_type": "TEXT"},
                                    {"sample_values": ["unsupported"]}, {"sql_name": ""}])
def test_column_contract(workbook, change):
    path, sid = workbook
    table = entry(3, "third")
    table["columns"][0].update(change)
    with pytest.raises(ValueError):
        db.add_data_source_table(sid, db_path=path, **table)


def test_corrupt_mapping_does_not_change_scope(workbook, caplog):
    path, sid = workbook
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE data_source_tables SET columns_json='invalid'")
    assert all(row["columns"] == [] for row in db.list_data_source_tables(sid, path))
    assert "Invalid column metadata" in caplog.text
    schema, = qe.build_schema_info([db.get_data_source(sid, path)])
    assert list(schema["tables"]) == ["sheet_a", "sheet_b"]


def test_linked_workbook_schema_hints_join_and_count(workbook, monkeypatch):
    path, sid = workbook
    cid = db.create_conversation("test", path)
    db.link_conversation_data_source(cid, sid, path)
    sources = db.get_conversation_data_sources(cid, path)
    assert sources == db.list_data_sources(path)
    conn, info = qe.build_multi_source_connection(sources)
    with closing(conn):
        assert list(info[0]["tables"]) == ["sheet_a", "sheet_b"]
        assert info[0]["original_names"]["sheet_b"] == "页 1"
        scans = []
        original = qe._distinct_column_values

        def spy(path, table, col, limit):
            scans.append(table)
            return original(path, table, col, limit)

        monkeypatch.setattr(qe, "_distinct_column_values", spy)
        assert set(qe.build_value_hints(info)["source_1"]) == {"sheet_a", "sheet_b"}
        assert scans == ["sheet_a", "sheet_b"]
        assert conn.execute("SELECT * FROM sheet_a JOIN sheet_b USING(category)").fetchall() == [("sample",)]
        assert conn.execute("SELECT COUNT(*) FROM sheet_a").fetchone() == (1,)


@pytest.mark.parametrize("sql", ["SELECT * FROM secret_table",
    "SELECT * FROM sheet_a JOIN secret_table USING(category)",
    "SELECT (SELECT category FROM secret_table)",
    "WITH x AS (SELECT * FROM secret_table) SELECT * FROM x",
    "SELECT COUNT(*) FROM secret_table"])
def test_hidden_table_denied(workbook, sql):
    path, sid = workbook
    conn, _ = qe.build_multi_source_connection([db.get_data_source(sid, path)])
    with closing(conn), pytest.raises(QueryRejectedError):
        qe.execute_read_query(conn, sql)


@pytest.mark.parametrize("name", ["中文 表", "select", """a.b 'and"c"""])
def test_identifiers(workbook, name):
    path, sid = workbook
    source = db.get_data_source(sid, path)
    table = qe.quote_identifier(name)
    col = qe.quote_identifier('字段" X')
    with closing(sqlite3.connect(source["cache_path"])) as conn, conn:
        conn.execute(f"CREATE TABLE {table} ({col} TEXT)")
        conn.execute(f"INSERT INTO {table} VALUES (?)", ("ok",))
    db.add_data_source_table(sid, db_path=path, **entry(2, name))
    conn, info = qe.build_multi_source_connection([db.get_data_source(sid, path)])
    with closing(conn):
        assert qe.build_value_hints(info)["source_1"][name]['字段" X'] == ["ok"]
        assert conn.execute(f"SELECT {col} FROM source_1.{table}").fetchone() == ("ok",)


def test_missing_or_empty_manifest(workbook):
    path, sid = workbook
    db.replace_data_source_tables(sid, [entry(0, "missing")], path)
    with pytest.raises(DataSourceError):
        qe.build_schema_info([db.get_data_source(sid, path)])
    db.delete_data_source_tables(sid, path)
    conn, info = qe.build_multi_source_connection([db.get_data_source(sid, path)])
    with closing(conn), pytest.raises(QueryRejectedError):
        assert info[0]["tables"] == {}
        qe.execute_read_query(conn, "SELECT * FROM sheet_a")


@pytest.mark.parametrize("kind", ["csv", "xlsx", "sqlite", "sales_db"])
def test_legacy_scope(workbook, kind):
    path, sid = workbook
    cache = db.get_data_source(sid, path)["cache_path"]
    source = dict(source_type=kind, file_path=cache, cache_path=cache, table_name="sheet_a")
    tables = qe.build_schema_info([source])[0]["tables"]
    expected = {"sheet_a"} if kind in ("csv", "xlsx") else {"sheet_a", "sheet_b", "secret_table"}
    assert set(tables) == expected
