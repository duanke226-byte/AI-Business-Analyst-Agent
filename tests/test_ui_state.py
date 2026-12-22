"""ui_state 状态辅助函数的单元测试。"""
from src.ui_state import next_active_conversation_id_after_delete


def test_delete_non_current_keeps_first_remaining():
    convs = [
        {"conversation_id": 3, "title": "c3"},
        {"conversation_id": 2, "title": "c2"},
        {"conversation_id": 1, "title": "c1"},
    ]
    # 删除非首个（id=2），返回剩余第一个（id=3）
    assert next_active_conversation_id_after_delete(2, convs) == 3


def test_delete_current_switches_to_next():
    convs = [
        {"conversation_id": 3, "title": "c3"},
        {"conversation_id": 2, "title": "c2"},
    ]
    # 删除第一个（id=3），返回 id=2
    assert next_active_conversation_id_after_delete(3, convs) == 2


def test_delete_last_returns_none():
    convs = [{"conversation_id": 1, "title": "c1"}]
    assert next_active_conversation_id_after_delete(1, convs) is None


def test_delete_missing_returns_first():
    convs = [{"conversation_id": 1}, {"conversation_id": 2}]
    # 删除不存在的 id，返回剩余第一个
    assert next_active_conversation_id_after_delete(99, convs) == 1


def test_empty_list_returns_none():
    assert next_active_conversation_id_after_delete(1, []) is None
