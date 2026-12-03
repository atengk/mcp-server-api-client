"""mcp-server-api-client 基础包结构、MCPServer 探针与 CLI 入口冒烟测试。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult

from mcp_server_api_client import __version__
from mcp_server_api_client.__main__ import TransportMode, main
from mcp_server_api_client.server import PingResult, create_mcp_server


def test_package_version_is_defined() -> None:
    """验证包版本号已按预期定义。"""
    assert __version__ == "0.1.0"


async def test_create_mcp_server_and_call_ping_tool() -> None:
    """验证 MCPServer 实例可成功注册并执行 ping 就绪探针工具。"""
    mcp = create_mcp_server()
    tools = await mcp.list_tools()
    tool_names = [tool.name for tool in tools]

    assert "ping" in tool_names

    call_result = await mcp.call_tool("ping", {})
    assert isinstance(call_result, CallToolResult)
    assert call_result.structured_content is not None

    result = PingResult.model_validate(call_result.structured_content)
    assert result.status == "ok"
    assert result.server == "mcp-server-api-client"
    assert result.version == __version__


def test_cli_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    """验证 --version 参数输出当前版本号并正常返回退出码 0。"""
    exit_code = main(["--version"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert __version__ in captured.out


def test_cli_invokes_runner_with_selected_transport() -> None:
    """验证 CLI 入口按传入协议参数构造并启动 MCPServer 服务。"""
    captured_calls: list[tuple[str, TransportMode]] = []

    def _fake_runner(server: MCPServer, transport: TransportMode) -> None:
        captured_calls.append((server.name, transport))

    exit_code = main(
        ["--transport", "streamable-http", "--log-level", "WARNING"],
        runner=_fake_runner,
    )

    assert exit_code == 0
    assert captured_calls == [("mcp-server-api-client", "streamable-http")]
