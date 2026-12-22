"""UI 状态辅助函数（纯函数，便于单元测试）。"""


def next_active_conversation_id_after_delete(deleted_id, conversations):
    """删除指定会话后，确定新的 active_conversation_id。

    conversations 为 list[dict]，每个至少含 conversation_id 键。
    返回第一个不等于 deleted_id 的会话 id；若无剩余会话则返回 None。
    """
    for conv in conversations:
        if conv["conversation_id"] != deleted_id:
            return conv["conversation_id"]
    return None
