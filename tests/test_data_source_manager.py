"""data_source_manager 与数据源关联的自动化测试。

全部使用 tmp_path 临时目录和临时数据库，不触碰真实 data/uploads、
data/source_cache、data/chat_history.db、data/sales.db。
"""
import io
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

from src.chat_db import (
    add_data_source,
    create_conversation,
    delete_conversation,
    get_conversation_data_sources,
    get_data_source,
    link_conversation_data_source,
    list_data_sources,
    unlink_conversation_data_source,
)
from src.data_source_manager import (
    create_data_source_from_upload,
    register_sales_db_source,
    register_uploaded_data_source,
)
from src.init_chat_db import init_db


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "test_chat_history.db"
    init_db(path)
    return path


# ---------------------------------------------------------------------------
# 上传与缓存
# ---------------------------------------------------------------------------

def test_csv_upload_saves_original_file(tmp_path):
    csv_bytes = b"name,value\na,1\nb,2\n"
    meta = create_data_source_from_upload(
        csv_bytes, "test.csv",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    file_path = Path(meta["file_path"])
    assert file_path.exists()
    assert file_path.suffix == ".csv"
    assert file_path.read_bytes() == csv_bytes  # 原始内容保留


def test_csv_cache_created(tmp_path):
    csv_bytes = b"name,value\na,1\nb,2\n"
    meta = create_data_source_from_upload(
        csv_bytes, "test.csv",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    assert Path(meta["cache_path"]).exists()
    assert meta["table_name"] == "uploaded_data"
    assert meta["row_count"] == 2


def test_cache_data_matches_csv(tmp_path):
    csv_bytes = b"name,value\na,1\nb,2\n"
    meta = create_data_source_from_upload(
        csv_bytes, "test.csv",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    conn = sqlite3.connect(meta["cache_path"])
    try:
        rows = conn.execute(
            "SELECT name, value FROM uploaded_data ORDER BY name"
        ).fetchall()
    finally:
        conn.close()
    assert rows == [("a", 1), ("b", 2)]


def test_xlsx_upload_and_cache(tmp_path):
    df = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
    buf = io.BytesIO()
    df.to_excel(buf, index=False)
    xlsx_bytes = buf.getvalue()

    meta = create_data_source_from_upload(
        xlsx_bytes, "test.xlsx",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    assert meta["source_type"] == "xlsx"
    assert meta["row_count"] == 2
    assert set(meta["columns"]) == {"a", "b"}


def test_cache_readable_readonly(tmp_path):
    csv_bytes = b"a,b\n1,2\n3,4\n"
    meta = create_data_source_from_upload(
        csv_bytes, "f.csv",
        uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    uri = Path(meta["cache_path"]).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        count = conn.execute("SELECT COUNT(*) FROM uploaded_data").fetchone()[0]
    finally:
        conn.close()
    assert count == 2


# ---------------------------------------------------------------------------
# 关联与隔离
# ---------------------------------------------------------------------------

def test_same_source_links_multiple_conversations(db_path):
    dsid = add_data_source("f.csv", "/f.csv", "csv", db_path=db_path)
    c1 = create_conversation("c1", db_path)
    c2 = create_conversation("c2", db_path)
    link_conversation_data_source(c1, dsid, db_path=db_path)
    link_conversation_data_source(c2, dsid, db_path=db_path)

    assert len(get_conversation_data_sources(c1, db_path)) == 1
    assert len(get_conversation_data_sources(c2, db_path)) == 1


def test_conversation_links_multiple_sources(db_path):
    cid = create_conversation("c", db_path)
    d1 = add_data_source("a.csv", "/a.csv", db_path=db_path)
    d2 = add_data_source("b.csv", "/b.csv", db_path=db_path)
    link_conversation_data_source(cid, d1, db_path=db_path)
    link_conversation_data_source(cid, d2, db_path=db_path)

    ids = [s["data_source_id"] for s in get_conversation_data_sources(cid, db_path)]
    assert sorted(ids) == sorted([d1, d2])


def test_unlink_keeps_file(tmp_path, db_path):
    cid = create_conversation("c", db_path)
    dsid, meta = register_uploaded_data_source(
        b"a,b\n1,2\n", "f.csv", cid,
        db_path=db_path, uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    unlink_conversation_data_source(cid, dsid, db_path=db_path)

    assert Path(meta["file_path"]).exists()   # 原始文件仍在
    assert Path(meta["cache_path"]).exists()  # 缓存仍在
    assert get_data_source(dsid, db_path) is not None  # 元信息仍在


def test_delete_conversation_keeps_shared_file(tmp_path, db_path):
    cid = create_conversation("c", db_path)
    dsid, meta = register_uploaded_data_source(
        b"a,b\n1,2\n", "f.csv", cid,
        db_path=db_path, uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    delete_conversation(cid, db_path)

    assert Path(meta["file_path"]).exists()
    assert Path(meta["cache_path"]).exists()
    assert get_data_source(dsid, db_path) is not None


def test_source_isolation_between_conversations(db_path):
    c1 = create_conversation("c1", db_path)
    c2 = create_conversation("c2", db_path)
    d1 = add_data_source("a.csv", "/a.csv", db_path=db_path)
    d2 = add_data_source("b.csv", "/b.csv", db_path=db_path)
    link_conversation_data_source(c1, d1, db_path=db_path)
    link_conversation_data_source(c2, d2, db_path=db_path)

    assert [s["data_source_id"] for s in get_conversation_data_sources(c1, db_path)] == [d1]
    assert [s["data_source_id"] for s in get_conversation_data_sources(c2, db_path)] == [d2]


# ---------------------------------------------------------------------------
# sales.db 注册
# ---------------------------------------------------------------------------

def test_register_sales_db_idempotent(db_path):
    id1 = register_sales_db_source(db_path=db_path, sales_db_path="/tmp/fake_sales.db")
    id2 = register_sales_db_source(db_path=db_path, sales_db_path="/tmp/fake_sales.db")

    assert id1 == id2
    sales_sources = [s for s in list_data_sources(db_path) if s["source_type"] == "sales_db"]
    assert len(sales_sources) == 1


# ---------------------------------------------------------------------------
# 上传失败回滚
# ---------------------------------------------------------------------------

def test_register_upload_success(tmp_path, db_path):
    cid = create_conversation("c", db_path)
    dsid, meta = register_uploaded_data_source(
        b"a,b\n1,2\n", "f.csv", cid,
        db_path=db_path, uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    assert dsid > 0
    assert get_data_source(dsid, db_path) is not None
    assert Path(meta["file_path"]).exists()
    assert Path(meta["cache_path"]).exists()
    assert len(get_conversation_data_sources(cid, db_path)) == 1


def test_upload_link_failure_cleans_orphan(tmp_path, db_path, monkeypatch):
    import src.data_source_manager as dsm

    cid = create_conversation("c", db_path)
    monkeypatch.setattr(
        dsm, "link_conversation_data_source",
        MagicMock(side_effect=sqlite3.IntegrityError("link failed")),
    )
    with pytest.raises(sqlite3.IntegrityError):
        dsm.register_uploaded_data_source(
            b"a,b\n1,2\n", "f.csv", cid,
            db_path=db_path, uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
        )

    # 无孤儿 data_sources 记录
    assert len(list_data_sources(db_path)) == 0
    # 原始文件和缓存均已清理
    assert len(list((tmp_path / "u").glob("*.csv"))) == 0
    assert len(list((tmp_path / "c").glob("*.db"))) == 0


def test_upload_cache_failure_cleans_file(tmp_path, monkeypatch):
    import src.data_source_manager as dsm

    monkeypatch.setattr(dsm, "build_cache", MagicMock(side_effect=RuntimeError("cache failed")))
    with pytest.raises(RuntimeError):
        dsm.create_data_source_from_upload(
            b"a,b\n1,2\n", "f.csv",
            uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
        )
    assert len(list((tmp_path / "u").glob("*.csv"))) == 0


def test_upload_failure_preserves_existing_sources(tmp_path, db_path, monkeypatch):
    import src.data_source_manager as dsm

    cid1 = create_conversation("c1", db_path)
    dsid1, meta1 = dsm.register_uploaded_data_source(
        b"a,b\n1,2\n", "existing.csv", cid1,
        db_path=db_path, uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
    )
    monkeypatch.setattr(
        dsm, "link_conversation_data_source",
        MagicMock(side_effect=sqlite3.IntegrityError("link failed")),
    )
    cid2 = create_conversation("c2", db_path)
    with pytest.raises(sqlite3.IntegrityError):
        dsm.register_uploaded_data_source(
            b"x,y\n3,4\n", "new.csv", cid2,
            db_path=db_path, uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
        )

    # 原共享数据源不受影响
    assert get_data_source(dsid1, db_path) is not None
    assert Path(meta1["file_path"]).exists()
    assert len(list_data_sources(db_path)) == 1


def test_upload_failure_preserves_original_exception(tmp_path, db_path, monkeypatch):
    import src.data_source_manager as dsm

    cid = create_conversation("c", db_path)
    original = sqlite3.IntegrityError("link failed")
    monkeypatch.setattr(dsm, "link_conversation_data_source", MagicMock(side_effect=original))
    # 清理失败不覆盖最初异常
    monkeypatch.setattr(dsm, "delete_data_source", MagicMock(side_effect=RuntimeError("cleanup failed")))

    with pytest.raises(sqlite3.IntegrityError) as excinfo:
        dsm.register_uploaded_data_source(
            b"a,b\n1,2\n", "f.csv", cid,
            db_path=db_path, uploads_dir=tmp_path / "u", cache_dir=tmp_path / "c",
        )
    assert excinfo.value is original
