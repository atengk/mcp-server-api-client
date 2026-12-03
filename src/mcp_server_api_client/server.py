"""MCPServer 服务端实例构造与最小工具注册模块。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, ConfigDict, Field

from mcp_server_api_client import __version__


class PingResult(BaseModel):
    """MCP 服务就绪探针返回结果模型。"""

    model_config = ConfigDict(frozen=True)

    status: str = Field(description="服务状态标识，正常就绪时为 ok")
    server: str = Field(description="当前 MCPServer 实例名称")
    version: str = Field(description="当前服务端包版本号")


def create_mcp_server(name: str = "mcp-server-api-client") -> MCPServer:
    """构建并初始化挂载基础探针工具的 MCPServer 服务实例。

    Args:
        name: MCP 服务实例名称，默认为 mcp-server-api-client。

    Returns:
        已注册基础工具的 MCPServer 实例。
    """
    mcp = MCPServer(name)

    @mcp.tool()
    async def ping() -> PingResult:
        """检查 API 客户端 MCP Server 是否处于就绪运行状态。

        Returns:
            包含服务状态、实例名称与版本号的结构化响应。
        """
        return PingResult(status="ok", server=name, version=__version__)

    return mcp
