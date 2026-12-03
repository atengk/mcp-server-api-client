"""WebSocket 一次性短交互与 WsConnection 后台全双工连接池模块。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx
import websockets.asyncio.client as ws_client
import websockets.exceptions as ws_exc

from mcp_server_api_client.config import ServerConfig
from mcp_server_api_client.errors import ApiClientError, ErrorCode
from mcp_server_api_client.http_client import has_ssl_cause, merge_cookie_headers
from mcp_server_api_client.response_handler import headers_to_dict
from mcp_server_api_client.ring_buffer import SequenceRingBuffer
from mcp_server_api_client.schemas import (
    WsBaseTargetSpec,
    WsCloseResult,
    WsConnectionSummary,
    WsConnectResult,
    WsListResult,
    WsMessageItem,
    WsPayloadFormat,
    WsRecvResult,
    WsSendOnceResult,
    WsSendOnceSpec,
    WsSendResult,
    validate_positive_timeout,
)
from mcp_server_api_client.session_store import ResolvedRequestContext, SessionStore

logger = logging.getLogger(__name__)


def _ws_url_to_http_url(ws_url: str) -> str:
    parsed = urlparse(ws_url)
    scheme = parsed.scheme.lower()
    if scheme == "wss":
        return parsed._replace(scheme="https").geturl()
    return parsed._replace(scheme="http").geturl()


def _append_query_params(url: str, params: dict[str, Any] | None) -> str:
    if not params:
        return url
    return str(httpx.URL(url).copy_merge_params(params))


def encode_ws_payload(message: Any, fmt: WsPayloadFormat) -> tuple[str | bytes, int]:
    """将待发送消息按照指定 format 编码为文本帧或二进制字节帧。

    Args:
        message: 待发送载荷。
        fmt: 载荷格式（text、json 或 hex）。

    Returns:
        (WebSocket 发送负载, 有效字节长度) 二元组。

    Raises:
        ApiClientError: 格式与消息类型不匹配、JSON 序列化失败或 Hex 非法时抛出 `[INVALID_PARAMS]`。
    """
    if fmt == "text":
        if not isinstance(message, str):
            raise ApiClientError(ErrorCode.INVALID_PARAMS, "format='text' 仅支持字符串消息")
        return message, len(message.encode("utf-8"))

    if fmt == "json":
        try:
            serialized = json.dumps(message, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise ApiClientError(
                ErrorCode.INVALID_PARAMS,
                f"format='json' 消息 JSON 序列化失败: {exc}",
            ) from exc
        return serialized, len(serialized.encode("utf-8"))

    if not isinstance(message, str):
        raise ApiClientError(ErrorCode.INVALID_PARAMS, "format='hex' 要求 message 为十六进制字符串")
    try:
        raw = bytes.fromhex(message)
    except ValueError as exc:
        raise ApiClientError(ErrorCode.INVALID_PARAMS, f"非法的 Hex 字节串: {message!r}") from exc
    return raw, len(raw)


def decode_ws_frame(seq: int, raw: str | bytes) -> WsMessageItem:
    """将接收到的原始 WebSocket 帧封装为携带序号与类型标签的 WsMessageItem。

    Args:
        seq: 单调递增消息序号。
        raw: websockets.recv() 返回的原始 str 或 bytes。

    Returns:
        格式化后的 WsMessageItem 实例（二进制帧自动转为小写 Hex）。
    """
    if isinstance(raw, bytes):
        return WsMessageItem(
            seq=seq,
            frame_type="binary",
            data=raw.hex(),
            byte_length=len(raw),
        )
    return WsMessageItem(
        seq=seq,
        frame_type="text",
        data=raw,
        byte_length=len(raw.encode("utf-8")),
    )


def _build_ws_connect_kwargs(
    target_ws_url: str,
    ctx: ResolvedRequestContext,
    headers: dict[str, str] | None,
    *,
    open_timeout: float,
) -> dict[str, Any]:
    proxy_opt: str | bool | None = (
        None if ctx.force_direct else (ctx.proxy if ctx.proxy is not None else True)
    )
    kwargs: dict[str, Any] = {
        "open_timeout": open_timeout,
        "close_timeout": min(ctx.timeout_seconds, 5.0),
        "proxy": proxy_opt,
    }
    if headers:
        kwargs["additional_headers"] = headers
    if urlparse(target_ws_url).scheme.lower() == "wss" and not ctx.verify_ssl:
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
        kwargs["ssl"] = ssl_ctx
    return kwargs


def _extract_ws_response_headers(
    ws: ws_client.ClientConnection,
) -> tuple[int | None, dict[str, str | list[str]]]:
    resp = getattr(ws, "response", None)
    if resp is None:
        return None, {}
    return resp.status_code, headers_to_dict(httpx.Headers(list(resp.headers.raw_items())))


def translate_ws_error(exc: Exception, timeout_seconds: float) -> ApiClientError:
    """将 websockets / SSL / OS 传输异常映射为标准领域 ApiClientError。

    Args:
        exc: 底层 WebSocket 建连或传输异常。
        timeout_seconds: 当前操作生效的超时秒数。

    Returns:
        携带对应 ErrorCode 与中文诊断描述的 ApiClientError。
    """
    if has_ssl_cause(exc):
        return ApiClientError(ErrorCode.TLS_ERROR, f"WebSocket TLS 校验或握手失败: {exc}")
    if isinstance(exc, TimeoutError):
        return ApiClientError(
            ErrorCode.TIMEOUT,
            f"WebSocket 连接或握手超时 (timeout={timeout_seconds}s): {exc}",
        )
    if isinstance(exc, (ws_exc.InvalidURI, ValueError, UnicodeEncodeError)):
        return ApiClientError(ErrorCode.INVALID_PARAMS, f"WebSocket 请求 URL 或配置非法: {exc}")
    if isinstance(exc, ws_exc.InvalidStatus):
        status = exc.response.status_code
        body_snippet = ""
        if getattr(exc.response, "body", None):
            body_snippet = exc.response.body[:512].decode("utf-8", errors="replace").strip()
        suffix = f": {body_snippet}" if body_snippet else ""
        return ApiClientError(
            ErrorCode.CONNECTION_ERROR,
            f"WebSocket 握手失败: HTTP {status}{suffix}",
        )
    return ApiClientError(ErrorCode.CONNECTION_ERROR, f"WebSocket 连接或通信异常: {exc}")


@dataclass(frozen=True, slots=True)
class _OpenedWsConnection:
    ws: ws_client.ClientConnection
    url: str
    status_code: int | None
    headers: dict[str, str | list[str]]


async def _open_ws_connection(
    *,
    spec: WsBaseTargetSpec,
    ctx: ResolvedRequestContext,
    open_timeout: float,
) -> _OpenedWsConnection:
    target_ws_url = _append_query_params(ctx.url, spec.params)
    headers = merge_cookie_headers(
        headers=ctx.headers,
        cookie_jar=ctx.cookie_jar,
        probe_url=_ws_url_to_http_url(target_ws_url),
        cookies=spec.cookies,
        force_cookie_header=True,
    )
    connect_kwargs = _build_ws_connect_kwargs(
        target_ws_url,
        ctx,
        headers,
        open_timeout=open_timeout,
    )

    try:
        ws = await ws_client.connect(target_ws_url, **connect_kwargs)
    except (
        ws_exc.WebSocketException,
        OSError,
        TimeoutError,
        ValueError,
        UnicodeEncodeError,
    ) as exc:
        raise translate_ws_error(exc, ctx.timeout_seconds) from exc

    status_code, resp_headers = _extract_ws_response_headers(ws)
    return _OpenedWsConnection(
        ws=ws,
        url=target_ws_url,
        status_code=status_code,
        headers=resp_headers,
    )


async def _close_ws_quietly(ws: ws_client.ClientConnection) -> None:
    try:
        await ws.close()
    except (ws_exc.WebSocketException, OSError, RuntimeError, TimeoutError) as exc:
        logger.debug("关闭 WebSocket 连接时捕获非致命异常: %s", exc)


async def _await_cancelled_task(task: asyncio.Task[Any]) -> None:
    try:
        await task
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling() > 0:
            raise
    except Exception as exc:
        logger.warning("关闭 WsConnection 后台任务时捕获异常: %s", exc)


async def execute_ws_send_once(
    *,
    spec: WsSendOnceSpec,
    session_store: SessionStore,
) -> WsSendOnceResult:
    """发起一次性 WebSocket 交互：建连、发送单条消息、接收预期条数回复后优雅断开。

    Args:
        spec: 经 Pydantic v2 校验的一次性交互规格模型。
        session_store: ApiSession 会话注册表。

    Returns:
        包含消息列表、字节长度、关闭信息及耗时的 WsSendOnceResult。

    Raises:
        ApiClientError: 参数非法、会话不存在、TLS 失败、握手拒连或建连/发送超时时抛出。
    """
    payload, sent_bytes = encode_ws_payload(spec.message, spec.format)
    ctx = await session_store.resolve_ws_context(spec, default_timeout_seconds=5.0)
    messages: list[WsMessageItem] = []
    timed_out = False
    closed = False
    close_code: int | None = None
    close_reason: str | None = None

    start = time.perf_counter()
    deadline = time.monotonic() + ctx.timeout_seconds
    opened = await _open_ws_connection(
        spec=spec,
        ctx=ctx,
        open_timeout=ctx.timeout_seconds,
    )

    try:
        remaining_send = deadline - time.monotonic()
        if remaining_send <= 0:
            raise ApiClientError(
                ErrorCode.TIMEOUT,
                f"WebSocket 总超时耗尽 (timeout={ctx.timeout_seconds}s)",
            )
        try:
            await asyncio.wait_for(opened.ws.send(payload), timeout=remaining_send)
        except ws_exc.ConnectionClosed as cc:
            if cc.rcvd is None:
                raise
            closed = True
            close_code = cc.rcvd.code
            close_reason = cc.rcvd.reason

        for seq in range(1, spec.max_messages + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                raw = await asyncio.wait_for(opened.ws.recv(), timeout=remaining)
            except TimeoutError:
                timed_out = True
                break
            except ws_exc.ConnectionClosed as cc:
                closed = True
                close_code = cc.rcvd.code if cc.rcvd is not None else opened.ws.close_code
                close_reason = cc.rcvd.reason if cc.rcvd is not None else opened.ws.close_reason
                break
            messages.append(decode_ws_frame(seq, raw))
    except (ws_exc.WebSocketException, OSError, TimeoutError) as exc:
        raise translate_ws_error(exc, ctx.timeout_seconds) from exc
    finally:
        await _close_ws_quietly(opened.ws)

    elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
    return WsSendOnceResult(
        url=opened.url,
        status_code=opened.status_code,
        headers=opened.headers,
        sent_format=spec.format,
        sent_bytes=sent_bytes,
        messages=messages,
        timed_out=timed_out,
        closed=closed,
        close_code=close_code,
        close_reason=close_reason,
        elapsed_ms=elapsed_ms,
    )


@dataclass(slots=True)
class _WsConnection:
    ws_id: str
    url: str
    session: str | None
    ws: ws_client.ClientConnection
    ring_buffer: SequenceRingBuffer[str | bytes]
    timeout_seconds: float
    last_active_at: float = field(default_factory=time.monotonic)
    active_readers: int = 0
    closed: bool = False
    close_code: int | None = None
    close_reason: str | None = None
    task: asyncio.Task[None] | None = None


class WsConnectionPool:
    """受管的后台 WsConnection 全双工连接池，支持并发收发、环形缓冲与空闲自动回收。"""

    def __init__(self, config: ServerConfig, session_store: SessionStore) -> None:
        """初始化 WsConnection 后台连接池。

        Args:
            config: 服务端运行配置（控制连接上限、环形缓冲容量与空闲回收超时）。
            session_store: ApiSession 会话注册表，用于解析鉴权与 Cookie 上下文。
        """
        self._config = config
        self._session_store = session_store
        self._lock = asyncio.Lock()
        self._connections: dict[str, _WsConnection] = {}
        self._pending_connects = 0
        self._closed = False
        self._reaper_task: asyncio.Task[None] | None = None

    def _ensure_reaper_started(self) -> None:
        if self._closed or (self._reaper_task is not None and not self._reaper_task.done()):
            return
        self._reaper_task = asyncio.create_task(self._reaper_loop())

    async def _reaper_loop(self) -> None:
        interval = max(0.05, min(self._config.idle_timeout_seconds / 2.0, 5.0))
        try:
            while True:
                await asyncio.sleep(interval)
                await self._reap_expired()
        except asyncio.CancelledError:
            return

    async def _reap_expired(self) -> None:
        now = time.monotonic()
        expired: list[_WsConnection] = []
        async with self._lock:
            expired_ids = [
                wid
                for wid, conn in self._connections.items()
                if (
                    conn.active_readers == 0
                    and now - conn.last_active_at >= self._config.idle_timeout_seconds
                )
            ]
            for wid in expired_ids:
                expired.append(self._connections.pop(wid))
        await self._shutdown_connections(expired)

    async def _shutdown_connections(self, conns: list[_WsConnection]) -> None:
        for conn in conns:
            await _close_ws_quietly(conn.ws)
            if conn.task is not None and not conn.task.done():
                conn.task.cancel()
        for conn in conns:
            if conn.task is not None:
                await _await_cancelled_task(conn.task)

    async def connect(self, spec: WsBaseTargetSpec) -> WsConnectResult:
        """建立受管全双工 WebSocket 长连接并启动后台接收协程。

        Args:
            spec: 经校验的 WebSocket 建连规格模型。

        Returns:
            包含唯一 ws_id 与握手响应信息的 WsConnectResult。

        Raises:
            ApiClientError: 连接池已关闭/超限 (`[CONNECTION_ERROR]`/`[POOL_LIMIT]`)、
                会话缺失 (`[NOT_FOUND]`) 或握手失败
                (`[CONNECTION_ERROR]`/`[TLS_ERROR]`/`[TIMEOUT]`)。
        """
        await self._reap_expired()
        ctx = await self._session_store.resolve_ws_context(spec, default_timeout_seconds=30.0)

        async with self._lock:
            if self._closed:
                raise ApiClientError(ErrorCode.CONNECTION_ERROR, "WsConnectionPool 已关闭")
            active_and_pending = len(self._connections) + self._pending_connects
            if active_and_pending >= self._config.max_ws_connections:
                raise ApiClientError(
                    ErrorCode.POOL_LIMIT,
                    f"WsConnection 数量已达上限 ({self._config.max_ws_connections})",
                )
            self._pending_connects += 1

        try:
            opened = await _open_ws_connection(
                spec=spec,
                ctx=ctx,
                open_timeout=ctx.timeout_seconds,
            )
            ws_id = f"ws-{uuid.uuid4().hex[:12]}"
            ring_buffer: SequenceRingBuffer[str | bytes] = SequenceRingBuffer(
                capacity=self._config.ring_buffer_size
            )
            conn = _WsConnection(
                ws_id=ws_id,
                url=opened.url,
                session=spec.session,
                ws=opened.ws,
                ring_buffer=ring_buffer,
                timeout_seconds=ctx.timeout_seconds,
            )

            rejected_after_close = False
            async with self._lock:
                if self._closed:
                    rejected_after_close = True
                else:
                    conn.task = asyncio.create_task(self._run_reader(conn))
                    self._connections[ws_id] = conn
                    self._ensure_reaper_started()

            if rejected_after_close:
                await _close_ws_quietly(opened.ws)
                raise ApiClientError(
                    ErrorCode.CONNECTION_ERROR,
                    "WsConnectionPool 已关闭，取消新建立的 WsConnection",
                )

            return WsConnectResult(
                ws_id=ws_id,
                url=opened.url,
                status_code=opened.status_code,
                headers=opened.headers,
                session=spec.session,
            )
        finally:
            # 单线程事件循环下无 await 的同步递减不可被打断，避免取消时泄漏预占配额
            self._pending_connects = max(0, self._pending_connects - 1)

    async def _run_reader(self, conn: _WsConnection) -> None:
        stream_error: str | None = None
        try:
            async for raw in conn.ws:
                conn.last_active_at = time.monotonic()
                await conn.ring_buffer.push(raw)
        except ws_exc.ConnectionClosed as cc:
            conn.close_code = cc.rcvd.code if cc.rcvd is not None else conn.ws.close_code
            conn.close_reason = cc.rcvd.reason if cc.rcvd is not None else conn.ws.close_reason
            if cc.rcvd is None:
                stream_error = str(cc)
        except (ws_exc.WebSocketException, OSError, TimeoutError) as exc:
            stream_error = str(translate_ws_error(exc, conn.timeout_seconds))
        except asyncio.CancelledError:
            stream_error = "closed"
            raise
        finally:
            conn.closed = True
            if conn.close_code is None:
                conn.close_code = conn.ws.close_code
            if conn.close_reason is None:
                conn.close_reason = conn.ws.close_reason
            # 必须在 mark_closed 唤醒阻塞读取方之前写入 close_code/close_reason，保证结果完整
            await conn.ring_buffer.mark_closed(error=stream_error)
            await _close_ws_quietly(conn.ws)

    async def send_message(
        self,
        *,
        ws_id: str,
        message: Any,
        fmt: WsPayloadFormat = "text",
    ) -> WsSendResult:
        """向指定活跃 WsConnection 发送单条文本、JSON 或二进制 Hex 帧。

        Args:
            ws_id: 目标 WsConnection 唯一标识。
            message: 待发送载荷。
            fmt: 载荷格式（text、json 或 hex）。

        Returns:
            包含发送格式与字节长度的 WsSendResult。

        Raises:
            ApiClientError: 连接不存在 (`[NOT_FOUND]`)、参数非法 (`[INVALID_PARAMS]`) 或
                连接已关闭/超时 (`[CONNECTION_ERROR]`/`[TIMEOUT]`) 时抛出。
        """
        cleaned_id = ws_id.strip()
        if not cleaned_id:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, "ws_id 不能为空")
        payload, sent_bytes = encode_ws_payload(message, fmt)

        async with self._lock:
            conn = self._connections.get(cleaned_id)
            if conn is None:
                raise ApiClientError(
                    ErrorCode.NOT_FOUND,
                    f"WsConnection {cleaned_id!r} 不存在",
                )
            if conn.closed:
                raise ApiClientError(
                    ErrorCode.CONNECTION_ERROR,
                    f"WsConnection {cleaned_id!r} 已关闭 "
                    f"(code={conn.close_code}, reason={conn.close_reason!r})",
                )
            conn.last_active_at = time.monotonic()

        try:
            await asyncio.wait_for(conn.ws.send(payload), timeout=conn.timeout_seconds)
        except TimeoutError as exc:
            raise ApiClientError(
                ErrorCode.TIMEOUT,
                f"WebSocket 发送超时 (timeout={conn.timeout_seconds}s)",
            ) from exc
        except ws_exc.ConnectionClosed as cc:
            code = cc.rcvd.code if cc.rcvd is not None else conn.ws.close_code
            reason = cc.rcvd.reason if cc.rcvd is not None else conn.ws.close_reason
            raise ApiClientError(
                ErrorCode.CONNECTION_ERROR,
                f"WsConnection {cleaned_id!r} 已断开 (code={code}, reason={reason!r})",
            ) from cc
        except (ws_exc.WebSocketException, OSError) as exc:
            raise translate_ws_error(exc, conn.timeout_seconds) from exc

        conn.last_active_at = time.monotonic()
        return WsSendResult(ws_id=cleaned_id, sent_format=fmt, sent_bytes=sent_bytes)

    async def recv_messages(
        self,
        *,
        ws_id: str,
        max_messages: int = 50,
        timeout_seconds: float = 5.0,
        since_seq: int | None = None,
    ) -> WsRecvResult:
        """从指定 WsConnection 环形缓冲增量读取或按 seq 回放接收消息，超时返回 timed_out=True。

        Args:
            ws_id: 目标 WsConnection 唯一标识。
            max_messages: 单次最多返回消息条数（>= 1）。
            timeout_seconds: 缓冲为空时的软等待秒数（默认 5.0，0 表示非阻塞排空）。
            since_seq: 可选起始回溯序号（不推进内置游标）。

        Returns:
            包含消息列表、溢出计数、超时状态与对端关闭码/原因的 WsRecvResult。

        Raises:
            ApiClientError: 连接不存在 (`[NOT_FOUND]`) 或参数非法 (`[INVALID_PARAMS]`) 时抛出。
        """
        cleaned_id = ws_id.strip()
        if not cleaned_id:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, "ws_id 不能为空")
        if max_messages < 1:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, "max_messages 必须大于等于 1")
        try:
            validate_positive_timeout(timeout_seconds, allow_zero=True)
        except ValueError as exc:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, str(exc)) from exc
        if since_seq is not None and since_seq < 0:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, "since_seq 不能为负数")

        async with self._lock:
            conn = self._connections.get(cleaned_id)
            if conn is None:
                raise ApiClientError(
                    ErrorCode.NOT_FOUND,
                    f"WsConnection {cleaned_id!r} 不存在",
                )
            conn.active_readers += 1
            conn.last_active_at = time.monotonic()

        try:
            batch = await conn.ring_buffer.read(
                since_seq=since_seq,
                limit=max_messages,
                timeout_seconds=timeout_seconds,
            )
        finally:
            conn.last_active_at = time.monotonic()
            conn.active_readers = max(0, conn.active_readers - 1)

        formatted = [decode_ws_frame(item.seq, item.value) for item in batch.items]
        close_code = conn.close_code if batch.closed else None
        close_reason = conn.close_reason if batch.closed else None
        return WsRecvResult(
            ws_id=cleaned_id,
            messages=formatted,
            dropped_count=batch.dropped_count,
            timed_out=batch.timed_out,
            closed=batch.closed,
            close_code=close_code,
            close_reason=close_reason,
            error=batch.error,
        )

    async def list_connections(self) -> WsListResult:
        """列出当前全部受管 WsConnection 连接状态与缓冲概览。

        Returns:
            包含连接摘要列表与总数的 WsListResult（无连接时返回空列表）。
        """
        await self._reap_expired()
        now = time.monotonic()
        async with self._lock:
            conns = list(self._connections.values())

        summaries: list[WsConnectionSummary] = []
        for conn in conns:
            stats = await conn.ring_buffer.snapshot_stats()
            summaries.append(
                WsConnectionSummary(
                    ws_id=conn.ws_id,
                    url=conn.url,
                    session=conn.session,
                    closed=stats.closed,
                    close_code=conn.close_code if stats.closed else None,
                    close_reason=conn.close_reason if stats.closed else None,
                    error=stats.error,
                    buffered_count=stats.buffered_count,
                    unread_count=stats.unread_count,
                    dropped_count=stats.total_dropped,
                    last_seq=stats.last_seq,
                    idle_seconds=round(max(0.0, now - conn.last_active_at), 2),
                )
            )
        return WsListResult(connections=summaries, total=len(summaries))

    async def close_connection(self, ws_id: str) -> WsCloseResult:
        """幂等关闭指定 WsConnection 并释放底层连接与后台读协程。

        Args:
            ws_id: 目标 WsConnection 唯一标识。

        Returns:
            包含 closed 与 found 状态的 WsCloseResult（不存在时返回 found=False）。

        Raises:
            ApiClientError: ws_id 为空时抛出 `[INVALID_PARAMS]`。
        """
        cleaned_id = ws_id.strip()
        if not cleaned_id:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, "ws_id 不能为空")

        async with self._lock:
            conn = self._connections.pop(cleaned_id, None)
        if conn is None:
            return WsCloseResult(ws_id=cleaned_id, closed=False, found=False)

        await self._shutdown_connections([conn])
        return WsCloseResult(ws_id=cleaned_id, closed=True, found=True)

    async def close_all(self) -> None:
        """服务退出时优雅停止后台空闲回收协程并关闭全部受管 WsConnection。"""
        async with self._lock:
            self._closed = True
            reaper = self._reaper_task
            self._reaper_task = None
            conns = list(self._connections.values())
            self._connections.clear()

        if reaper is not None and not reaper.done():
            reaper.cancel()
            await _await_cancelled_task(reaper)
        await self._shutdown_connections(conns)
