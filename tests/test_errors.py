"""领域异常与 ToolError 语义转换测试。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

from mcp_server_api_client.errors import ApiClientError, ErrorCode, wrap_tool_errors


@pytest.mark.parametrize(
    "code",
    [
        ErrorCode.TIMEOUT,
        ErrorCode.CONNECTION_ERROR,
        ErrorCode.TLS_ERROR,
        ErrorCode.INVALID_PARAMS,
        ErrorCode.NOT_FOUND,
        ErrorCode.POOL_LIMIT,
    ],
)
def test_api_client_error_converts_to_prefixed_tool_error(code: ErrorCode) -> None:
    """验证全部 6 类领域错误码均可转换为携带标准前缀的 ToolError。"""
    err = ApiClientError(code, "请求处理失败")
    tool_err = err.to_tool_error()

    assert isinstance(tool_err, ToolError)
    assert str(tool_err) == f"[{code.value}] 请求处理失败"


async def test_wrap_tool_errors_surfaces_domain_error_via_mcp_call_tool() -> None:
    """验证通过 call_tool 调用时，ApiClientError 保留前缀而未预期异常被屏蔽。"""
    mcp = MCPServer("test-errors")

    @mcp.tool()
    @wrap_tool_errors
    async def fail_timeout() -> str:
        raise ApiClientError(ErrorCode.TIMEOUT, "连接目标超时 (30.0s)")

    @mcp.tool()
    @wrap_tool_errors
    async def fail_unexpected() -> str:
        raise RuntimeError("secret-internal-stack-detail")

    with pytest.raises(ToolError) as timeout_exc:
        await mcp.call_tool("fail_timeout", {})
    assert not isinstance(timeout_exc.value, UnexpectedToolError)
    assert "[TIMEOUT] 连接目标超时 (30.0s)" in str(timeout_exc.value)

    with pytest.raises(UnexpectedToolError) as unexpected_exc:
        await mcp.call_tool("fail_unexpected", {})
    assert "secret-internal-stack-detail" not in str(unexpected_exc.value)


async def test_wrap_tool_errors_supports_sync_tool_functions() -> None:
    """验证同步工具函数经 wrap_tool_errors 装饰后同样转换 ApiClientError。"""
    mcp = MCPServer("test-sync-errors")

    @mcp.tool()
    @wrap_tool_errors
    def fail_sync() -> str:
        raise ApiClientError(ErrorCode.INVALID_PARAMS, "请求参数互斥")

    with pytest.raises(ToolError) as exc_info:
        await mcp.call_tool("fail_sync", {})
    assert not isinstance(exc_info.value, UnexpectedToolError)
    assert "[INVALID_PARAMS] 请求参数互斥" in str(exc_info.value)
