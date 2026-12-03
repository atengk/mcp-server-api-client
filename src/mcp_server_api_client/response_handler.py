"""HTTP 响应分类、头部保真映射、ImageContent 封装与文件落盘处理模块。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import httpx
from mcp.types import CallToolResult, ImageContent, TextContent

from mcp_server_api_client.errors import ApiClientError, ErrorCode
from mcp_server_api_client.jsonpath import extract_jsonpath
from mcp_server_api_client.schemas import BodyType, HttpResponseResult

MAX_INLINE_IMAGE_BYTES = 5 * 1024 * 1024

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

_FILENAME_STAR_RE = re.compile(r"filename\*\s*=\s*(?:[^']*'[^']*')?([^;]+)", re.IGNORECASE)
_FILENAME_RE = re.compile(r'filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\s]+)', re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class HttpResponseOutcome:
    """响应处理包装器，承载结构化元信息与可选的多模态内联图片载荷。"""

    result: HttpResponseResult
    inline_image_bytes: bytes | None = None

    def to_call_tool_result(self) -> CallToolResult:
        """转换为 MCP CallToolResult，在存在内联光栅图时附加 ImageContent 内容块。"""
        content: list[TextContent | ImageContent] = [
            TextContent(type="text", text=self.result.model_dump_json())
        ]
        if self.inline_image_bytes is not None and self.result.content_type is not None:
            encoded = base64.b64encode(self.inline_image_bytes).decode("ascii")
            content.append(
                ImageContent(
                    type="image",
                    data=encoded,
                    mime_type=self.result.content_type,
                )
            )
        return CallToolResult(
            content=content,  # type: ignore[arg-type]
            structured_content=self.result.model_dump(mode="json"),
        )


@dataclass(frozen=True, slots=True)
class _SpillTarget:
    save_to_path: str | None
    temp_dir: Path
    final_url: str
    headers: httpx.Headers
    media_type: str | None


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


def _is_raster_image(media_type: str | None) -> bool:
    return (
        media_type is not None and media_type.startswith("image/") and media_type != "image/svg+xml"
    )


def _is_attachment(headers: httpx.Headers) -> bool:
    disposition = headers.get("content-disposition", "")
    return disposition.strip().lower().startswith("attachment")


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
    if media_type == "image/png":
        return ".png"
    if media_type == "image/jpeg":
        return ".jpg"
    guessed = mimetypes.guess_extension(media_type, strict=False)
    return guessed if guessed else default


def _sanitize_filename(candidate: str) -> str | None:
    cleaned = unquote(candidate).strip().strip('"').strip("'")
    if not cleaned:
        return None
    leaf = Path(cleaned.replace("\\", "/")).name
    if not leaf or leaf in (".", ".."):
        return None
    return leaf


def _extract_cd_filename(headers: httpx.Headers) -> str | None:
    disposition = headers.get("content-disposition", "")
    if not disposition:
        return None
    star_match = _FILENAME_STAR_RE.search(disposition)
    if star_match:
        leaf = _sanitize_filename(star_match.group(1))
        if leaf:
            return leaf
    plain_match = _FILENAME_RE.search(disposition)
    if plain_match:
        raw_name = plain_match.group(1) or plain_match.group(2)
        if raw_name:
            return _sanitize_filename(raw_name)
    return None


def _infer_filename(target_ctx: _SpillTarget) -> str:
    cd_name = _extract_cd_filename(target_ctx.headers)
    if cd_name:
        return cd_name
    url_path = urlparse(target_ctx.final_url).path
    if url_path and not url_path.endswith("/"):
        tail = _sanitize_filename(Path(url_path).name)
        if tail:
            return tail
    ext = _guess_extension(target_ctx.media_type, default=".bin")
    return f"response{ext}"


def _write_bytes_to_path(
    raw_bytes: bytes,
    target_ctx: _SpillTarget,
    default_ext: str,
) -> str:
    try:
        if target_ctx.save_to_path is not None:
            candidate = Path(target_ctx.save_to_path)
            is_dir_hint = target_ctx.save_to_path.endswith(("/", "\\")) or candidate.is_dir()
            if is_dir_hint:
                candidate.mkdir(parents=True, exist_ok=True)
                target = candidate / _infer_filename(target_ctx)
            else:
                candidate.parent.mkdir(parents=True, exist_ok=True)
                target = candidate
        else:
            target_ctx.temp_dir.mkdir(parents=True, exist_ok=True)
            ext = _guess_extension(target_ctx.media_type, default=default_ext)
            target = target_ctx.temp_dir / f"resp-{uuid.uuid4().hex}{ext}"

        target.write_bytes(raw_bytes)
        return target.as_posix()
    except OSError as exc:
        raise ApiClientError(
            ErrorCode.INVALID_PARAMS,
            f"写入响应文件失败: {exc}",
        ) from exc


async def _persist_bytes(
    raw_bytes: bytes,
    target_ctx: _SpillTarget,
    default_ext: str,
    *,
    force_temp: bool = False,
) -> str:
    effective_ctx = (
        _SpillTarget(
            save_to_path=None,
            temp_dir=target_ctx.temp_dir,
            final_url=target_ctx.final_url,
            headers=target_ctx.headers,
            media_type=target_ctx.media_type,
        )
        if force_temp
        else target_ctx
    )
    return await asyncio.to_thread(_write_bytes_to_path, raw_bytes, effective_ctx, default_ext)


def _apply_extract_path(text: str, extract_path: str) -> Any:
    try:
        parsed_doc = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ApiClientError(
            ErrorCode.INVALID_PARAMS,
            "响应正文不是合法 JSON，无法执行 extract_path 提取",
        ) from exc
    return extract_jsonpath(parsed_doc, extract_path)


async def _build_binary_outcome(
    raw_bytes: bytes,
    common_fields: dict[str, Any],
    spill_ctx: _SpillTarget,
    extract_path: str | None,
    error_reason: str,
) -> HttpResponseOutcome:
    if extract_path is not None:
        raise ApiClientError(ErrorCode.INVALID_PARAMS, error_reason)
    saved_path = await _persist_bytes(raw_bytes, spill_ctx, ".bin")
    return HttpResponseOutcome(
        result=HttpResponseResult(
            **common_fields,
            body_type="binary",
            body=None,
            truncated=False,
            body_chars=0,
            saved_to_path=saved_path,
        )
    )


async def _build_image_outcome(
    raw_bytes: bytes,
    common_fields: dict[str, Any],
    spill_ctx: _SpillTarget,
    extract_path: str | None,
) -> HttpResponseOutcome:
    if extract_path is not None:
        raise ApiClientError(ErrorCode.INVALID_PARAMS, "图片响应不支持 extract_path 提取")
    if spill_ctx.save_to_path is None and len(raw_bytes) <= MAX_INLINE_IMAGE_BYTES:
        return HttpResponseOutcome(
            result=HttpResponseResult(
                **common_fields,
                body_type="image",
                body=None,
                truncated=False,
                body_chars=0,
                saved_to_path=None,
            ),
            inline_image_bytes=raw_bytes,
        )
    saved_img = await _persist_bytes(raw_bytes, spill_ctx, ".png")
    return HttpResponseOutcome(
        result=HttpResponseResult(
            **common_fields,
            body_type="image",
            body=None,
            truncated=False,
            body_chars=0,
            saved_to_path=saved_img,
        )
    )


async def _build_text_outcome(
    response: httpx.Response,
    raw_bytes: bytes,
    common_fields: dict[str, Any],
    spill_ctx: _SpillTarget,
    max_body_chars: int,
    extract_path: str | None,
) -> HttpResponseOutcome:
    text = _decode_text(response, raw_bytes)
    explicit_saved = (
        await _persist_bytes(raw_bytes, spill_ctx, ".txt")
        if spill_ctx.save_to_path is not None
        else None
    )

    if extract_path is not None:
        extracted = _apply_extract_path(text, extract_path)
        serialized = json.dumps(extracted, ensure_ascii=False)
        body_type: BodyType = "json"
        preview_body: Any = extracted
        preview_text = serialized
        body_chars = len(serialized)
        default_ext = ".json"
    else:
        body_type = "text"
        preview_body = text
        preview_text = text
        body_chars = len(text)
        default_ext = ".txt"
        if _is_json_media_type(spill_ctx.media_type) and body_chars <= max_body_chars:
            try:
                preview_body = json.loads(text)
                body_type = "json"
            except json.JSONDecodeError:
                # 服务端虽声明 +json 媒体类型但返回非合法 JSON 文本时，安全降级为明文 text 返回
                pass

    if body_chars > max_body_chars:
        saved_path = explicit_saved or await _persist_bytes(
            raw_bytes,
            spill_ctx,
            default_ext,
            force_temp=True,
        )
        return HttpResponseOutcome(
            result=HttpResponseResult(
                **common_fields,
                body_type="text",
                body=preview_text[:max_body_chars],
                truncated=True,
                body_chars=body_chars,
                saved_to_path=saved_path,
            )
        )

    return HttpResponseOutcome(
        result=HttpResponseResult(
            **common_fields,
            body_type=body_type,
            body=preview_body,
            truncated=False,
            body_chars=body_chars,
            saved_to_path=explicit_saved,
        )
    )


async def build_http_response_result(
    response: httpx.Response,
    *,
    elapsed_ms: float,
    max_body_chars: int,
    temp_dir: Path,
    extract_path: str | None = None,
    save_to_path: str | None = None,
) -> HttpResponseOutcome:
    """将 httpx.Response 异步转换为遵循分流、JSONPath 提取与落盘策略的响应包装。

    Args:
        response: httpx 返回的完整响应对象。
        elapsed_ms: 本次请求总耗时（毫秒）。
        max_body_chars: 文本预览最大字符数上限。
        temp_dir: 超长文本、二进制或大图片自动落盘的临时目录。
        extract_path: 可选轻量 JSONPath 提取表达式（在截断前执行）。
        save_to_path: 可选显式落盘路径（支持文件路径或目录路径）。

    Returns:
        包含 HttpResponseResult 与可选内联 ImageContent 字节的 HttpResponseOutcome。

    Raises:
        ApiClientError: 对非 JSON/二进制响应执行 extract_path 或落盘写入失败时抛出。
    """
    raw_bytes = response.content
    final_url = str(response.url)
    media_type = parse_media_type(response.headers.get("content-type"))
    spill_ctx = _SpillTarget(
        save_to_path=save_to_path,
        temp_dir=temp_dir,
        final_url=final_url,
        headers=response.headers,
        media_type=media_type,
    )
    common_fields: dict[str, Any] = {
        "status_code": response.status_code,
        "reason_phrase": response.reason_phrase,
        "final_url": final_url,
        "redirect_count": len(response.history),
        "elapsed_ms": round(elapsed_ms, 2),
        "request_headers": headers_to_dict(response.request.headers),
        "headers": headers_to_dict(response.headers),
        "content_type": media_type,
        "body_bytes": len(raw_bytes),
    }

    if not raw_bytes:
        if extract_path is not None:
            raise ApiClientError(
                ErrorCode.INVALID_PARAMS,
                "响应正文为空，无法执行 extract_path 提取",
            )
        saved_empty = (
            await _persist_bytes(raw_bytes, spill_ctx, ".bin") if save_to_path is not None else None
        )
        return HttpResponseOutcome(
            result=HttpResponseResult(
                **common_fields,
                body_type="empty",
                body="",
                truncated=False,
                body_chars=0,
                saved_to_path=saved_empty,
            )
        )

    if _is_attachment(response.headers):
        return await _build_binary_outcome(
            raw_bytes,
            common_fields,
            spill_ctx,
            extract_path,
            "附件响应不支持 extract_path 提取",
        )

    if _is_raster_image(media_type):
        return await _build_image_outcome(raw_bytes, common_fields, spill_ctx, extract_path)

    if not _is_text_media_type(media_type, raw_bytes):
        return await _build_binary_outcome(
            raw_bytes,
            common_fields,
            spill_ctx,
            extract_path,
            "二进制响应不支持 extract_path 提取",
        )

    return await _build_text_outcome(
        response,
        raw_bytes,
        common_fields,
        spill_ctx,
        max_body_chars,
        extract_path,
    )
