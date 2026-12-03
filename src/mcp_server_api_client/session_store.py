"""ApiSession 命名内存会话注册表、增量合并与跨协议上下文解析模块。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx

from mcp_server_api_client.errors import ApiClientError, ErrorCode
from mcp_server_api_client.schemas import (
    ApiSessionSnapshot,
    ApiSessionSummary,
    BaseHttpTargetSpec,
    BaseNetworkTargetSpec,
    SessionClearResult,
    SessionCookieItem,
    SessionListResult,
    SessionSetSpec,
    WsBaseTargetSpec,
    validate_session_name,
)


@dataclass(slots=True)
class _ApiSessionState:
    name: str
    base_url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    cookie_jar: httpx.Cookies = field(default_factory=httpx.Cookies)
    verify_ssl: bool = True
    follow_redirects: bool = True
    timeout_seconds: float = 30.0
    proxy: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedRequestContext:
    """结合 ApiSession 与单次覆盖参数解析得到的最终请求上下文。"""

    url: str
    headers: dict[str, str] | None
    cookie_jar: httpx.Cookies | None
    initial_cookie_keys: frozenset[tuple[str, str, str]]
    verify_ssl: bool
    follow_redirects: bool
    timeout_seconds: float
    proxy: str | None
    force_direct: bool = False


def merge_headers_ci(
    base: dict[str, str],
    updates: dict[str, str | None] | None,
) -> dict[str, str]:
    """按大小写无关规则增量合并请求头，值为 None 时删除对应旧键。

    Args:
        base: 已有请求头映射。
        updates: 增量更新映射；值为 None 表示删除对应头部。

    Returns:
        合并后的新请求头字典，保留最新设置的键名大小写。
    """
    merged = dict(base)
    if not updates:
        return merged

    lower_index = {k.lower(): k for k in merged}
    for raw_key, value in updates.items():
        lower_key = raw_key.lower()
        existing_key = lower_index.get(lower_key)
        if existing_key is not None:
            merged.pop(existing_key, None)
            lower_index.pop(lower_key, None)
        if value is not None:
            merged[raw_key] = value
            lower_index[lower_key] = raw_key
    return merged


def resolve_session_url(
    base_url: str | None,
    url: str,
    *,
    allowed_schemes: tuple[str, ...] = ("http", "https"),
) -> str:
    """将目标 URL 与 ApiSession 的 base_url 拼接（保留 base_url 路径前缀）。

    Args:
        base_url: 会话配置的基础 URL，允许为 None。
        url: 请求传入的完整 URL 或相对路径。
        allowed_schemes: 完整 URL 允许的协议方案集合。

    Returns:
        拼接或校验后的完整 URL。

    Raises:
        ApiClientError: 相对路径缺乏 base_url 或协议非法时抛出 [INVALID_PARAMS]。
    """
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme:
        if parsed.scheme.lower() not in allowed_schemes or not parsed.netloc:
            supported = " / ".join(f"{s}://" for s in allowed_schemes)
            raise ApiClientError(
                ErrorCode.INVALID_PARAMS,
                f"仅支持有效的 {supported} URL，当前值: {url!r}",
            )
        return cleaned

    if base_url is None:
        raise ApiClientError(
            ErrorCode.INVALID_PARAMS,
            f"ApiSession 未配置 base_url，必须传入完整协议 URL，当前值: {url!r}",
        )

    if not cleaned:
        return base_url
    if cleaned.startswith(("?", "#")):
        return f"{base_url.rstrip('/')}{cleaned}"
    return f"{base_url.rstrip('/')}/{cleaned.lstrip('/')}"


def http_url_to_ws_url(url: str) -> str:
    """将 http(s):// URL 等价转换为 ws(s)://，已为 ws(s):// 时原样返回。

    Args:
        url: 待转换的 HTTP/HTTPS 或 WebSocket URL。

    Returns:
        以 ws:// 或 wss:// 开头的完整 WebSocket URL。

    Raises:
        ApiClientError: 协议既非 http(s) 亦非 ws(s) 时抛出 `[INVALID_PARAMS]`。
    """
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    if scheme in ("ws", "wss"):
        return url.strip()
    if scheme == "http":
        return parsed._replace(scheme="ws").geturl()
    if scheme == "https":
        return parsed._replace(scheme="wss").geturl()
    raise ApiClientError(
        ErrorCode.INVALID_PARAMS,
        f"无法将非 http(s)/ws(s) 协议转换为 WebSocket URL: {url!r}",
    )


def _apply_cookie_updates(
    jar: httpx.Cookies,
    updates: dict[str, str | None] | None,
    *,
    base_url: str | None,
) -> None:
    if not updates:
        return
    # 存在 base_url 时将预置 Cookie 绑定到其主机域名，确保 Set-Cookie 可精确覆盖或删键而不跨站泄露
    domain = urlparse(base_url).hostname or "" if base_url else ""
    for name, value in updates.items():
        for cookie in list(jar.jar):
            if cookie.name == name:
                jar.jar.clear(cookie.domain, cookie.path, cookie.name)
        if value is not None:
            jar.set(name, value, domain=domain, path="/")


def _snapshot_cookies(jar: httpx.Cookies) -> list[SessionCookieItem]:
    items: list[SessionCookieItem] = []
    for cookie in jar.jar:
        items.append(
            SessionCookieItem(
                name=cookie.name,
                value=cookie.value or "",
                domain=cookie.domain,
                path=cookie.path,
                expires=int(cookie.expires) if cookie.expires is not None else None,
                secure=bool(cookie.secure),
            )
        )
    return items


def _to_snapshot(state: _ApiSessionState) -> ApiSessionSnapshot:
    return ApiSessionSnapshot(
        session=state.name,
        base_url=state.base_url,
        headers=dict(state.headers),
        cookies=_snapshot_cookies(state.cookie_jar),
        verify_ssl=state.verify_ssl,
        follow_redirects=state.follow_redirects,
        timeout_seconds=state.timeout_seconds,
        proxy=state.proxy,
    )


def _check_session_name(session: str) -> str:
    try:
        return validate_session_name(session)
    except ValueError as exc:
        raise ApiClientError(ErrorCode.INVALID_PARAMS, str(exc)) from exc


class SessionStore:
    """线程/协程安全的命名 ApiSession 内存注册表。"""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._sessions: dict[str, _ApiSessionState] = {}

    async def set_session(self, spec: SessionSetSpec) -> ApiSessionSnapshot:
        """创建或增量合并更新命名 ApiSession，并返回最新完整快照。

        Args:
            spec: 经 Pydantic v2 校验后的会话增量更新规格模型。

        Returns:
            更新后的 ApiSessionSnapshot 完整快照。
        """
        async with self._lock:
            state = self._sessions.get(spec.session)
            if state is None:
                state = _ApiSessionState(name=spec.session)
                self._sessions[spec.session] = state

            if spec.base_url is not None:
                state.base_url = spec.base_url if spec.base_url else None
            if spec.headers is not None:
                state.headers = merge_headers_ci(state.headers, spec.headers)
            if spec.cookies is not None:
                _apply_cookie_updates(
                    state.cookie_jar,
                    spec.cookies,
                    base_url=state.base_url,
                )
            if spec.verify_ssl is not None:
                state.verify_ssl = spec.verify_ssl
            if spec.follow_redirects is not None:
                state.follow_redirects = spec.follow_redirects
            if spec.timeout_seconds is not None:
                state.timeout_seconds = spec.timeout_seconds
            if spec.proxy is not None:
                state.proxy = spec.proxy if spec.proxy else None

            return _to_snapshot(state)

    async def get_session(self, session: str) -> ApiSessionSnapshot:
        """查询指定名称的 ApiSession 完整快照。

        Args:
            session: 目标会话名称。

        Returns:
            包含 CookieJar 详情的 ApiSessionSnapshot。

        Raises:
            ApiClientError: 会话名为空抛出 [INVALID_PARAMS]，未找到抛出 [NOT_FOUND]。
        """
        name = _check_session_name(session)
        async with self._lock:
            state = self._sessions.get(name)
            if state is None:
                raise ApiClientError(ErrorCode.NOT_FOUND, f"ApiSession {name!r} 不存在")
            return _to_snapshot(state)

    async def list_sessions(self) -> SessionListResult:
        """列出当前全部活跃 ApiSession 概览信息。

        Returns:
            包含全部活跃会话摘要列表与总数的 SessionListResult（无会话时返回空列表）。
        """
        async with self._lock:
            summaries = [
                ApiSessionSummary(
                    session=state.name,
                    base_url=state.base_url,
                    header_count=len(state.headers),
                    cookie_count=len(state.cookie_jar.jar),
                    verify_ssl=state.verify_ssl,
                    proxy=state.proxy,
                )
                for state in self._sessions.values()
            ]
            return SessionListResult(sessions=summaries, total=len(summaries))

    async def clear_session(self, session: str) -> SessionClearResult:
        """幂等清理指定名称的 ApiSession，不中断已建立的 SSE/WS 连接。

        Args:
            session: 待清理会话名称。

        Returns:
            包含 cleared 与 found 状态的 SessionClearResult。

        Raises:
            ApiClientError: 会话名为空时抛出 [INVALID_PARAMS]。
        """
        name = _check_session_name(session)
        async with self._lock:
            existed = self._sessions.pop(name, None) is not None
            return SessionClearResult(session=name, cleared=existed, found=existed)

    async def clear_all(self) -> None:
        """在服务退出时清空全部内存会话。"""
        async with self._lock:
            self._sessions.clear()

    async def _resolve_target_context(
        self,
        spec: BaseNetworkTargetSpec,
        *,
        direct_url_fn: Callable[[str], str],
        session_url_fn: Callable[[str | None, str], str],
        default_timeout_seconds: float,
        follow_redirects: bool | None,
    ) -> ResolvedRequestContext:
        force_direct = spec.proxy == ""
        explicit_proxy = None if force_direct else spec.proxy

        if spec.session is None:
            return ResolvedRequestContext(
                url=direct_url_fn(spec.url),
                headers=spec.headers,
                cookie_jar=None,
                initial_cookie_keys=frozenset(),
                verify_ssl=True if spec.verify_ssl is None else spec.verify_ssl,
                follow_redirects=(True if follow_redirects is None else follow_redirects),
                timeout_seconds=(
                    default_timeout_seconds
                    if spec.timeout_seconds is None
                    else spec.timeout_seconds
                ),
                proxy=explicit_proxy,
                force_direct=force_direct,
            )

        async with self._lock:
            state = self._sessions.get(spec.session)
            if state is None:
                raise ApiClientError(
                    ErrorCode.NOT_FOUND,
                    f"ApiSession {spec.session!r} 不存在",
                )
            resolved_url = session_url_fn(state.base_url, spec.url)
            req_updates: dict[str, str | None] | None = (
                dict(spec.headers) if spec.headers is not None else None
            )
            merged_headers = merge_headers_ci(state.headers, req_updates)
            cloned_jar = httpx.Cookies()
            initial_keys: set[tuple[str, str, str]] = set()
            for cookie in state.cookie_jar.jar:
                cloned_jar.jar.set_cookie(copy.copy(cookie))
                initial_keys.add((cookie.domain, cookie.path, cookie.name))

            if spec.proxy is None:
                resolved_proxy = state.proxy
            elif force_direct:
                resolved_proxy = None
            else:
                resolved_proxy = spec.proxy

            resolved_redirects = (
                state.follow_redirects if follow_redirects is None else follow_redirects
            )
            return ResolvedRequestContext(
                url=resolved_url,
                headers=merged_headers if merged_headers else None,
                cookie_jar=cloned_jar,
                initial_cookie_keys=frozenset(initial_keys),
                verify_ssl=(state.verify_ssl if spec.verify_ssl is None else spec.verify_ssl),
                follow_redirects=resolved_redirects,
                timeout_seconds=(
                    state.timeout_seconds if spec.timeout_seconds is None else spec.timeout_seconds
                ),
                proxy=resolved_proxy,
                force_direct=force_direct,
            )

    async def resolve_http_context(
        self,
        spec: BaseHttpTargetSpec,
    ) -> ResolvedRequestContext:
        """结合可选 ApiSession 解析单次 HTTP 请求最终生效的 URL、头部、CookieJar 与网络参数。

        Args:
            spec: 已校验的请求规格模型。

        Returns:
            最终生效的 ResolvedRequestContext 实例。

        Raises:
            ApiClientError: 会话不存在抛出 [NOT_FOUND]，缺少 base_url 抛出 [INVALID_PARAMS]。
        """
        return await self._resolve_target_context(
            spec,
            direct_url_fn=str.strip,
            session_url_fn=resolve_session_url,
            default_timeout_seconds=30.0,
            follow_redirects=spec.follow_redirects,
        )

    async def resolve_ws_context(
        self,
        spec: WsBaseTargetSpec,
        *,
        default_timeout_seconds: float = 30.0,
    ) -> ResolvedRequestContext:
        """结合可选 ApiSession 解析 WebSocket 连接上下文，并自动完成 http(s) 到 ws(s) 映射。

        Args:
            spec: 已校验的 WebSocket 请求规格模型。
            default_timeout_seconds: 无会话且未显式指定超时时的回落秒数。

        Returns:
            包含 ws(s) URL、请求头、隔离 CookieJar 克隆体及网络参数的 ResolvedRequestContext。

        Raises:
            ApiClientError: 会话缺失抛出 `[NOT_FOUND]`，
                缺少基础地址或协议非法抛出 `[INVALID_PARAMS]`。
        """
        return await self._resolve_target_context(
            spec,
            direct_url_fn=http_url_to_ws_url,
            session_url_fn=lambda base, rel: http_url_to_ws_url(
                resolve_session_url(
                    base,
                    rel,
                    allowed_schemes=("ws", "wss", "http", "https"),
                )
            ),
            default_timeout_seconds=default_timeout_seconds,
            follow_redirects=False,
        )

    async def sync_response_cookies(
        self,
        session_name: str,
        initial_keys: frozenset[tuple[str, str, str]],
        updated_jar: httpx.Cookies,
    ) -> None:
        """将响应写回更新后的 CookieJar 状态安全合并回目标 ApiSession。

        Args:
            session_name: 目标会话名称。
            initial_keys: 请求发起前克隆的 Cookie (domain, path, name) 键集合。
            updated_jar: 本次请求完成（含重定向）后的客户端 CookieJar。
        """
        async with self._lock:
            state = self._sessions.get(session_name)
            if state is None:
                return
            remaining_keys: set[tuple[str, str, str]] = set()
            for cookie in updated_jar.jar:
                state.cookie_jar.jar.set_cookie(copy.copy(cookie))
                remaining_keys.add((cookie.domain, cookie.path, cookie.name))
            for domain, path, name in initial_keys - remaining_keys:
                try:
                    state.cookie_jar.jar.clear(domain, path, name)
                except KeyError:
                    # 并发 session_set(cookies={name: None}) 可能已提前清除该键，安全忽略
                    pass
