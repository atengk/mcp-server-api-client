"""HTTP 响应分类、头部保真映射与超长文本/非文本临时落盘处理模块。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import uuid
from pathlib import Path

import httpx

from mcp_server_api_client.schemas import HttpResponseResult

_TEXT_MIME_EXACT: frozenset[str] = frozenset(
    {
        "application/json",
        "application/xml",
        "application/javascript",
        "application/ecmascript",
        "application/x-www-form-urlencoded",
        "image/svg+xml",
    }
)


def headers_to_dict(headers: httpx.Headers) -> dict[str, str | list[str]]:
    """将 httpx.Headers 转换为保留同名多值（如多个 Set-Cookie）的字典。

    Args:
        headers: httpx 请求头或响应头对象。

    Returns:
        同名键仅出现一次时映射为 str，出现多次时按序保留为 list[str]。
    """
    result: dict[str, str | list[str]] = {}
    for name, value in headers.multi_items():
        key = name.lower()
        existing = result.get(key)
        if existing is None:
            result[key] = value
        elif isinstance(existing, list):
            existing.append(value)
        else:
            result[key] = [existing, value]
    return result


def parse_media_type(content_type_header: str | None) -> str | None:
    """从 Content-Type 头部提取归一化后的小写媒体类型。

    Args:
        content_type_header: 原始 Content-Type 响应头值，允许为 None。

    Returns:
        剔除 charset 等参数后的小写媒体类型；头部为空时返回 None。
    """
    if not content_type_header:
        return None
    media = content_type_header.split(";", 1)[0].strip().lower()
    return media if media else None


def _is_json_media_type(media_type: str | None) -> bool:
    if media_type is None:
        return False
    return media_type == "application/json" or media_type.endswith("+json")


def _is_text_media_type(media_type: str | None, raw_bytes: bytes) -> bool:
    if media_type is None:
        if b"\x00" in raw_bytes:
            return False
        try:
            raw_bytes.decode("utf-8")
            return True
        except UnicodeDecodeError:
            return False

    if media_type.startswith("text/"):
        return True
    if media_type in _TEXT_MIME_EXACT or _is_json_media_type(media_type):
        return True
    if media_type.endswith("+xml") or media_type.startswith("application/graphql"):
        return True
    return False


def _decode_text(response: httpx.Response, raw_bytes: bytes) -> str:
    encoding = response.encoding or "utf-8"
    try:
        return raw_bytes.decode(encoding, errors="replace")
    except LookupError:
        return raw_bytes.decode("utf-8", errors="replace")


def _guess_extension(media_type: str | None, default: str = ".bin") -> str:
    if media_type is None:
        return default
    if _is_json_media_type(media_type):
        return ".json"
    if media_type == "text/plain":
        return ".txt"
    guessed = mimetypes.guess_extension(media_type, strict=False)
    return guessed if guessed else default


def _spill_bytes_to_temp(
    raw_bytes: bytes,
    temp_dir: Path,
    media_type: str | None,
    default_ext: str,
) -> str:
    temp_dir.mkdir(parents=True, exist_ok=True)
    ext = _guess_extension(media_type, default=default_ext)
    target = temp_dir / f"resp-{uuid.uuid4().hex}{ext}"
    target.write_bytes(raw_bytes)
    return target.as_posix()


async def build_http_response_result(
    response: httpx.Response,
    *,
    elapsed_ms: float,
    max_body_chars: int,
    temp_dir: Path,
) -> HttpResponseResult:
    """将 httpx.Response 异步转换为遵循截断与自动落盘策略的结构化响应模型。

    Args:
        response: httpx 返回的完整响应对象。
        elapsed_ms: 本次请求总耗时（毫秒）。
        max_body_chars: 文本预览最大字符数上限。
        temp_dir: 超长文本或非文本响应自动落盘的临时目录。

    Returns:
        可直接通过 MCPServer 序列化返回的 HttpResponseResult 模型。
    """
    raw_bytes = response.content
    media_type = parse_media_type(response.headers.get("content-type"))
    req_headers = headers_to_dict(response.request.headers)
    resp_headers = headers_to_dict(response.headers)
    common_fields = {
        "status_code": response.status_code,
        "reason_phrase": response.reason_phrase,
        "final_url": str(response.url),
        "redirect_count": len(response.history),
        "elapsed_ms": round(elapsed_ms, 2),
        "request_headers": req_headers,
        "headers": resp_headers,
        "content_type": media_type,
        "body_bytes": len(raw_bytes),
    }

    if not raw_bytes:
        return HttpResponseResult(
            **common_fields,
            body_type="empty",
            body="",
            truncated=False,
            body_chars=0,
            saved_to_path=None,
        )

    if not _is_text_media_type(media_type, raw_bytes):
        saved_path = await asyncio.to_thread(
            _spill_bytes_to_temp, raw_bytes, temp_dir, media_type, ".bin"
        )
        return HttpResponseResult(
            **common_fields,
            body_type="binary",
            body=None,
            truncated=False,
            body_chars=0,
            saved_to_path=saved_path,
        )

    text = _decode_text(response, raw_bytes)
    body_chars = len(text)
    if body_chars > max_body_chars:
        saved_path = await asyncio.to_thread(
            _spill_bytes_to_temp, raw_bytes, temp_dir, media_type, ".txt"
        )
        return HttpResponseResult(
            **common_fields,
            body_type="text",
            body=text[:max_body_chars],
            truncated=True,
            body_chars=body_chars,
            saved_to_path=saved_path,
        )

    if _is_json_media_type(media_type):
        try:
            parsed = json.loads(text)
            return HttpResponseResult(
                **common_fields,
                body_type="json",
                body=parsed,
                truncated=False,
                body_chars=body_chars,
                saved_to_path=None,
            )
        except json.JSONDecodeError:
            # 服务端虽声明 +json 媒体类型但返回非合法 JSON 文本时，安全降级为明文 text 返回
            pass

    return HttpResponseResult(
        **common_fields,
        body_type="text",
        body=text,
        truncated=False,
        body_chars=body_chars,
        saved_to_path=None,
    )
