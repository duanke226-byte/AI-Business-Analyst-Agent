"""错误处理与异常分类的自动化测试。

API 异常使用 Mock，不调用真实 DeepSeek API；数据库使用临时库。
"""
import sqlite3
from unittest.mock import MagicMock

import pytest
from openai import (
    APIConnectionError as OpenAIConnectionError,
    APITimeoutError as OpenAITimeoutError,
    AuthenticationError as OpenAIAuthenticationError,
    InternalServerError as OpenAIInternalServerError,
    RateLimitError as OpenAIRateLimitError,
)

import src.agent as agent
from src.exceptions import (
    AgentResponseError,
    APIAuthenticationError,
    APIConnectionError,
    APIRateLimitError,
    APIServerError,
    APITimeoutError,
    DataSourceError,
    friendly_message,
    QueryExecutionError,
    QueryRejectedError,
)
from src.query_engine import (
    build_multi_source_connection,
    build_schema_info,
    execute_read_query,
)


def _resp(content):
    """构造形如 response.choices[0].message.content 的 mock。"""
    r = MagicMock()
    r.choices[0].message.content = content
    return r


def _make_db_source(tmp_path, table="products"):
    db = tmp_path / "db.db"
    conn = sqlite3.connect(str(db))
    conn.execute(f"CREATE TABLE {table} (id INTEGER, name TEXT)")
    conn.execute(f"INSERT INTO {table} VALUES (1, 'a')")
    conn.commit()
    conn.close()
    return {"data_source_id": 1, "name": "test", "source_type": "csv",
            "file_path": str(db), "cache_path": str(db), "table_name": table}


@pytest.fixture
def conn(tmp_path):
    conn, _ = build_multi_source_connection([_make_db_source(tmp_path)])
    yield conn
    conn.close()


# ---------------------------------------------------------------------------
# API 异常转换
# ---------------------------------------------------------------------------

def test_api_timeout(monkeypatch):
    monkeypatch.setattr(
        agent.client.chat.completions, "create",
        MagicMock(side_effect=OpenAITimeoutError(request=MagicMock())),
    )
    with pytest.raises(APITimeoutError):
        agent._call_llm([{"role": "user", "content": "hi"}])


def test_api_connection_error(monkeypatch):
    monkeypatch.setattr(
        agent.client.chat.completions, "create",
        MagicMock(side_effect=OpenAIConnectionError(message="net", request=MagicMock())),
    )
    with pytest.raises(APIConnectionError):
        agent._call_llm([{"role": "user", "content": "hi"}])


def test_api_authentication_error(monkeypatch):
    monkeypatch.setattr(
        agent.client.chat.completions, "create",
        MagicMock(side_effect=OpenAIAuthenticationError("auth", response=MagicMock(), body={})),
    )
    with pytest.raises(APIAuthenticationError):
        agent._call_llm([{"role": "user", "content": "hi"}])


def test_api_rate_limit_error(monkeypatch):
    monkeypatch.setattr(
        agent.client.chat.completions, "create",
        MagicMock(side_effect=OpenAIRateLimitError("rate", response=MagicMock(), body={})),
    )
    with pytest.raises(APIRateLimitError):
        agent._call_llm([{"role": "user", "content": "hi"}])


def test_api_server_error(monkeypatch):
    monkeypatch.setattr(
        agent.client.chat.completions, "create",
        MagicMock(side_effect=OpenAIInternalServerError("500", response=MagicMock(), body={})),
    )
    with pytest.raises(APIServerError):
        agent._call_llm([{"role": "user", "content": "hi"}])


# ---------------------------------------------------------------------------
# 数据源与 SQL 错误
# ---------------------------------------------------------------------------

def test_missing_data_source_file(tmp_path):
    missing = {"data_source_id": 1, "name": "missing.csv", "source_type": "csv",
               "file_path": str(tmp_path / "nope.csv"),
               "cache_path": str(tmp_path / "nope.db"),
               "table_name": "uploaded_data"}
    with pytest.raises(DataSourceError):
        build_schema_info([missing])


def test_sql_syntax_error(conn):
    with pytest.raises(QueryExecutionError):
        execute_read_query(conn, "SELECT * FROM source_1.products WHERE")


def test_authorizer_rejects_system_table(conn):
    with pytest.raises(QueryRejectedError):
        execute_read_query(conn, "SELECT * FROM source_1.sqlite_master")


def test_unattached_database(conn):
    with pytest.raises(QueryExecutionError):
        execute_read_query(conn, "SELECT * FROM source_99.products")


# ---------------------------------------------------------------------------
# 模型返回空
# ---------------------------------------------------------------------------

def test_empty_sql_response_raises(tmp_path, monkeypatch):
    source = _make_db_source(tmp_path)
    monkeypatch.setattr(agent, "_call_llm", MagicMock(return_value=_resp(None)))
    with pytest.raises(AgentResponseError):
        agent.analyze_multi_source("问题", [source])


# ---------------------------------------------------------------------------
# 友好提示映射
# ---------------------------------------------------------------------------

def test_friendly_message_distinguishes():
    assert friendly_message(APITimeoutError("x")) == "AI 服务响应超时，请稍后重试。"
    assert friendly_message(APIAuthenticationError("x")) == "AI 服务认证失败，请检查 API 配置。"
    assert friendly_message(APIRateLimitError("x")) == "AI 服务请求过于频繁，请稍后重试。"
    assert friendly_message(APIConnectionError("x")) == "无法连接 AI 服务，请检查网络后重试。"
    assert friendly_message(APIServerError("x")) == "AI 服务暂时不可用，请稍后重试。"
    assert friendly_message(QueryRejectedError("x")) == "出于安全限制，本次查询未执行。"
    assert friendly_message(QueryExecutionError("x")) == "查询语句执行失败，请尝试重新描述问题。"
    assert friendly_message(DataSourceError("x")) == "当前数据源不可用，请检查数据源关联。"
    assert friendly_message(AgentResponseError("x")) == "AI 未返回有效结果，请重试。"
    assert friendly_message(Exception("unknown")) == "发生未知错误，请稍后重试。"
