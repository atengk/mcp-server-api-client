"""HTTP 请求参数校验与响应结果输出的 Pydantic v2 强契约模型定义。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import math
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from mcp_server_api_client.jsonpath import parse_jsonpath

BodyType = Literal["empty", "text", "json", "binary", "image"]


class FileUploadSpec(BaseModel):
    """Multipart 单文件上传描述符模型。"""

    model_config = ConfigDict(frozen=True)

    path: str = Field(description="本地待上传文件的路径")
    filename: str | None = Field(
        default=None,
        description="可选覆盖上传表单中的文件名，默认取本地文件名",
    )
    content_type: str | None = Field(
        default=None,
        description="可选覆盖上传部分的 Content-Type，默认按扩展名推断",
    )

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("上传文件路径不能为空")
        return cleaned


FileInputItem = str | FileUploadSpec
FilesMapping = dict[str, FileInputItem | list[FileInputItem]]


class HttpRequestSpec(BaseModel):
    """单次 HTTP/HTTPS 请求经过前置校验后的强契约规格模型。"""

    model_config = ConfigDict(frozen=True)

    url: str = Field(description="目标完整 HTTP/HTTPS URL")
    method: str = Field(default="GET", description="归一化后的 HTTP 方法名称")
    params: dict[str, Any] | None = Field(default=None, description="URL 查询参数映射")
    headers: dict[str, str] | None = Field(default=None, description="请求头键值对映射")
    json_body: Any = Field(default=None, description="JSON 请求体内容")
    data: dict[str, Any] | None = Field(default=None, description="表单字段字典")
    content: str | None = Field(default=None, description="原始文本请求体")
    files: FilesMapping | None = Field(
        default=None,
        description="Multipart 上传文件映射，支持路径字符串、列表或描述符对象",
    )
    cookies: dict[str, str] | None = Field(default=None, description="单次附加 Cookie 键值对")
    verify_ssl: bool = Field(default=True, description="是否校验服务端 TLS 证书")
    follow_redirects: bool = Field(default=True, description="是否自动跟随 3xx 重定向")
    timeout_seconds: float = Field(default=30.0, description="连接与读取超时秒数")
    proxy: str | None = Field(default=None, description="可选 HTTP/HTTPS 代理 URL")
    max_body_chars: int | None = Field(default=None, description="文本正文预览截断字符上限")
    extract_path: str | None = Field(
        default=None,
        description="可选轻量 JSONPath 局部提取表达式（在截断前执行）",
    )
    save_to_path: str | None = Field(
        default=None,
        description="可选响应落盘路径（支持文件路径或目录路径）",
    )

    @field_validator("method")
    @classmethod
    def _validate_method(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not cleaned or not cleaned.isascii() or not cleaned.replace("-", "").isalnum():
            raise ValueError(f"非法的 HTTP 方法: {value!r}")
        return cleaned

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("请求 URL 不能为空")
        parsed = urlparse(cleaned)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"URL 必须包含有效的 http:// 或 https:// 协议与主机地址: {value!r}")
        return cleaned

    @field_validator("proxy")
    @classmethod
    def _validate_proxy(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("proxy 参数不能为空字符串")
        parsed = urlparse(cleaned)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"仅支持 http:// 或 https:// 代理地址，当前值无效: {value!r}")
        return cleaned

    @field_validator("timeout_seconds")
    @classmethod
    def _validate_timeout(cls, value: float) -> float:
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"timeout_seconds 必须为有限正数，当前值: {value!r}")
        return value

    @field_validator("max_body_chars")
    @classmethod
    def _validate_max_body_chars(cls, value: int | None) -> int | None:
        if value is not None and value < 1:
            raise ValueError("max_body_chars 必须大于等于 1")
        return value

    @field_validator("extract_path")
    @classmethod
    def _validate_extract_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parse_jsonpath(value)
        return value.strip()

    @field_validator("save_to_path")
    @classmethod
    def _validate_save_to_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("save_to_path 不能为空字符串")
        return value

    @model_validator(mode="after")
    def _validate_payload_exclusivity(self) -> HttpRequestSpec:
        # 仅允许 files 与 data 共存（Multipart 附带表单字段）；其余组合互斥
        if self.json_body is not None and any(
            x is not None for x in (self.data, self.content, self.files)
        ):
            raise ValueError("请求体参数互斥：json 不能与 data、content 或 files 同时传入")
        if self.content is not None and any(x is not None for x in (self.data, self.files)):
            raise ValueError("请求体参数互斥：content 不能与 data 或 files 同时传入")
        return self


class HttpResponseResult(BaseModel):
    """http_request 工具返回的结构化 HTTP 响应结果模型。"""

    model_config = ConfigDict(frozen=True)

    status_code: int = Field(description="HTTP 响应状态码（如 200、404、500）")
    reason_phrase: str = Field(description="HTTP 状态短语（如 OK、Not Found）")
    final_url: str = Field(description="跟随重定向后的最终请求 URL")
    redirect_count: int = Field(description="实际发生并跟随的 HTTP 重定向次数")
    elapsed_ms: float = Field(description="请求总耗时（毫秒）")
    request_headers: dict[str, str | list[str]] = Field(
        default_factory=dict,
        description="最终发出的生效请求头原样快照（遵循 ADR-0001 不做掩码脱敏）",
    )
    headers: dict[str, str | list[str]] = Field(
        default_factory=dict,
        description="响应头原样映射（同名多值响应头如 Set-Cookie 以列表保留）",
    )
    content_type: str | None = Field(
        default=None,
        description="归一化后的响应 Content-Type 媒体类型（不含 charset 等参数）",
    )
    body_type: BodyType = Field(
        description="响应载荷分类标识（empty / text / json / binary / image）",
    )
    body: Any = Field(
        default=None,
        description="响应正文内容（json 为对象，text/截断为串，empty 为空串，媒体为 None）",
    )
    truncated: bool = Field(
        default=False,
        description="文本响应是否因超出 max_body_chars 而发生截断预览",
    )
    body_chars: int = Field(default=0, description="原始文本解码后的字符总长度")
    body_bytes: int = Field(default=0, description="原始响应体字节总长度")
    saved_to_path: str | None = Field(
        default=None,
        description="超长文本、二进制、大图片或显式 save_to_path 落盘后的文件路径",
    )
