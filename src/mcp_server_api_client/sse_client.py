"""SSE (Server-Sent Events) 解析器、单次流请求与 SseSubscription 后台缓冲池模块。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import asyncio
import codecs
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx

from mcp_server_api_client.config import ServerConfig
from mcp_server_api_client.errors import ApiClientError, ErrorCode
from mcp_server_api_client.http_client import (
    build_async_client_kwargs,
    build_effective_headers,
    translate_httpx_error,
)
from mcp_server_api_client.response_handler import headers_to_dict, parse_media_type
from mcp_server_api_client.ring_buffer import SequenceRingBuffer
from mcp_server_api_client.schemas import (
    SseBaseRequestSpec,
    SseCloseResult,
    SseConnectResult,
    SseEventItem,
    SseListResult,
    SseReadEventsResult,
    SseRequestResult,
    SseRequestSpec,
    SseSubscriptionSummary,
    validate_positive_timeout,
)
from mcp_server_api_client.session_store import ResolvedRequestContext, SessionStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _RawSseEvent:
    event: str
    data: str
    event_id: str | None


class _SseStreamParser:
    """遵循 W3C Server-Sent Events 规范的增量行级解析器。"""

    def __init__(self) -> None:
        self._buffer = ""
        self._pending_cr = False
        self._saw_start = False
        self._data_lines: list[str] = []
        self._event_type: str | None = None
        self._last_event_id: str | None = None

    def _consume_line(self, line: str) -> _RawSseEvent | None:
        # 1. 空行触发事件派发（仅当累积了 data: 行时派发）
        if line == "":
            if not self._data_lines:
                self._event_type = None
                return None
            event = _RawSseEvent(
                event=self._event_type if self._event_type else "message",
                data="\n".join(self._data_lines),
                event_id=self._last_event_id,
            )
            self._data_lines = []
            self._event_type = None
            return event

        # 2. 冒号开头为保活注释行，按规范忽略
        if line.startswith(":"):
            return None

        if ":" in line:
            field_name, raw_value = line.split(":", 1)
            value = raw_value[1:] if raw_value.startswith(" ") else raw_value
        else:
            field_name, value = line, ""

        if field_name == "data":
            self._data_lines.append(value)
        elif field_name == "event":
            self._event_type = value
        elif field_name == "id" and "\x00" not in value:
            self._last_event_id = value

        return None

    def feed_text(self, chunk: str) -> list[_RawSseEvent]:
        """喂入增量文本分片并解析出完整的 SSE 事件列表。"""
        if not chunk:
            return []

        text = chunk
        if not self._saw_start:
            self._saw_start = True
            if text.startswith("\ufeff"):
                text = text[1:]

        if self._pending_cr:
            self._pending_cr = False
            if text.startswith("\n"):
                text = text[1:]

        if not text:
            return []

        # 孤立末尾 \r 立即视作换行并在下个分片吞掉可能拆分的配对 \n，避免 EOF 或后续块丢空行
        self._pending_cr = text.endswith("\r")
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        self._buffer += normalized

        events: list[_RawSseEvent] = []
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            parsed = self._consume_line(line)
            if parsed is not None:
                events.append(parsed)
        return events


def _format_event(seq: int, raw: _RawSseEvent, *, parse_json: bool) -> SseEventItem:
    payload: Any = raw.data
    if parse_json:
        try:
            payload = json.loads(raw.data)
        except json.JSONDecodeError:
            # 非法 JSON（如 [DONE] 或纯文本心跳）安全回落为原始字符串
            payload = raw.data
    return SseEventItem(
        seq=seq,
        id=raw.event_id,
        event=raw.event,
        data=payload,
    )


def _with_sse_accept(headers: dict[str, str] | None) -> dict[str, str]:
    merged = dict(headers) if headers is not None else {}
    if not any(k.lower() == "accept" for k in merged):
        merged["Accept"] = "text/event-stream"
    return merged


async def _read_error_snippet(response: httpx.Response, max_bytes: int = 2048) -> str:
    collected = bytearray()
    async for chunk in response.aiter_bytes():
        collected.extend(chunk)
        if len(collected) >= max_bytes:
            break
    return bytes(collected[:max_bytes]).decode("utf-8", errors="replace").strip()


async def _validate_sse_handshake(response: httpx.Response) -> None:
    if response.status_code >= 400:
        snippet = await _read_error_snippet(response)
        detail = f": {snippet}" if snippet else ""
        raise ApiClientError(
            ErrorCode.CONNECTION_ERROR,
            f"SSE 握手失败: HTTP {response.status_code} {response.reason_phrase}{detail}",
        )
    media_type = parse_media_type(response.headers.get("content-type"))
    if media_type is not None and media_type != "text/event-stream":
        snippet = await _read_error_snippet(response)
        detail = f": {snippet}" if snippet else ""
        raise ApiClientError(
            ErrorCode.CONNECTION_ERROR,
            f"服务端响应非 SSE 流 (Content-Type={media_type}){detail}",
        )


@asynccontextmanager
async def _open_sse_stream(
    spec: SseBaseRequestSpec,
    ctx: ResolvedRequestContext,
    session_store: SessionStore,
) -> AsyncIterator[httpx.Response]:
    """打开并校验带握手超时的异步 SSE 响应流，同时统一回写 Cookie 与映射异常。"""
    client_kwargs = build_async_client_kwargs(ctx, use_read_timeout=False)
    req_content = spec.content.encode("utf-8") if spec.content is not None else None
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            req_headers = _with_sse_accept(
                build_effective_headers(client, ctx, spec.method, spec.params, spec.cookies)
            )
            async with AsyncExitStack() as stack:
                try:
                    async with asyncio.timeout(ctx.timeout_seconds):
                        response = await stack.enter_async_context(
                            client.stream(
                                method=spec.method,
                                url=ctx.url,
                                params=spec.params,
                                headers=req_headers,
                                json=spec.json_body,
                                data=spec.data,
                                content=req_content,
                            )
                        )
                        await _validate_sse_handshake(response)
                        if spec.session is not None and ctx.cookie_jar is not None:
                            await session_store.sync_response_cookies(
                                spec.session,
                                ctx.initial_cookie_keys,
                                client.cookies,
                            )
                except TimeoutError as exc:
                    raise ApiClientError(
                        ErrorCode.TIMEOUT,
                        f"SSE 握手或建连超时 (timeout={ctx.timeout_seconds}s)",
                    ) from exc
                yield response
    except httpx.HTTPError as exc:
        raise translate_httpx_error(exc, ctx.timeout_seconds) from exc
    except (ValueError, UnicodeEncodeError, ImportError) as exc:
        raise ApiClientError(ErrorCode.INVALID_PARAMS, f"SSE 请求配置或编码非法: {exc}") from exc


async def _await_cancelled_task(task: asyncio.Task[Any]) -> None:
    try:
        await task
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling() > 0:
            raise
    except Exception as exc:
        logger.warning("关闭 SSE 后台任务时捕获异常: %s", exc)


async def execute_sse_request(
    *,
    spec: SseRequestSpec,
    session_store: SessionStore,
) -> SseRequestResult:
    """发起单次限时 SSE 流请求，支持总超时、空闲间隔超时、条数上限及 [DONE] 自动终止。

    Args:
        spec: 经校验的 SSE 单次请求规格模型。
        session_store: ApiSession 会话注册表。

    Returns:
        包含响应元信息、事件列表及终止状态的 SseRequestResult。

    Raises:
        ApiClientError: 握手失败、网络超时、TLS 或参数错误时抛出。
    """
    ctx = await session_store.resolve_http_context(spec)
    deadline = time.monotonic() + ctx.timeout_seconds

    parser = _SseStreamParser()
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    events: list[SseEventItem] = []
    done_received = False
    eof = False
    timed_out = False
    seq_counter = 0

    def _consume_events(raw_events: list[_RawSseEvent]) -> bool:
        nonlocal done_received, eof, seq_counter
        for raw_evt in raw_events:
            if spec.stop_on_done and raw_evt.data == "[DONE]":
                done_received = True
                eof = True
                return True
            seq_counter += 1
            events.append(_format_event(seq_counter, raw_evt, parse_json=spec.parse_json))
            if len(events) >= spec.max_events:
                return True
        return False

    start = time.perf_counter()
    async with _open_sse_stream(spec, ctx, session_store) as response:
        status_code = response.status_code
        final_url = str(response.url)
        resp_headers = headers_to_dict(response.headers)

        chunk_iter = response.aiter_bytes().__aiter__()
        stop_reading = False
        while not stop_reading:
            remaining_total = deadline - time.monotonic()
            if remaining_total <= 0:
                timed_out = True
                break
            step_timeout = (
                min(remaining_total, spec.idle_timeout_seconds)
                if spec.idle_timeout_seconds is not None
                else remaining_total
            )
            try:
                chunk = await asyncio.wait_for(chunk_iter.__anext__(), timeout=step_timeout)
            except StopAsyncIteration:
                eof = True
                tail = decoder.decode(b"", final=True)
                if tail:
                    stop_reading = _consume_events(parser.feed_text(tail))
                break
            except TimeoutError:
                timed_out = True
                break

            decoded = decoder.decode(chunk, final=False)
            stop_reading = _consume_events(parser.feed_text(decoded))

    elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
    return SseRequestResult(
        status_code=status_code,
        final_url=final_url,
        headers=resp_headers,
        events=events,
        done_received=done_received,
        eof=eof,
        timed_out=timed_out,
        elapsed_ms=elapsed_ms,
    )


@dataclass(slots=True)
class _SseSubscription:
    sse_id: str
    url: str
    method: str
    status_code: int
    session: str | None
    ring_buffer: SequenceRingBuffer[_RawSseEvent]
    last_active_at: float = field(default_factory=time.monotonic)
    active_readers: int = 0
    task: asyncio.Task[None] | None = None


class SseSubscriptionPool:
    """受管的后台 SseSubscription 连接池，提供配额限制、环形缓冲与空闲自动回收。"""

    def __init__(self, config: ServerConfig, session_store: SessionStore) -> None:
        self._config = config
        self._session_store = session_store
        self._lock = asyncio.Lock()
        self._subscriptions: dict[str, _SseSubscription] = {}
        self._pending_connects = 0
        self._reaper_task: asyncio.Task[None] | None = None

    def _ensure_reaper_started(self) -> None:
        if self._reaper_task is not None and not self._reaper_task.done():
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
        expired_subs: list[_SseSubscription] = []
        async with self._lock:
            expired_ids = [
                sid
                for sid, sub in self._subscriptions.items()
                if (
                    sub.active_readers == 0
                    and now - sub.last_active_at >= self._config.idle_timeout_seconds
                )
            ]
            for sid in expired_ids:
                expired_subs.append(self._subscriptions.pop(sid))
        await self._cancel_subscriptions(expired_subs)

    async def _cancel_subscriptions(self, subs: list[_SseSubscription]) -> None:
        for sub in subs:
            if sub.task is not None and not sub.task.done():
                sub.task.cancel()
        for sub in subs:
            if sub.task is not None:
                await _await_cancelled_task(sub.task)

    async def connect(self, spec: SseBaseRequestSpec) -> SseConnectResult:
        """发起 SSE 握手并在成功后创建受管 SseSubscription。

        Args:
            spec: 经校验的 SSE 建连请求规格。

        Returns:
            包含 sse_id 与握手响应元信息的 SseConnectResult。

        Raises:
            ApiClientError: 连接池超限 (`[POOL_LIMIT]`)、会话缺失 (`[NOT_FOUND]`)、
                握手/网络失败 (`[CONNECTION_ERROR]`/`[TLS_ERROR]`/`[TIMEOUT]`) 时抛出。
        """
        await self._reap_expired()
        ctx = await self._session_store.resolve_http_context(spec)

        async with self._lock:
            active_and_pending = len(self._subscriptions) + self._pending_connects
            if active_and_pending >= self._config.max_sse_connections:
                raise ApiClientError(
                    ErrorCode.POOL_LIMIT,
                    f"SseSubscription 数量已达上限 ({self._config.max_sse_connections})",
                )
            self._pending_connects += 1

        sse_id = f"sse-{uuid.uuid4().hex[:12]}"
        ring_buffer: SequenceRingBuffer[_RawSseEvent] = SequenceRingBuffer(
            capacity=self._config.ring_buffer_size
        )
        sub = _SseSubscription(
            sse_id=sse_id,
            url=ctx.url,
            method=spec.method,
            status_code=0,
            session=spec.session,
            ring_buffer=ring_buffer,
        )
        loop = asyncio.get_running_loop()
        handshake_future: asyncio.Future[tuple[int, str, dict[str, str | list[str]]]] = (
            loop.create_future()
        )
        reader_task = asyncio.create_task(self._run_subscription(sub, spec, ctx, handshake_future))
        sub.task = reader_task

        try:
            status_code, final_url, resp_headers = await handshake_future
            sub.status_code = status_code
            sub.url = final_url
            sub.last_active_at = time.monotonic()

            async with self._lock:
                self._subscriptions[sse_id] = sub
                self._ensure_reaper_started()

            return SseConnectResult(
                sse_id=sse_id,
                status_code=status_code,
                final_url=final_url,
                headers=resp_headers,
                session=spec.session,
            )
        except BaseException:
            if not reader_task.done():
                reader_task.cancel()
            await _await_cancelled_task(reader_task)
            raise
        finally:
            self._pending_connects = max(0, self._pending_connects - 1)

    async def _run_subscription(
        self,
        sub: _SseSubscription,
        spec: SseBaseRequestSpec,
        ctx: ResolvedRequestContext,
        handshake_future: asyncio.Future[tuple[int, str, dict[str, str | list[str]]]],
    ) -> None:
        parser = _SseStreamParser()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        stream_error: str | None = None

        try:
            async with _open_sse_stream(spec, ctx, self._session_store) as response:
                if not handshake_future.done():
                    handshake_future.set_result(
                        (
                            response.status_code,
                            str(response.url),
                            headers_to_dict(response.headers),
                        )
                    )

                async for chunk in response.aiter_bytes():
                    decoded = decoder.decode(chunk, final=False)
                    for raw_evt in parser.feed_text(decoded):
                        sub.last_active_at = time.monotonic()
                        await sub.ring_buffer.push(raw_evt)

                tail = decoder.decode(b"", final=True)
                if tail:
                    for raw_evt in parser.feed_text(tail):
                        sub.last_active_at = time.monotonic()
                        await sub.ring_buffer.push(raw_evt)
        except ApiClientError as exc:
            if not handshake_future.done():
                handshake_future.set_exception(exc)
            stream_error = str(exc)
        except asyncio.CancelledError:
            stream_error = "closed"
            raise
        finally:
            if not handshake_future.done():
                handshake_future.set_exception(
                    ApiClientError(ErrorCode.CONNECTION_ERROR, "SSE 握手未完成即已关闭")
                )
            await sub.ring_buffer.mark_closed(error=stream_error)

    async def read_events(
        self,
        *,
        sse_id: str,
        max_events: int = 50,
        timeout_seconds: float = 2.0,
        since_seq: int | None = None,
        parse_json: bool = False,
    ) -> SseReadEventsResult:
        """从指定 SseSubscription 的环形缓冲增量读取或按 seq 回放事件。

        Args:
            sse_id: 目标 SseSubscription 唯一标识。
            max_events: 单次最多返回事件条数（须大于等于 1）。
            timeout_seconds: 无数据时的软等待秒数（0 表示非阻塞立即返回）。
            since_seq: 可选起始回溯序号（不修改内置游标）；None 时沿用并推进内置游标。
            parse_json: 是否将合法 JSON data 字符串自动反序列化为对象。

        Returns:
            包含事件列表、溢出错失计数、超时与关闭状态的 SseReadEventsResult。

        Raises:
            ApiClientError: 参数非法 (`[INVALID_PARAMS]`) 或订阅不存在 (`[NOT_FOUND]`)。
        """
        cleaned_id = sse_id.strip()
        if not cleaned_id:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, "sse_id 不能为空")
        if max_events < 1:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, "max_events 必须大于等于 1")
        try:
            validate_positive_timeout(timeout_seconds, allow_zero=True)
        except ValueError as exc:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, str(exc)) from exc
        if since_seq is not None and since_seq < 0:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, "since_seq 不能为负数")

        async with self._lock:
            sub = self._subscriptions.get(cleaned_id)
            if sub is None:
                raise ApiClientError(
                    ErrorCode.NOT_FOUND,
                    f"SseSubscription {cleaned_id!r} 不存在",
                )
            sub.active_readers += 1
            sub.last_active_at = time.monotonic()

        try:
            batch = await sub.ring_buffer.read(
                since_seq=since_seq,
                limit=max_events,
                timeout_seconds=timeout_seconds,
            )
        finally:
            sub.last_active_at = time.monotonic()
            sub.active_readers = max(0, sub.active_readers - 1)

        formatted = [
            _format_event(item.seq, item.value, parse_json=parse_json) for item in batch.items
        ]
        return SseReadEventsResult(
            sse_id=cleaned_id,
            events=formatted,
            dropped_count=batch.dropped_count,
            timed_out=batch.timed_out,
            closed=batch.closed,
            error=batch.error,
        )

    async def list_subscriptions(self) -> SseListResult:
        """列出当前全部受管 SseSubscription 概览信息。

        Returns:
            包含活跃及未清理订阅摘要列表与总数的 SseListResult。
        """
        await self._reap_expired()
        now = time.monotonic()
        async with self._lock:
            subs = list(self._subscriptions.values())

        summaries: list[SseSubscriptionSummary] = []
        for sub in subs:
            stats = await sub.ring_buffer.snapshot_stats()
            summaries.append(
                SseSubscriptionSummary(
                    sse_id=sub.sse_id,
                    url=sub.url,
                    method=sub.method,
                    status_code=sub.status_code,
                    session=sub.session,
                    closed=stats.closed,
                    error=stats.error,
                    buffered_count=stats.buffered_count,
                    unread_count=stats.unread_count,
                    dropped_count=stats.total_dropped,
                    last_seq=stats.last_seq,
                    idle_seconds=round(max(0.0, now - sub.last_active_at), 2),
                )
            )
        return SseListResult(subscriptions=summaries, total=len(summaries))

    async def close_subscription(self, sse_id: str) -> SseCloseResult:
        """幂等关闭指定的 SseSubscription 并释放底层流任务。

        Args:
            sse_id: 目标 SseSubscription 唯一标识。

        Returns:
            包含关闭结果与存在标记的 SseCloseResult（不存在返回 found=False）。

        Raises:
            ApiClientError: sse_id 为空时抛出 `[INVALID_PARAMS]`。
        """
        cleaned_id = sse_id.strip()
        if not cleaned_id:
            raise ApiClientError(ErrorCode.INVALID_PARAMS, "sse_id 不能为空")

        async with self._lock:
            sub = self._subscriptions.pop(cleaned_id, None)
        if sub is None:
            return SseCloseResult(sse_id=cleaned_id, closed=False, found=False)

        await self._cancel_subscriptions([sub])
        return SseCloseResult(sse_id=cleaned_id, closed=True, found=True)

    async def close_all(self) -> None:
        """服务退出时优雅停止后台空闲回收协程并关闭全部 SseSubscription。"""
        async with self._lock:
            reaper = self._reaper_task
            self._reaper_task = None
            subs = list(self._subscriptions.values())
            self._subscriptions.clear()

        if reaper is not None and not reaper.done():
            reaper.cancel()
            await _await_cancelled_task(reaper)
        await self._cancel_subscriptions(subs)
