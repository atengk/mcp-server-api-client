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


def _has_ssl_cause(exc: BaseException) -> bool:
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


def _translate_httpx_error(exc: httpx.HTTPError, timeout_seconds: float) -> ApiClientError:
    detail = str(exc) or type(exc).__name__
    if _has_ssl_cause(exc):
        return ApiClientError(ErrorCode.TLS_ERROR, f"TLS 证书校验或握手失败: {detail}")
    if isinstance(exc, httpx.TimeoutException):
        return ApiClientError(
            ErrorCode.TIMEOUT,
            f"HTTP 请求超时 (timeout={timeout_seconds}s): {detail}",
        )
    if isinstance(exc, (httpx.InvalidURL, httpx.UnsupportedProtocol)):
        return ApiClientError(ErrorCode.INVALID_PARAMS, f"请求 URL 或协议不受支持: {detail}")
    return ApiClientError(ErrorCode.CONNECTION_ERROR, f"HTTP 连接或传输失败: {detail}")


def _merge_cookie_header(
    headers: dict[str, str] | None,
    cookies: dict[str, str] | None,
) -> dict[str, str] | None:
    if not cookies:
        return headers
    merged = dict(headers) if headers is not None else {}
    cookie_parts = [f"{name}={value}" for name, value in cookies.items()]
    existing_key = next((k for k in merged if k.lower() == "cookie"), None)
    if existing_key is not None and merged[existing_key].strip():
        merged[existing_key] = f"{merged[existing_key].rstrip('; ')}; {'; '.join(cookie_parts)}"
    else:
        merged["Cookie"] = "; ".join(cookie_parts)
    return merged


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
) -> HttpResponseOutcome:
    """根据校验完成的请求规格执行异步 HTTP/HTTPS 调用并生成响应包装。

    Args:
        config: 当前服务端运行期配置（提供默认截断上限与临时落盘目录）。
        spec: 已校验的 HttpRequestSpec 请求规格模型。

    Returns:
        包含状态码、透明回显头、重定向信息、正文、落盘路径及可选内联图片的响应包装。

    Raises:
        ApiClientError: 参数非法、上传文件缺失或发生超时、TLS、连接故障时抛出。
    """
    effective_max_chars = (
        spec.max_body_chars if spec.max_body_chars is not None else config.max_body_chars
    )

    # 1. 前置校验并异步读取待上传本地文件，防止阻塞事件循环
    file_entries = _normalize_file_entries(spec.files)
    req_files = (
        await asyncio.to_thread(_read_multipart_payload, file_entries) if file_entries else None
    )

    client_kwargs: dict[str, Any] = {
        "verify": spec.verify_ssl,
        "follow_redirects": spec.follow_redirects,
        "timeout": httpx.Timeout(spec.timeout_seconds),
    }
    if spec.proxy is not None:
        client_kwargs["proxy"] = spec.proxy

    req_headers = _merge_cookie_header(spec.headers, spec.cookies)
    req_content = spec.content.encode("utf-8") if spec.content is not None else None

    # 2. 发起异步请求并将单次 cookies 保留在请求头中避免重定向泄露
    start = time.perf_counter()
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            response = await client.request(
                method=spec.method,
                url=spec.url,
                params=spec.params,
                headers=req_headers,
                json=spec.json_body,
                data=spec.data,
                files=req_files,
                content=req_content,
            )
    except httpx.HTTPError as exc:
        raise _translate_httpx_error(exc, spec.timeout_seconds) from exc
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
