"""MCPServer 服务端实例构造、生命周期清理与远端 HTTP 传输应用工厂模块。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import inspect
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import anyio
from mcp.server.mcpserver import MCPServer
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp_server_api_client import __version__
from mcp_server_api_client.config import LOGGER_NAME, ServerConfig

logger = logging.getLogger(LOGGER_NAME)

SERVER_NAME = "mcp-server-api-client"
SERVER_INSTRUCTIONS = (
    "面向 AI Agent 的零配置通用 API 联调客户端 MCP Server。"
    "支持 HTTP/HTTPS、GraphQL、命名内存会话 (ApiSession)、"
    "SSE 事件流订阅 (SseSubscription) 与 WebSocket 全双工连接 (WsConnection)。"
)

CleanupCallback = Callable[[], Awaitable[None] | None]


class LifecycleManager:
    """服务退出生命周期清理管理器，保证回调按逆序且仅执行一次。"""

    def __init__(self) -> None:
        self._callbacks: list[CleanupCallback] = []
        self._cleaned_up = False

    def register(self, callback: CleanupCallback) -> None:
        """注册资源清理回调函数（支持同步函数或无参协程函数）。

        Args:
            callback: 进程退出或服务关闭时触发的清理回调。
        """
        self._callbacks.append(callback)

    def run_cleanup(self) -> None:
        """在同步退出边界按后进先出顺序幂等执行全部清理回调。"""
        if self._cleaned_up:
            return
        self._cleaned_up = True

        for callback in reversed(self._callbacks):
            try:
                result = callback()
                if inspect.isawaitable(result):
                    anyio.run(lambda coro=result: coro)
            except Exception as exc:
                logger.warning("执行退出清理回调时发生异常: %s", exc)

    async def aclose(self) -> None:
        """在异步生命周期退出边界按后进先出顺序幂等执行全部清理回调。"""
        if self._cleaned_up:
            return
        self._cleaned_up = True

        for callback in reversed(self._callbacks):
            try:
                result = callback()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                logger.warning("执行异步退出清理回调时发生异常: %s", exc)


class _BearerAuthMiddleware:
    """纯 ASGI Bearer Token 鉴权中间件，避免影响 SSE 长流式响应。"""

    def __init__(self, app: ASGIApp, expected_token: str) -> None:
        self.app = app
        self._expected_token = expected_token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        auth_header = ""
        for key, value in scope.get("headers", []):
            if key.lower() == b"authorization":
                auth_header = value.decode("latin-1")
                break

        if not _verify_bearer_header(auth_header, self._expected_token):
            response = JSONResponse(
                {"error": "unauthorized", "detail": "Missing or invalid Bearer token"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


def _verify_bearer_header(header_value: str, expected_token: str) -> bool:
    parts = header_value.strip().split(" ", 1)
    if len(parts) != 2:
        return False
    scheme, token = parts
    if scheme.lower() != "bearer":
        return False
    return secrets.compare_digest(token.strip(), expected_token)


def create_mcp_server(
    name: str = SERVER_NAME,
    config: ServerConfig | None = None,
    lifecycle: LifecycleManager | None = None,
) -> MCPServer:
    """构建并初始化 MCPServer 服务实例，挂载配置与生命周期钩子。

    Args:
        name: MCP 服务实例名称，默认为 mcp-server-api-client。
        config: 可选运行时配置对象；未传入时回落至默认 ServerConfig。
        lifecycle: 可选生命周期清理管理器，供后续有状态池注册关闭钩子并在退出时释放。

    Returns:
        已配置基础元信息与生命周期上下文的 MCPServer 实例。
    """
    active_config = config if config is not None else ServerConfig()
    active_lifecycle = lifecycle if lifecycle is not None else LifecycleManager()

    @asynccontextmanager
    async def _lifespan(_server: MCPServer[Any]) -> AsyncIterator[dict[str, Any]]:
        try:
            yield {"config": active_config, "lifecycle": active_lifecycle}
        finally:
            await active_lifecycle.aclose()

    return MCPServer(
        name=name,
        instructions=SERVER_INSTRUCTIONS,
        version=__version__,
        lifespan=_lifespan,
    )


def create_http_app(mcp: MCPServer, config: ServerConfig) -> Starlette:
    """根据运行配置构建 SSE 或 Streamable-HTTP ASGI 应用，并在启用令牌时挂载 Bearer 鉴权。

    Args:
        mcp: 已初始化的 MCPServer 实例。
        config: 当前服务端运行配置。

    Returns:
        就绪的 Starlette ASGI 应用实例。

    Raises:
        ValueError: 当配置为 stdio 模式时抛出。
    """
    if config.transport == "sse":
        app = mcp.sse_app(host=config.host)
    elif config.transport == "streamable-http":
        app = mcp.streamable_http_app(host=config.host)
    else:
        raise ValueError(f"stdio 模式不支持构建 HTTP ASGI 应用: {config.transport}")

    if config.auth_token is not None:
        app.add_middleware(_BearerAuthMiddleware, expected_token=config.auth_token)

    return app
