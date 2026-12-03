"""MCPServer 服务端实例构造、生命周期清理、工具注册与远端 Bearer 鉴权模块。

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
from mcp.types import CallToolResult
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp_server_api_client import __version__
from mcp_server_api_client.config import LOGGER_NAME, ServerConfig
from mcp_server_api_client.errors import ApiClientError, ErrorCode, wrap_tool_errors
from mcp_server_api_client.http_client import execute_http_request
from mcp_server_api_client.schemas import (
    ApiSessionSnapshot,
    FilesMapping,
    HttpRequestSpec,
    SessionClearResult,
    SessionListResult,
    SessionSetSpec,
    SseBaseRequestSpec,
    SseCloseResult,
    SseConnectResult,
    SseListResult,
    SseReadEventsResult,
    SseRequestResult,
    SseRequestSpec,
    WsBaseTargetSpec,
    WsCloseResult,
    WsConnectResult,
    WsListResult,
    WsPayloadFormat,
    WsRecvResult,
    WsSendOnceResult,
    WsSendOnceSpec,
    WsSendResult,
)
from mcp_server_api_client.session_store import SessionStore
from mcp_server_api_client.sse_client import SseSubscriptionPool, execute_sse_request
from mcp_server_api_client.ws_client import WsConnectionPool, execute_ws_send_once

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


def _register_http_tools(
    mcp: MCPServer,
    config: ServerConfig,
    session_store: SessionStore,
) -> None:
    @mcp.tool()
    @wrap_tool_errors
    async def http_request(
        url: str,
        method: str = "GET",
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        json: Any = None,
        data: dict[str, Any] | None = None,
        content: str | None = None,
        files: FilesMapping | None = None,
        cookies: dict[str, str] | None = None,
        verify_ssl: bool | None = None,
        follow_redirects: bool | None = None,
        timeout_seconds: float | None = None,
        proxy: str | None = None,
        session: str | None = None,
        max_body_chars: int | None = None,
        extract_path: str | None = None,
        save_to_path: str | None = None,
    ) -> CallToolResult:
        """向任意 HTTP/HTTPS 或 GraphQL 端点发起请求，支持 ApiSession 复用、媒体内联与落盘。

        Args:
            url: 目标完整 URL 或挂载 ApiSession 时的相对路径（放行 localhost 与内网地址）。
            method: HTTP 方法（GET/POST/PUT/PATCH/DELETE/HEAD/OPTIONS 等），默认 GET。
            params: 可选 URL 查询参数键值对。
            headers: 可选请求头键值对（挂载 ApiSession 时按大小写无关浅合并覆盖）。
            json: 可选 JSON 请求体，与 data/content/files 互斥。
            data: 可选表单字典请求体，允许与 files 共存。
            content: 可选原始文本请求体，与 json/data/files 互斥。
            files: 可选 Multipart 上传文件映射（本地路径、路径列表或描述符对象）。
            cookies: 可选单次附加 Cookie 键值对（不污染 ApiSession 持久 CookieJar）。
            verify_ssl: 是否校验 TLS 证书（未传时继承 ApiSession 或默认 True）。
            follow_redirects: 是否自动跟随 3xx 重定向（未传时继承 ApiSession 或默认 True）。
            timeout_seconds: 请求超时秒数（未传时继承 ApiSession 或默认 30.0）。
            proxy: 可选 HTTP/HTTPS 代理 URL（未传时继承 ApiSession 默认配置）。
            session: 可选挂载的 ApiSession 名称，自动注入 base_url/头/Cookie 并持久化 Set-Cookie。
            max_body_chars: 可选文本响应预览截断上限，超出自动落盘。
            extract_path: 可选轻量 JSONPath 表达式，在响应截断前提取局部字段。
            save_to_path: 可选响应落盘路径（支持文件路径或目录自动推断文件名）。

        Returns:
            包含结构化响应元信息（及 <=5MB 光栅图片时的 ImageContent）的 CallToolResult。

        Raises:
            ToolError: 参数/文件校验失败 (`[INVALID_PARAMS]`)、会话缺失 (`[NOT_FOUND]`)、
                TLS 失败 (`[TLS_ERROR]`)、超时 (`[TIMEOUT]`) 或连接失败 (`[CONNECTION_ERROR]`)。
        """
        try:
            spec = HttpRequestSpec(
                url=url,
                method=method,
                params=params,
                headers=headers,
                json_body=json,
                data=data,
                content=content,
                files=files,
                cookies=cookies,
                verify_ssl=verify_ssl,
                follow_redirects=follow_redirects,
                timeout_seconds=timeout_seconds,
                proxy=proxy,
                session=session,
                max_body_chars=max_body_chars,
                extract_path=extract_path,
                save_to_path=save_to_path,
            )
        except ValidationError as exc:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, str(exc)) from exc

        outcome = await execute_http_request(
            config=config,
            spec=spec,
            session_store=session_store,
        )
        return outcome.to_call_tool_result()


def _register_session_tools(mcp: MCPServer, session_store: SessionStore) -> None:
    @mcp.tool()
    @wrap_tool_errors
    async def session_set(
        session: str,
        base_url: str | None = None,
        headers: dict[str, str | None] | None = None,
        cookies: dict[str, str | None] | None = None,
        verify_ssl: bool | None = None,
        follow_redirects: bool | None = None,
        timeout_seconds: float | None = None,
        proxy: str | None = None,
    ) -> ApiSessionSnapshot:
        """创建或增量合并更新命名内存 ApiSession。

        Args:
            session: 会话唯一名称（如 admin-api）。
            base_url: 可选基础地址（传空字符串可清空既有 base_url）。
            headers: 可选默认请求头增量映射（值设为 None 可移除对应旧头）。
            cookies: 可选预置 Cookie 增量映射（值设为 None 可移除对应 Cookie）。
            verify_ssl: 可选默认 TLS 证书校验开关（新建会话默认 True）。
            follow_redirects: 可选默认重定向跟随开关（新建会话默认 True）。
            timeout_seconds: 可选默认超时秒数（新建会话默认 30.0）。
            proxy: 可选默认 HTTP/HTTPS 代理 URL（传空字符串可清空既有 proxy）。

        Returns:
            更新后的 ApiSessionSnapshot 完整快照（含 CookieJar 条目详情）。

        Raises:
            ToolError: 参数非法时抛出 `[INVALID_PARAMS]`。
        """
        try:
            spec = SessionSetSpec(
                session=session,
                base_url=base_url,
                headers=headers,
                cookies=cookies,
                verify_ssl=verify_ssl,
                follow_redirects=follow_redirects,
                timeout_seconds=timeout_seconds,
                proxy=proxy,
            )
        except ValidationError as exc:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, str(exc)) from exc

        return await session_store.set_session(spec)

    @mcp.tool()
    @wrap_tool_errors
    async def session_get(session: str) -> ApiSessionSnapshot:
        """读取指定命名 ApiSession 的完整状态快照（含 CookieJar 详情）。

        Args:
            session: 目标 ApiSession 名称。

        Returns:
            包含基础地址、默认头、网络参数与 CookieJar 详情的 ApiSessionSnapshot。

        Raises:
            ToolError: 会话不存在时抛出 `[NOT_FOUND]`，名称为空时抛出 `[INVALID_PARAMS]`。
        """
        return await session_store.get_session(session)

    @mcp.tool()
    @wrap_tool_errors
    async def session_list() -> SessionListResult:
        """列出当前全部活跃的命名 ApiSession 概览列表。

        Returns:
            包含 sessions 概览数组与总数的 SessionListResult（无会话时返回空列表）。
        """
        return await session_store.list_sessions()

    @mcp.tool()
    @wrap_tool_errors
    async def session_clear(session: str) -> SessionClearResult:
        """幂等清除指定命名 ApiSession，不强行中断已建连的 SSE/WS 连接。

        Args:
            session: 待清理的 ApiSession 名称。

        Returns:
            包含 cleared 与 found 布尔标识的清理结果（不存在时返回 found=False）。

        Raises:
            ToolError: 会话名为空时抛出 `[INVALID_PARAMS]`。
        """
        return await session_store.clear_session(session)


def _register_sse_tools(
    mcp: MCPServer,
    session_store: SessionStore,
    sse_pool: SseSubscriptionPool,
) -> None:
    @mcp.tool()
    @wrap_tool_errors
    async def sse_request(
        url: str,
        method: str = "GET",
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        json: Any = None,
        data: dict[str, Any] | None = None,
        content: str | None = None,
        cookies: dict[str, str] | None = None,
        verify_ssl: bool | None = None,
        follow_redirects: bool | None = None,
        timeout_seconds: float | None = None,
        idle_timeout_seconds: float | None = None,
        max_events: int = 100,
        stop_on_done: bool = True,
        parse_json: bool = False,
        proxy: str | None = None,
        session: str | None = None,
    ) -> SseRequestResult:
        """发起单次限时 SSE 流式请求并聚合返回事件列表（支持 GET 与 POST 请求体）。

        Args:
            url: 目标完整 URL 或挂载 ApiSession 时的相对路径。
            method: HTTP 方法，默认 GET（支持 POST 等）。
            params: 可选 URL 查询参数映射。
            headers: 可选请求头键值对。
            json: 可选 JSON 请求体，与 data/content 互斥。
            data: 可选表单字典请求体，与 json/content 互斥。
            content: 可选原始文本请求体，与 json/data 互斥。
            cookies: 可选单次附加 Cookie 键值对。
            verify_ssl: 是否校验 TLS 证书（未传时继承 ApiSession 或默认 True）。
            follow_redirects: 是否自动跟随 3xx 重定向（未传时继承 ApiSession 或默认 True）。
            timeout_seconds: 总采集超时秒数（未传时继承 ApiSession 或默认 30.0）。
            idle_timeout_seconds: 可选相邻事件空闲间隔超时秒数。
            max_events: 单次最多收集的事件数，默认 100。
            stop_on_done: 遇到 data == '[DONE]' 时是否正常终止收集，默认 True。
            parse_json: 是否将合法 JSON 事件载荷自动解析为对象，默认 False。
            proxy: 可选 HTTP/HTTPS 代理 URL。
            session: 可选挂载的 ApiSession 名称。

        Returns:
            包含事件列表、结束标志与耗时的 SseRequestResult。

        Raises:
            ToolError: 参数非法 (`[INVALID_PARAMS]`)、会话缺失 (`[NOT_FOUND]`) 或
                握手/网络异常 (`[CONNECTION_ERROR]`/`[TLS_ERROR]`/`[TIMEOUT]`) 时抛出。
        """
        try:
            spec = SseRequestSpec(
                url=url,
                method=method,
                params=params,
                headers=headers,
                json_body=json,
                data=data,
                content=content,
                cookies=cookies,
                verify_ssl=verify_ssl,
                follow_redirects=follow_redirects,
                timeout_seconds=timeout_seconds,
                idle_timeout_seconds=idle_timeout_seconds,
                max_events=max_events,
                stop_on_done=stop_on_done,
                parse_json=parse_json,
                proxy=proxy,
                session=session,
            )
        except ValidationError as exc:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, str(exc)) from exc

        return await execute_sse_request(spec=spec, session_store=session_store)

    @mcp.tool()
    @wrap_tool_errors
    async def sse_connect(
        url: str,
        method: str = "GET",
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        json: Any = None,
        data: dict[str, Any] | None = None,
        content: str | None = None,
        cookies: dict[str, str] | None = None,
        verify_ssl: bool | None = None,
        follow_redirects: bool | None = None,
        timeout_seconds: float | None = None,
        proxy: str | None = None,
        session: str | None = None,
    ) -> SseConnectResult:
        """建立受管后台 SseSubscription 长订阅（先验证 HTTP 握手成功后再纳入连接池）。

        Args:
            url: 目标完整 URL 或挂载 ApiSession 时的相对路径。
            method: HTTP 方法，默认 GET（支持 POST 等）。
            params: 可选 URL 查询参数映射。
            headers: 可选请求头键值对。
            json: 可选 JSON 请求体，与 data/content 互斥。
            data: 可选表单字典请求体，与 json/content 互斥。
            content: 可选原始文本请求体，与 json/data 互斥。
            cookies: 可选附加 Cookie 键值对。
            verify_ssl: 是否校验 TLS 证书（未传时继承 ApiSession 或默认 True）。
            follow_redirects: 是否跟随 3xx 重定向（未传时继承 ApiSession 或默认 True）。
            timeout_seconds: 握手超时秒数（未传时继承 ApiSession 或默认 30.0）。
            proxy: 可选代理 URL。
            session: 可选挂载的 ApiSession 名称。

        Returns:
            分配的 sse_id 与握手响应详情。

        Raises:
            ToolError: 池超限 (`[POOL_LIMIT]`)、参数非法 (`[INVALID_PARAMS]`)、
                会话缺失 (`[NOT_FOUND]`) 或握手失败
                (`[CONNECTION_ERROR]`/`[TLS_ERROR]`/`[TIMEOUT]`)。
        """
        try:
            spec = SseBaseRequestSpec(
                url=url,
                method=method,
                params=params,
                headers=headers,
                json_body=json,
                data=data,
                content=content,
                cookies=cookies,
                verify_ssl=verify_ssl,
                follow_redirects=follow_redirects,
                timeout_seconds=timeout_seconds,
                proxy=proxy,
                session=session,
            )
        except ValidationError as exc:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, str(exc)) from exc

        return await sse_pool.connect(spec)

    @mcp.tool()
    @wrap_tool_errors
    async def sse_read_events(
        sse_id: str,
        max_events: int = 50,
        timeout_seconds: float = 2.0,
        since_seq: int | None = None,
        parse_json: bool = False,
    ) -> SseReadEventsResult:
        """从 SseSubscription 环形缓冲按游标增量读取或按 seq 回溯 SSE 事件。

        Args:
            sse_id: 目标 SseSubscription 唯一标识。
            max_events: 单次最多返回事件数，默认 50。
            timeout_seconds: 缓冲为空时的软等待秒数，默认 2.0（传 0 立即非阻塞返回）。
            since_seq: 可选起始回溯序号（不推进内置游标），省略时按游标增量读取。
            parse_json: 是否将合法 JSON data 解析为结构化对象，默认 False。

        Returns:
            包含事件列表、溢出计数 dropped_count、超时与关闭状态的 SseReadEventsResult。

        Raises:
            ToolError: 订阅不存在 (`[NOT_FOUND]`) 或参数非法 (`[INVALID_PARAMS]`) 时抛出。
        """
        return await sse_pool.read_events(
            sse_id=sse_id,
            max_events=max_events,
            timeout_seconds=timeout_seconds,
            since_seq=since_seq,
            parse_json=parse_json,
        )

    @mcp.tool()
    @wrap_tool_errors
    async def sse_list() -> SseListResult:
        """列出当前全部受管 SseSubscription 订阅概览及缓冲统计。

        Returns:
            包含 subscriptions 列表与总数的 SseListResult。
        """
        return await sse_pool.list_subscriptions()

    @mcp.tool()
    @wrap_tool_errors
    async def sse_close(sse_id: str) -> SseCloseResult:
        """幂等关闭指定 SseSubscription 并释放底层流任务。

        Args:
            sse_id: 目标 SseSubscription 唯一标识。

        Returns:
            包含 closed 与 found 布尔标识的关闭结果（不存在时返回 found=False）。

        Raises:
            ToolError: sse_id 为空时抛出 `[INVALID_PARAMS]`。
        """
        return await sse_pool.close_subscription(sse_id)


def _register_ws_tools(
    mcp: MCPServer,
    session_store: SessionStore,
    ws_pool: WsConnectionPool,
) -> None:
    @mcp.tool()
    @wrap_tool_errors
    async def ws_send_once(
        url: str,
        message: Any,
        format: WsPayloadFormat = "text",
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        verify_ssl: bool | None = None,
        timeout_seconds: float | None = None,
        max_messages: int = 1,
        proxy: str | None = None,
        session: str | None = None,
    ) -> WsSendOnceResult:
        """发起一次性 WebSocket 交互：建连、发送单条消息并读取最多 max_messages 条回复后断开。

        Args:
            url: 目标 ws(s):// URL 或挂载 ApiSession 时的相对路径。
            message: 待发送载荷（文本、JSON 对象或 Hex 字节串）。
            format: 发送载荷格式（text、json 或 hex），默认 text。
            params: 可选 URL 查询参数映射。
            headers: 可选握手请求头映射（挂载 ApiSession 时按大小写无关浅合并）。
            cookies: 可选单次临时 Cookie 映射。
            verify_ssl: 是否校验 wss:// TLS 证书（未传时继承 ApiSession 或默认 True）。
            timeout_seconds: 建连与收发等待总超时秒数（未传时继承 ApiSession 或默认 5.0）。
            max_messages: 优雅断开前最多接收的消息条数，默认 1。
            proxy: 可选 HTTP/HTTPS 代理 URL。
            session: 可选挂载的 ApiSession 名称（自动映射 http(s) 到 ws(s)）。

        Returns:
            包含接收消息列表、字节长度与关闭状态的 WsSendOnceResult。

        Raises:
            ToolError: 参数非法 (`[INVALID_PARAMS]`)、会话缺失 (`[NOT_FOUND]`) 或
                建连/握手异常 (`[CONNECTION_ERROR]`/`[TLS_ERROR]`/`[TIMEOUT]`) 时抛出。
        """
        try:
            spec = WsSendOnceSpec(
                url=url,
                message=message,
                format=format,
                params=params,
                headers=headers,
                cookies=cookies,
                verify_ssl=verify_ssl,
                timeout_seconds=timeout_seconds,
                max_messages=max_messages,
                proxy=proxy,
                session=session,
            )
        except ValidationError as exc:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, str(exc)) from exc

        return await execute_ws_send_once(spec=spec, session_store=session_store)

    @mcp.tool()
    @wrap_tool_errors
    async def ws_connect(
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        verify_ssl: bool | None = None,
        timeout_seconds: float | None = None,
        proxy: str | None = None,
        session: str | None = None,
    ) -> WsConnectResult:
        """建立受管后台 WsConnection 全双工长连接，握手成功后分配 ws_id。

        Args:
            url: 目标 ws(s):// URL 或挂载 ApiSession 时的相对路径。
            params: 可选 URL 查询参数映射。
            headers: 可选握手请求头映射（挂载 ApiSession 时按大小写无关浅合并）。
            cookies: 可选单次临时 Cookie 映射。
            verify_ssl: 是否校验 wss:// TLS 证书（未传时继承 ApiSession 或默认 True）。
            timeout_seconds: 握手与写操作超时秒数（未传时继承 ApiSession 或默认 30.0）。
            proxy: 可选 HTTP/HTTPS 代理 URL。
            session: 可选挂载的 ApiSession 名称（自动映射 http(s) 到 ws(s)）。

        Returns:
            包含唯一 ws_id 与握手响应信息的 WsConnectResult。

        Raises:
            ToolError: 池超限 (`[POOL_LIMIT]`)、参数非法 (`[INVALID_PARAMS]`)、
                会话缺失 (`[NOT_FOUND]`) 或握手失败
                (`[CONNECTION_ERROR]`/`[TLS_ERROR]`/`[TIMEOUT]`)。
        """
        try:
            spec = WsBaseTargetSpec(
                url=url,
                params=params,
                headers=headers,
                cookies=cookies,
                verify_ssl=verify_ssl,
                timeout_seconds=timeout_seconds,
                proxy=proxy,
                session=session,
            )
        except ValidationError as exc:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, str(exc)) from exc

        return await ws_pool.connect(spec)

    @mcp.tool()
    @wrap_tool_errors
    async def ws_send(
        ws_id: str,
        message: Any,
        format: WsPayloadFormat = "text",
    ) -> WsSendResult:
        """向受管后台 WsConnection 发送单条文本、JSON 或二进制 Hex 消息帧。

        Args:
            ws_id: 目标 WsConnection 唯一标识。
            message: 待发送载荷（文本、JSON 对象或 Hex 字节串）。
            format: 载荷格式（text、json 或 hex），默认 text。

        Returns:
            包含发送格式与有效字节长度的 WsSendResult。

        Raises:
            ToolError: 连接不存在 (`[NOT_FOUND]`)、参数/Hex 非法 (`[INVALID_PARAMS]`) 或
                对端已断开/发送超时 (`[CONNECTION_ERROR]`/`[TIMEOUT]`)。
        """
        return await ws_pool.send_message(ws_id=ws_id, message=message, fmt=format)

    @mcp.tool()
    @wrap_tool_errors
    async def ws_recv(
        ws_id: str,
        max_messages: int = 50,
        timeout_seconds: float = 5.0,
        since_seq: int | None = None,
    ) -> WsRecvResult:
        """从 WsConnection 环形缓冲按游标增量读取或按 seq 回放接收到的消息帧。

        Args:
            ws_id: 目标 WsConnection 唯一标识。
            max_messages: 单次最多返回消息条数，默认 50。
            timeout_seconds: 缓冲为空时的软等待秒数，默认 5.0（传 0 立即非阻塞排空）。
            since_seq: 可选起始回溯序号（不推进内置游标）；省略时推进内置游标。

        Returns:
            包含消息列表、溢出计数 dropped_count、超时与对端关闭状态码的 WsRecvResult。

        Raises:
            ToolError: 连接不存在 (`[NOT_FOUND]`) 或参数非法 (`[INVALID_PARAMS]`)。
        """
        return await ws_pool.recv_messages(
            ws_id=ws_id,
            max_messages=max_messages,
            timeout_seconds=timeout_seconds,
            since_seq=since_seq,
        )

    @mcp.tool()
    @wrap_tool_errors
    async def ws_list() -> WsListResult:
        """列出当前全部受管 WsConnection 连接概览及缓冲统计。

        Returns:
            包含 connections 列表与总数的 WsListResult。
        """
        return await ws_pool.list_connections()

    @mcp.tool()
    @wrap_tool_errors
    async def ws_close(ws_id: str) -> WsCloseResult:
        """幂等关闭指定 WsConnection 并释放底层连接与后台接收协程。

        Args:
            ws_id: 目标 WsConnection 唯一标识。

        Returns:
            包含 closed 与 found 布尔标识的关闭结果（不存在时返回 found=False）。

        Raises:
            ToolError: ws_id 为空时抛出 `[INVALID_PARAMS]`。
        """
        return await ws_pool.close_connection(ws_id)


def create_mcp_server(
    name: str = SERVER_NAME,
    config: ServerConfig | None = None,
    lifecycle: LifecycleManager | None = None,
) -> MCPServer:
    """构建并初始化 MCPServer 服务实例，注册工具并挂载生命周期钩子。

    Args:
        name: MCP 服务实例名称，默认为 mcp-server-api-client。
        config: 可选运行时配置对象；未传入时回落至默认 ServerConfig。
        lifecycle: 可选生命周期清理管理器，供有状态注册表在退出时释放资源。

    Returns:
        已配置工具与生命周期上下文的 MCPServer 实例。
    """
    active_config = config if config is not None else ServerConfig()
    active_lifecycle = lifecycle if lifecycle is not None else LifecycleManager()
    session_store = SessionStore()
    sse_pool = SseSubscriptionPool(config=active_config, session_store=session_store)
    ws_pool = WsConnectionPool(config=active_config, session_store=session_store)
    active_lifecycle.register(ws_pool.close_all)
    active_lifecycle.register(sse_pool.close_all)
    active_lifecycle.register(session_store.clear_all)

    @asynccontextmanager
    async def _lifespan(_server: MCPServer[Any]) -> AsyncIterator[dict[str, Any]]:
        try:
            yield {
                "config": active_config,
                "lifecycle": active_lifecycle,
                "session_store": session_store,
                "sse_pool": sse_pool,
                "ws_pool": ws_pool,
            }
        finally:
            await active_lifecycle.aclose()

    mcp = MCPServer(
        name=name,
        instructions=SERVER_INSTRUCTIONS,
        version=__version__,
        lifespan=_lifespan,
    )
    _register_http_tools(mcp, active_config, session_store)
    _register_session_tools(mcp, session_store)
    _register_sse_tools(mcp, session_store, sse_pool)
    _register_ws_tools(mcp, session_store, ws_pool)
    return mcp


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
