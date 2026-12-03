"""领域异常定义与 MCP ToolError 语义转换模块。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from enum import StrEnum
from typing import ParamSpec, TypeVar

from mcp.server.mcpserver.exceptions import ToolError

P = ParamSpec("P")
R = TypeVar("R")


class ErrorCode(StrEnum):
    """可机器识别的标准领域错误码枚举。"""

    TIMEOUT = "TIMEOUT"
    CONNECTION_ERROR = "CONNECTION_ERROR"
    TLS_ERROR = "TLS_ERROR"
    INVALID_PARAMS = "INVALID_PARAMS"
    NOT_FOUND = "NOT_FOUND"
    POOL_LIMIT = "POOL_LIMIT"


class ApiClientError(Exception):
    """API 客户端领域异常基类，封装标准错误码与可读诊断信息。"""

    def __init__(self, code: ErrorCode, message: str) -> None:
        """初始化领域异常实例。

        Args:
            code: 标准领域错误码。
            message: 面向模型与开发者的清晰诊断描述。
        """
        self.code = code
        self.message = message
        super().__init__(f"[{code.value}] {message}")

    def to_tool_error(self) -> ToolError:
        """转换为携带标准错误码前缀的 MCP ToolError。

        Returns:
            可直接由 MCPServer 包装为 isError=True 结果的 ToolError 实例。
        """
        return ToolError(f"[{self.code.value}] {self.message}")


def wrap_tool_errors(fn: Callable[P, R]) -> Callable[P, R]:
    """装饰 MCP 工具函数，将领域异常统一转化为 ToolError。

    未预期异常保持原样向外抛出，交由 MCPServer 统一屏蔽内部堆栈细节。

    Args:
        fn: 目标同步或异步 MCP 工具函数。

    Returns:
        保留原函数签名与元数据、具备领域异常转换能力的包装函数。
    """
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def _async_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            try:
                return await fn(*args, **kwargs)
            except ApiClientError as exc:
                raise exc.to_tool_error() from exc

        return _async_wrapper  # type: ignore[return-value]

    @functools.wraps(fn)
    def _sync_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return fn(*args, **kwargs)
        except ApiClientError as exc:
            raise exc.to_tool_error() from exc

    return _sync_wrapper
