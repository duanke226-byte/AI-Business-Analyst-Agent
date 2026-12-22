"""项目内部异常类型与用户友好提示。

设计原则：
- 使用一个基类 + 必要的子类，避免过度设计大量重复异常。
- 每个异常携带技术细节（供服务端日志排查），
  但通过 friendly_message() 只向用户暴露不含敏感信息的友好提示。
"""


class AgentError(Exception):
    """Agent 所有可预期错误的基类。"""


# ---------------------------------------------------------------------------
# API 服务错误
# ---------------------------------------------------------------------------

class APIError(AgentError):
    """DeepSeek API 调用错误（基类）。"""


class APITimeoutError(APIError):
    """请求超时。"""


class APIConnectionError(APIError):
    """网络连接失败。"""


class APIAuthenticationError(APIError):
    """API Key 认证失败。"""


class APIRateLimitError(APIError):
    """请求频率限制。"""


class APIServerError(APIError):
    """API 服务端错误（5xx 或其他状态码）。"""


# ---------------------------------------------------------------------------
# 数据源错误
# ---------------------------------------------------------------------------

class DataSourceError(AgentError):
    """数据源错误：文件缺失、路径无效、连接或 ATTACH 失败。"""


class WorkbookError(DataSourceError):
    """工作簿无法打开或已关闭。"""


class UnsupportedWorkbookError(WorkbookError):
    """不支持的工作簿格式。"""


class CorruptWorkbookError(WorkbookError):
    """文件结构损坏或与扩展名不符。"""


class EncryptedWorkbookError(WorkbookError):
    """文件受密码保护。"""


class SheetReadError(WorkbookError):
    """工作表不存在、不可读取或解析失败。"""


# ---------------------------------------------------------------------------
# SQL 错误
# ---------------------------------------------------------------------------

class QueryRejectedError(AgentError):
    """SQL 被安全检查拒绝（非 SELECT、Authorizer 拒绝、多语句等）。"""


class QueryExecutionError(AgentError):
    """SQL 语法错误或执行失败。"""


class ProductScopeError(ValueError):
    """Product scope validation with a user-facing, data-free message."""


# ---------------------------------------------------------------------------
# Agent 内部错误
# ---------------------------------------------------------------------------

class AgentResponseError(AgentError):
    """模型返回空内容或格式异常。"""


def friendly_message(exc):
    """把异常映射为用户友好的中文提示，不泄露敏感信息。"""
    if isinstance(exc, APITimeoutError):
        return "AI 服务响应超时，请稍后重试。"
    if isinstance(exc, APIAuthenticationError):
        return "AI 服务认证失败，请检查 API 配置。"
    if isinstance(exc, APIRateLimitError):
        return "AI 服务请求过于频繁，请稍后重试。"
    if isinstance(exc, APIConnectionError):
        return "无法连接 AI 服务，请检查网络后重试。"
    if isinstance(exc, APIServerError):
        return "AI 服务暂时不可用，请稍后重试。"
    if isinstance(exc, QueryRejectedError):
        return "出于安全限制，本次查询未执行。"
    if isinstance(exc, QueryExecutionError):
        return "查询语句执行失败，请尝试重新描述问题。"
    if isinstance(exc, WorkbookError):
        return "无法读取工作簿或工作表，请检查文件格式、完整性及密码保护。"
    if isinstance(exc, DataSourceError):
        return "当前数据源不可用，请检查数据源关联。"
    if isinstance(exc, AgentResponseError):
        return "AI 未返回有效结果，请重试。"
    if isinstance(exc, APIError):
        return "AI 服务调用失败，请稍后重试。"
    if isinstance(exc, AgentError):
        return "处理失败，请稍后重试。"
    return "发生未知错误，请稍后重试。"
