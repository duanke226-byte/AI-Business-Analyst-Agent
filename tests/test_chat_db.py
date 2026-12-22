"""chat_db 持久化层的自动化测试。

全部使用 pytest 的 tmp_path 临时数据库，不触碰正式 data/chat_history.db。
"""
import sqlite3

import pytest

from src.chat_db import (
    add_data_source,
    create_conversation,
    delete_conversation,
    delete_data_source,
    get_conversation,
    get_conversation_data_sources,
    get_data_source,
    get_messages,
    link_conversation_data_source,
    list_conversations,
    list_data_sources,
    save_message,
    set_conversation_archived,
    set_conversation_pinned,
    unlink_conversation_data_source,
    update_conversation_title,
    update_data_source_cache,
)
from src.init_chat_db import init_db


@pytest.fixture
def db_path(tmp_path):
    """在临时目录创建结构完整的 chat_history.db，返回其路径。"""
    path = tmp_path / "test_chat_history.db"
    init_db(path)
    return path


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------

def test_create_conversation_returns_id(db_path):
    cid = create_conversation("测试会话", db_path)
    assert isinstance(cid, int)
    assert cid > 0


def test_get_conversation(db_path):
    cid = create_conversation("标题", db_path)
    conv = get_conversation(cid, db_path)
    assert conv["conversation_id"] == cid
    assert conv["title"] == "标题"
    assert "created_at" in conv


def test_get_conversation_missing_returns_none(db_path):
    assert get_conversation(999999, db_path) is None


def test_list_conversations_sorted_desc(db_path):
    ids = [create_conversation(f"会话{i}", db_path) for i in range(3)]
    convs = list_conversations(db_path)
    assert len(convs) == 3
    assert {c["conversation_id"] for c in convs} == set(ids)
    created = [c["created_at"] for c in convs]
    assert created == sorted(created, reverse=True)


def test_delete_conversation_returns_bool(db_path):
    cid = create_conversation("待删", db_path)
    assert delete_conversation(cid, db_path) is True
    assert delete_conversation(cid, db_path) is False  # 已删除，再次删除返回 False


def test_update_conversation_title(db_path):
    cid = create_conversation("新对话", db_path)
    assert update_conversation_title(cid, "更新后的标题", db_path) is True
    assert get_conversation(cid, db_path)["title"] == "更新后的标题"


def test_update_conversation_title_missing_returns_false(db_path):
    assert update_conversation_title(999999, "标题", db_path) is False


def test_set_conversation_pinned(db_path):
    cid = create_conversation("c", db_path)
    assert set_conversation_pinned(cid, True, db_path) is True
    assert get_conversation(cid, db_path)["is_pinned"] == 1
    assert set_conversation_pinned(cid, False, db_path) is True
    assert get_conversation(cid, db_path)["is_pinned"] == 0


def test_pinned_conversation_sorted_first(db_path):
    c1 = create_conversation("c1", db_path)
    c2 = create_conversation("c2", db_path)
    c3 = create_conversation("c3", db_path)
    set_conversation_pinned(c2, True, db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE conversations SET created_at = ?", ("2026-01-01T00:00:00",))

    convs = list_conversations(db_path)
    assert convs[0]["conversation_id"] == c2  # 置顶的排最前
    assert [c["conversation_id"] for c in convs[1:]] == [c3, c1]  # 时间相同时新会话优先


def test_archive_hides_from_normal_list(db_path):
    cid = create_conversation("c", db_path)
    set_conversation_archived(cid, True, db_path)

    assert list_conversations(db_path) == []  # 普通列表为空
    archived = list_conversations(db_path, archived=True)
    assert [c["conversation_id"] for c in archived] == [cid]
    # 归档会话仍可查询
    assert get_conversation(cid, db_path) is not None


def test_unarchive_restores(db_path):
    cid = create_conversation("c", db_path)
    set_conversation_archived(cid, True, db_path)
    set_conversation_archived(cid, False, db_path)
    assert [c["conversation_id"] for c in list_conversations(db_path)] == [cid]


def test_messages_isolated_by_conversation(db_path):
    cid1 = create_conversation("会话A", db_path)
    cid2 = create_conversation("会话B", db_path)
    save_message(cid1, "user", "A 的消息", db_path=db_path)
    save_message(cid2, "user", "B 的消息", db_path=db_path)

    msgs1 = [m["content"] for m in get_messages(cid1, db_path)]
    msgs2 = [m["content"] for m in get_messages(cid2, db_path)]
    assert msgs1 == ["A 的消息"]
    assert msgs2 == ["B 的消息"]


# ---------------------------------------------------------------------------
# 消息
# ---------------------------------------------------------------------------

def test_save_user_message(db_path):
    cid = create_conversation("t", db_path)
    mid = save_message(cid, "user", "哪个产品销售额最高？", db_path=db_path)
    assert isinstance(mid, int)
    msgs = get_messages(cid, db_path)
    assert len(msgs) == 1
    assert msgs[0]["role"] == "user"
    assert msgs[0]["content"] == "哪个产品销售额最高？"
    assert msgs[0]["sql"] is None


def test_save_assistant_message_with_sql(db_path):
    cid = create_conversation("t", db_path)
    sql = "SELECT product, sales FROM uploaded_data ORDER BY sales DESC LIMIT 1;"
    save_message(cid, "assistant", "Laptop 销售额最高。", sql, db_path=db_path)
    msgs = get_messages(cid, db_path)
    assert len(msgs) == 1
    assert msgs[0]["role"] == "assistant"
    assert msgs[0]["sql"] == sql


def test_save_message_truncated_true(db_path):
    cid = create_conversation("c", db_path)
    save_message(cid, "assistant", "截断的回答", "SELECT 1", truncated=True, db_path=db_path)
    msgs = get_messages(cid, db_path)
    assert msgs[0]["truncated"] is True


def test_save_message_truncated_defaults_false(db_path):
    cid = create_conversation("c", db_path)
    save_message(cid, "assistant", "普通回答", "SELECT 1", db_path=db_path)
    msgs = get_messages(cid, db_path)
    assert msgs[0]["truncated"] is False


def test_get_messages_truncated_is_bool(db_path):
    cid = create_conversation("c", db_path)
    save_message(cid, "assistant", "截断", "SELECT 1", truncated=True, db_path=db_path)
    save_message(cid, "assistant", "普通", "SELECT 2", truncated=False, db_path=db_path)
    msgs = get_messages(cid, db_path)
    assert msgs[0]["truncated"] is True
    assert msgs[1]["truncated"] is False
    assert isinstance(msgs[0]["truncated"], bool)
    assert isinstance(msgs[1]["truncated"], bool)


def test_new_db_has_chart_payload_column(db_path):
    conn = sqlite3.connect(str(db_path))
    try:
        cols = {c[1] for c in conn.execute("PRAGMA table_info(messages)")}
    finally:
        conn.close()
    assert "chart_payload" in cols


def test_init_db_idempotent(db_path):
    from src.init_chat_db import init_db

    init_db(db_path)  # 重复迁移不报错
    init_db(db_path)


def test_save_message_chart_payload(db_path):
    cid = create_conversation("c", db_path)
    payload = {
        "version": 1,
        "spec": {"type": "bar", "x": "product", "y": "total_sales", "title": "各产品销售额"},
        "columns": ["product", "total_sales"],
        "data": [["Laptop", 1200], ["Keyboard", 300]],
    }
    save_message(cid, "assistant", "回答", "SELECT 1", chart_payload=payload, db_path=db_path)
    msgs = get_messages(cid, db_path)
    assert msgs[0]["chart_payload"] == payload


def test_save_message_no_chart_payload_returns_none(db_path):
    cid = create_conversation("c", db_path)
    save_message(cid, "assistant", "回答", "SELECT 1", db_path=db_path)
    msgs = get_messages(cid, db_path)
    assert msgs[0]["chart_payload"] is None


def test_save_message_truncated_and_chart_payload(db_path):
    cid = create_conversation("c", db_path)
    payload = {"version": 1, "spec": {"type": "line", "x": "region", "y": "sales"}}
    save_message(cid, "assistant", "回答", "SELECT 1", truncated=True,
                 chart_payload=payload, db_path=db_path)
    msgs = get_messages(cid, db_path)
    assert msgs[0]["truncated"] is True
    assert msgs[0]["chart_payload"] == payload


def test_chart_payload_unicode_preserved(db_path):
    cid = create_conversation("c", db_path)
    payload = {"spec": {"title": "各地区销售额", "x": "地区"}}
    save_message(cid, "assistant", "回答", chart_payload=payload, db_path=db_path)
    msgs = get_messages(cid, db_path)
    assert msgs[0]["chart_payload"]["spec"]["title"] == "各地区销售额"


def test_invalid_chart_payload_json_degrades_to_none(db_path):
    cid = create_conversation("c", db_path)
    mid = save_message(cid, "assistant", "回答", db_path=db_path)
    # 直接破坏 chart_payload 为非法 JSON
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE messages SET chart_payload = ? WHERE message_id = ?",
                 ('{"broken', mid))
    conn.commit()
    conn.close()
    # 读取不应抛异常，损坏 JSON 降级为 None
    msgs = get_messages(cid, db_path)
    assert msgs[0]["chart_payload"] is None


def test_get_messages_ordered_by_id(db_path):
    cid = create_conversation("t", db_path)
    for i in range(5):
        save_message(cid, "user", f"消息{i}", db_path=db_path)
    msgs = get_messages(cid, db_path)
    ids = [m["message_id"] for m in msgs]
    assert ids == sorted(ids)


def test_get_messages_empty_for_missing_conversation(db_path):
    assert get_messages(999999, db_path) == []


def test_save_message_rejects_missing_conversation(db_path):
    with pytest.raises(sqlite3.IntegrityError):
        save_message(999999, "user", "hi", db_path=db_path)


def test_delete_conversation_cascades_messages(db_path):
    cid = create_conversation("c", db_path)
    save_message(cid, "user", "hi", db_path=db_path)
    save_message(cid, "assistant", "hello", "SELECT 1", db_path=db_path)
    assert len(get_messages(cid, db_path)) == 2

    delete_conversation(cid, db_path)

    assert get_messages(cid, db_path) == []
    # 直接查底层表，确认级联删除确实发生
    conn = sqlite3.connect(str(db_path))
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE conversation_id = ?", (cid,)
        ).fetchone()[0]
        assert count == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 数据源
# ---------------------------------------------------------------------------

def test_add_and_list_data_sources(db_path):
    dsid = add_data_source("sales.csv", "/uploads/sales.csv", "csv", db_path=db_path)
    assert isinstance(dsid, int)
    assert dsid > 0
    sources = list_data_sources(db_path)
    assert len(sources) == 1
    assert sources[0]["name"] == "sales.csv"
    assert sources[0]["file_path"] == "/uploads/sales.csv"
    assert sources[0]["source_type"] == "csv"


def test_delete_data_source_without_links(db_path):
    dsid = add_data_source("a.csv", "/a.csv", db_path=db_path)
    assert delete_data_source(dsid, db_path) is True
    assert get_data_source(dsid, db_path) is None


def test_delete_data_source_rejects_linked(db_path):
    cid = create_conversation("c", db_path)
    dsid = add_data_source("a.csv", "/a.csv", db_path=db_path)
    link_conversation_data_source(cid, dsid, db_path=db_path)
    assert delete_data_source(dsid, db_path) is False  # 仍被关联，不删除
    assert get_data_source(dsid, db_path) is not None


def test_get_data_source(db_path):
    dsid = add_data_source("a.csv", "/a.csv", "csv", db_path=db_path)
    source = get_data_source(dsid, db_path)
    assert source["data_source_id"] == dsid
    assert source["name"] == "a.csv"
    assert source["file_path"] == "/a.csv"
    assert source["source_type"] == "csv"


def test_get_data_source_missing_returns_none(db_path):
    assert get_data_source(999999, db_path) is None


def test_update_data_source_cache(db_path):
    dsid = add_data_source("a.csv", "/a.csv", "csv", db_path=db_path)
    assert update_data_source_cache(
        dsid, cache_path="/cache/x.db", table_name="uploaded_data", file_hash="abc",
        db_path=db_path,
    ) is True
    source = get_data_source(dsid, db_path)
    assert source["cache_path"] == "/cache/x.db"
    assert source["table_name"] == "uploaded_data"
    assert source["file_hash"] == "abc"


def test_update_data_source_cache_missing_returns_false(db_path):
    assert update_data_source_cache(999999, cache_path="/x", db_path=db_path) is False


def test_unlink_conversation_data_source(db_path):
    cid1 = create_conversation("c1", db_path)
    cid2 = create_conversation("c2", db_path)
    dsid = add_data_source("a.csv", "/a.csv", db_path=db_path)
    link_conversation_data_source(cid1, dsid, db_path=db_path)
    link_conversation_data_source(cid2, dsid, db_path=db_path)

    assert unlink_conversation_data_source(cid1, dsid, db_path=db_path) is True
    # cid1 不再返回该数据源
    assert get_conversation_data_sources(cid1, db_path) == []
    # cid2 的关联不受影响
    assert [s["data_source_id"] for s in get_conversation_data_sources(cid2, db_path)] == [dsid]
    # 再次解除返回 False
    assert unlink_conversation_data_source(cid1, dsid, db_path=db_path) is False


def test_link_conversation_data_source(db_path):
    cid = create_conversation("c", db_path)
    ds1 = add_data_source("a.csv", "/a.csv", db_path=db_path)
    ds2 = add_data_source("b.xlsx", "/b.xlsx", db_path=db_path)
    link_conversation_data_source(cid, ds1, db_path=db_path)
    link_conversation_data_source(cid, ds2, db_path=db_path)

    sources = get_conversation_data_sources(cid, db_path)
    assert [s["data_source_id"] for s in sources] == sorted([ds1, ds2])


def test_link_rejects_missing_foreign_key(db_path):
    cid = create_conversation("c", db_path)
    dsid = add_data_source("a.csv", "/a.csv", db_path=db_path)

    # data_source_id 不存在
    with pytest.raises(sqlite3.IntegrityError):
        link_conversation_data_source(cid, 999999, db_path=db_path)
    # conversation_id 不存在
    with pytest.raises(sqlite3.IntegrityError):
        link_conversation_data_source(999999, dsid, db_path=db_path)


def test_link_rejects_duplicate(db_path):
    cid = create_conversation("c", db_path)
    dsid = add_data_source("a.csv", "/a.csv", db_path=db_path)
    link_conversation_data_source(cid, dsid, db_path=db_path)

    # 重复关联应被复合主键拒绝
    with pytest.raises(sqlite3.IntegrityError):
        link_conversation_data_source(cid, dsid, db_path=db_path)


def test_delete_conversation_cascades_data_source_links(db_path):
    cid = create_conversation("c", db_path)
    dsid = add_data_source("a.csv", "/a.csv", db_path=db_path)
    link_conversation_data_source(cid, dsid, db_path=db_path)
    assert len(get_conversation_data_sources(cid, db_path)) == 1

    delete_conversation(cid, db_path)

    assert get_conversation_data_sources(cid, db_path) == []
