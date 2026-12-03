"""异步 HTTP/HTTPS 与 GraphQL 请求执行引擎模块。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import asyncio
import mimetypes
import ssl
import time
from pathlib import Path
from typing import Any

import httpx

from mcp_server_api_client.config import ServerConfig
from mcp_server_api_client.errors import ApiClientError, ErrorCode
from mcp_server_api_client.response_handler import HttpResponseOutcome, build_http_response_result
from mcp_server_api_client.schemas import FilesMapping, FileUploadSpec, HttpRequestSpec
from mcp_server_api_client.session_store import ResolvedRequestContext, SessionStore


def has_ssl_cause(exc: BaseException) -> bool:
    """检查异常链（__cause__ / __context__）中是否包含 TLS/SSL 校验或握手错误。

    Args:
        exc: 待排查的异常对象。

    Returns:
        异常链中存在 ssl.SSLError 时返回 True，否则返回 False。
    """
    seen: set[int] = set()
    stack: list[BaseException | None] = [exc]
    while stack:
        cur = stack.pop()
        if cur is None or id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLError):
            return True
        stack.append(cur.__cause__)
        stack.append(cur.__context__)
    return False


def translate_httpx_error(exc: httpx.HTTPError, timeout_seconds: float) -> ApiClientError:
    """将 httpx 传输层异常映射为标准领域 ApiClientError。

    Args:
        exc: httpx 抛出的传输或协议异常实例。
        timeout_seconds: 当前请求生效的超时秒数，用于超时诊断提示。

    Returns:
        携带对应 ErrorCode 与中文诊断描述的 ApiClientError。
    """
    detail = str(exc) or type(exc).__name__
    if has_ssl_cause(exc):
        return ApiClientError(ErrorCode.TLS_ERROR, f"TLS 证书校验或握手失败: {detail}")
    if isinstance(exc, httpx.TimeoutException):
        return ApiClientError(
            ErrorCode.TIMEOUT,
            f"HTTP 请求超时 (timeout={timeout_seconds}s): {detail}",
        )
    if isinstance(exc, (httpx.InvalidURL, httpx.UnsupportedProtocol)):
        return ApiClientError(ErrorCode.INVALID_PARAMS, f"请求 URL 或协议不受支持: {detail}")
    return ApiClientError(ErrorCode.CONNECTION_ERROR, f"HTTP 连接或传输失败: {detail}")


def build_async_client_kwargs(
    ctx: ResolvedRequestContext,
    *,
    use_read_timeout: bool = True,
) -> dict[str, Any]:
    """根据解析后的请求上下文构造 httpx.AsyncClient 初始化参数。

    Args:
        ctx: 经 SessionStore 解析后的最终请求上下文。
        use_read_timeout: 是否启用 httpx 默认 Socket 读取超时（长流式订阅阶段由上层控制超时）。

    Returns:
        可直接解包传入 httpx.AsyncClient 的关键字参数字典。
    """
    timeout = (
        httpx.Timeout(ctx.timeout_seconds)
        if use_read_timeout
        else httpx.Timeout(
            connect=ctx.timeout_seconds,
            read=None,
            write=ctx.timeout_seconds,
            pool=ctx.timeout_seconds,
        )
    )
    kwargs: dict[str, Any] = {
        "verify": ctx.verify_ssl,
        "follow_redirects": ctx.follow_redirects,
        "timeout": timeout,
    }
    if ctx.proxy is not None:
        kwargs["proxy"] = ctx.proxy
    if ctx.force_direct:
        kwargs["trust_env"] = False
    if ctx.cookie_jar is not None:
        kwargs["cookies"] = ctx.cookie_jar
    return kwargs


def parse_cookie_pairs(raw_header: str) -> dict[str, str]:
    """解析 HTTP `Cookie` 请求头文本为键值映射。

    Args:
        raw_header: 形如 ``a=1; b=2`` 的 Cookie 头字符串。

    Returns:
        解析后的 Cookie 名称到值的映射字典。
    """
    pairs: dict[str, str] = {}
    for segment in raw_header.split(";"):
        part = segment.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        pairs[name.strip()] = value.strip()
    return pairs


def merge_cookie_headers(
    *,
    headers: dict[str, str] | None,
    cookie_jar: httpx.Cookies | None,
    probe_url: str,
    cookies: dict[str, str] | None,
    force_cookie_header: bool = False,
) -> dict[str, str] | None:
    """合并会话默认请求头、匹配 CookieJar 的持久化 Cookie 与单次临时 Cookie。

    Args:
        headers: 会话或单次合并后的请求头映射。
        cookie_jar: 可选会话持久化 CookieJar。
        probe_url: 用于匹配域、路径与安全属性的 HTTP(S) URL。
        cookies: 可选单次临时 Cookie 映射。
        force_cookie_header: 为 True 时即使无临时 Cookie 也显式注入 Cookie 请求头。

    Returns:
        最终可发送的请求头字典；无任何生效头部时返回 None。
    """
    merged_headers = dict(headers) if headers is not None else {}
    existing_cookie_key = next((k for k in merged_headers if k.lower() == "cookie"), None)
    need_explicit_cookie = force_cookie_header or bool(cookies) or existing_cookie_key is not None
    if not need_explicit_cookie:
        return merged_headers if merged_headers else None

    # 合并当前 URL 匹配的持久 Cookie 与单次临时值，防止覆写持久 Cookie 或污染 CookieJar
    merged_cookies: dict[str, str] = {}
    if cookie_jar is not None:
        probe_req = httpx.Request("GET", probe_url)
        cookie_jar.set_cookie_header(probe_req)
        jar_cookie_header = probe_req.headers.get("cookie")
        if jar_cookie_header:
            merged_cookies.update(parse_cookie_pairs(jar_cookie_header))

    if existing_cookie_key is not None:
        merged_cookies.update(parse_cookie_pairs(merged_headers.pop(existing_cookie_key)))
    if cookies:
        merged_cookies.update(cookies)

    if merged_cookies:
        merged_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in merged_cookies.items())
    return merged_headers if merged_headers else None


def build_effective_headers(
    client: httpx.AsyncClient,
    ctx: ResolvedRequestContext,
    method: str,
    params: dict[str, Any] | None,
    cookies: dict[str, str] | None,
) -> dict[str, str] | None:
    """合并会话默认头、CookieJar 与单次临时 Cookie，构造最终请求头。

    Args:
        client: 目标 httpx.AsyncClient 实例，用于按需构造带查询参数的探测 URL。
        ctx: 经 SessionStore 解析后的请求上下文。
        method: 归一化 HTTP 方法名。
        params: 可选 URL 查询参数映射。
        cookies: 可选单次临时附加 Cookie 映射。

    Returns:
        合并后的请求头字典；无任何生效头部时返回 None。
    """
    probe_url = str(client.build_request(method, ctx.url, params=params).url)
    return merge_cookie_headers(
        headers=ctx.headers,
        cookie_jar=ctx.cookie_jar,
        probe_url=probe_url,
        cookies=cookies,
        force_cookie_header=False,
    )


def _normalize_file_entries(
    files_mapping: FilesMapping | None,
) -> list[tuple[str, Path, str, str]]:
    if not files_mapping:
        return []

    entries: list[tuple[str, Path, str, str]] = []
    for field_name, item_or_list in files_mapping.items():
        items = item_or_list if isinstance(item_or_list, list) else [item_or_list]
        for item in items:
            if isinstance(item, str):
                raw_path, custom_name, custom_ct = item, None, None
            else:
                assert isinstance(item, FileUploadSpec)
                raw_path, custom_name, custom_ct = item.path, item.filename, item.content_type

            file_path = Path(raw_path)
            filename = custom_name if custom_name else file_path.name
            content_type = (
                custom_ct or mimetypes.guess_type(filename)[0] or "application/octet-stream"
            )
            entries.append((field_name, file_path, filename, content_type))
    return entries


def _read_multipart_payload(
    entries: list[tuple[str, Path, str, str]],
) -> list[tuple[str, tuple[str, bytes, str]]]:
    payload: list[tuple[str, tuple[str, bytes, str]]] = []
    for field_name, file_path, filename, content_type in entries:
        if not file_path.is_file():
            raise ApiClientError(
                ErrorCode.INVALID_PARAMS,
                f"上传文件不存在或非普通文件: {file_path.as_posix()}",
            )
        try:
            raw_bytes = file_path.read_bytes()
        except OSError as exc:
            raise ApiClientError(
                ErrorCode.INVALID_PARAMS,
                f"读取上传文件失败 ({file_path.as_posix()}): {exc}",
            ) from exc
        payload.append((field_name, (filename, raw_bytes, content_type)))
    return payload


async def execute_http_request(
    *,
    config: ServerConfig,
    spec: HttpRequestSpec,
    session_store: SessionStore | None = None,
) -> HttpResponseOutcome:
    """根据校验完成的请求规格与可选 ApiSession 执行异步 HTTP/HTTPS 调用。

    Args:
        config: 当前服务端运行期配置（提供默认截断上限与临时落盘目录）。
        spec: 已校验的 HttpRequestSpec 请求规格模型。
        session_store: 可选 ApiSession 会话注册表，提供默认配置与 CookieJar 持久化。

    Returns:
        包含状态码、透明回显头、重定向信息、正文、落盘路径及可选内联图片的响应包装。

    Raises:
        ApiClientError: 参数非法、会话不存在、上传文件缺失或网络故障时抛出。
    """
    effective_max_chars = (
        spec.max_body_chars if spec.max_body_chars is not None else config.max_body_chars
    )

    # 1. 解析 ApiSession 上下文与单次覆盖参数
    store = session_store if session_store is not None else SessionStore()
    ctx = await store.resolve_http_context(spec)

    # 2. 前置校验并异步读取待上传本地文件，防止阻塞事件循环
    file_entries = _normalize_file_entries(spec.files)
    req_files = (
        await asyncio.to_thread(_read_multipart_payload, file_entries) if file_entries else None
    )

    client_kwargs = build_async_client_kwargs(ctx, use_read_timeout=True)

    req_content = spec.content.encode("utf-8") if spec.content is not None else None

    # 3. 发起异步请求并自动持久化服务端 Set-Cookie（若有 ApiSession）
    start = time.perf_counter()
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            req_headers = build_effective_headers(
                client, ctx, spec.method, spec.params, spec.cookies
            )
            response = await client.request(
                method=spec.method,
                url=ctx.url,
                params=spec.params,
                headers=req_headers,
                json=spec.json_body,
                data=spec.data,
                files=req_files,
                content=req_content,
            )
            if spec.session is not None and ctx.cookie_jar is not None:
                await store.sync_response_cookies(
                    spec.session,
                    ctx.initial_cookie_keys,
                    client.cookies,
                )
    except httpx.HTTPError as exc:
        raise translate_httpx_error(exc, ctx.timeout_seconds) from exc
    except (ValueError, UnicodeEncodeError, ImportError) as exc:
        raise ApiClientError(ErrorCode.INVALID_PARAMS, f"请求配置或编码非法: {exc}") from exc

    elapsed_ms = (time.perf_counter() - start) * 1000.0
    return await build_http_response_result(
        response,
        elapsed_ms=elapsed_ms,
        max_body_chars=effective_max_chars,
        temp_dir=config.temp_dir,
        extract_path=spec.extract_path,
        save_to_path=spec.save_to_path,
    )
