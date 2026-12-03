"""HTTP 请求、响应结果与 ApiSession 会话管理的 Pydantic v2 强契约模型定义。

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


def validate_http_url(value: str, *, allow_empty: bool = False) -> str | None:
    """校验并规范化 HTTP/HTTPS URL 字符串。

    Args:
        value: 待校验的 URL 字符串。
        allow_empty: 是否允许空字符串代表清空或直连覆写。

    Returns:
        去除首尾空白后的合法 URL；allow_empty=True 且传入空串时返回 None。

    Raises:
        ValueError: URL 协议非 http/https 或缺少主机地址时抛出。
    """
    cleaned = value.strip()
    if not cleaned:
        if allow_empty:
            return None
        raise ValueError("URL 不能为空")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"URL 必须包含有效的 http:// 或 https:// 协议与主机地址: {value!r}")
    return cleaned


def validate_session_name(value: str) -> str:
    """校验并规范化 ApiSession 名称，不允许空字符串或纯空白。"""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("session 名称不能为空")
    return cleaned


def validate_positive_timeout(value: float | None) -> float | None:
    """校验超时秒数必须为有限正数。"""
    if value is None:
        return None
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"timeout_seconds 必须为有限正数，当前值: {value!r}")
    return value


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

    url: str = Field(description="目标完整 URL 或挂载 ApiSession 时的相对路径")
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
    verify_ssl: bool | None = Field(
        default=None,
        description="是否校验服务端 TLS 证书（未传时继承 ApiSession 或默认 True）",
    )
    follow_redirects: bool | None = Field(
        default=None,
        description="是否自动跟随 3xx 重定向（未传时继承 ApiSession 或默认 True）",
    )
    timeout_seconds: float | None = Field(
        default=None,
        description="连接与读取超时秒数（未传时继承 ApiSession 或默认 30.0）",
    )
    proxy: str | None = Field(default=None, description="可选 HTTP/HTTPS 代理 URL")
    session: str | None = Field(default=None, description="可选挂载的 ApiSession 名称")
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

    @field_validator("session")
    @classmethod
    def _validate_session(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_session_name(value)

    @field_validator("proxy")
    @classmethod
    def _validate_proxy(cls, value: str | None) -> str | None:
        if value is None:
            return None
        # 允许显式传入 "" 用于单次覆盖 ApiSession.proxy 切回直连
        if value == "":
            return ""
        return validate_http_url(value, allow_empty=False)

    @field_validator("timeout_seconds")
    @classmethod
    def _validate_timeout(cls, value: float | None) -> float | None:
        return validate_positive_timeout(value)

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
    def _validate_cross_fields(self) -> HttpRequestSpec:
        # 1. 无 ApiSession 时 url 必须为完整 http(s):// 地址；有 ApiSession 时允许相对路径
        cleaned_url = self.url.strip()
        if self.session is None:
            validate_http_url(cleaned_url, allow_empty=False)
        else:
            parsed = urlparse(cleaned_url)
            if parsed.scheme and parsed.scheme.lower() not in ("http", "https"):
                raise ValueError(f"仅支持 http:// 或 https:// 协议，当前 URL 无效: {self.url!r}")

        # 2. 仅允许 files 与 data 共存（Multipart 附带表单字段）；其余组合互斥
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


class SessionCookieItem(BaseModel):
    """ApiSession CookieJar 中单条 Cookie 详情模型（遵循 ADR-0001 原样展示）。"""

    model_config = ConfigDict(frozen=True)

    name: str = Field(description="Cookie 名称")
    value: str = Field(description="Cookie 原值")
    domain: str = Field(description="作用域主机名")
    path: str = Field(description="作用域路径")
    expires: int | None = Field(default=None, description="过期 Unix 时间戳（会话 Cookie 为 None）")
    secure: bool = Field(default=False, description="是否仅限 HTTPS 发送")


class ApiSessionSnapshot(BaseModel):
    """session_set 与 session_get 返回的 ApiSession 完整状态快照。"""

    model_config = ConfigDict(frozen=True)

    session: str = Field(description="ApiSession 唯一名称")
    base_url: str | None = Field(default=None, description="会话基础 URL（可选）")
    headers: dict[str, str] = Field(default_factory=dict, description="默认请求头映射（原样展示）")
    cookies: list[SessionCookieItem] = Field(
        default_factory=list,
        description="当前 CookieJar 中保留的全部 Cookie 条目",
    )
    verify_ssl: bool = Field(default=True, description="默认是否校验 TLS 证书")
    follow_redirects: bool = Field(default=True, description="默认是否自动跟随重定向")
    timeout_seconds: float = Field(default=30.0, description="默认请求超时秒数")
    proxy: str | None = Field(default=None, description="默认代理 URL")


class ApiSessionSummary(BaseModel):
    """session_list 返回的单条 ApiSession 概览条目。"""

    model_config = ConfigDict(frozen=True)

    session: str = Field(description="ApiSession 唯一名称")
    base_url: str | None = Field(default=None, description="会话基础 URL")
    header_count: int = Field(description="默认请求头条目数量")
    cookie_count: int = Field(description="CookieJar 中的 Cookie 数量")
    verify_ssl: bool = Field(description="默认 TLS 校验开关")
    proxy: str | None = Field(default=None, description="默认代理 URL")


class SessionListResult(BaseModel):
    """session_list 返回的活跃 ApiSession 列表结果。"""

    model_config = ConfigDict(frozen=True)

    sessions: list[ApiSessionSummary] = Field(
        default_factory=list,
        description="活跃 ApiSession 概览列表（无会话时为空列表）",
    )
    total: int = Field(description="活跃 ApiSession 总数")


class SessionClearResult(BaseModel):
    """session_clear 返回的幂等清理结果。"""

    model_config = ConfigDict(frozen=True)

    session: str = Field(description="目标 ApiSession 名称")
    cleared: bool = Field(description="本次调用是否实际移除了会话")
    found: bool = Field(description="清理前该会话是否存在")


class SessionSetSpec(BaseModel):
    """session_set 工具入参经过前置校验后的增量更新规格模型。"""

    model_config = ConfigDict(frozen=True)

    session: str = Field(description="目标 ApiSession 唯一名称")
    base_url: str | None = Field(default=None, description="可选基础 URL（传空串清空）")
    headers: dict[str, str | None] | None = Field(
        default=None,
        description="可选默认请求头增量映射（None 值删键）",
    )
    cookies: dict[str, str | None] | None = Field(
        default=None,
        description="可选 Cookie 增量映射（None 值删键）",
    )
    verify_ssl: bool | None = Field(default=None, description="可选默认 TLS 校验开关")
    follow_redirects: bool | None = Field(default=None, description="可选默认重定向跟随开关")
    timeout_seconds: float | None = Field(default=None, description="可选默认超时秒数")
    proxy: str | None = Field(default=None, description="可选默认代理 URL（传空串清空）")

    @field_validator("session")
    @classmethod
    def _check_session(cls, value: str) -> str:
        return validate_session_name(value)

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        # 保留 "" 语义以区分“未传（维持现状）”与“传空串（显式清空）”
        if not value.strip():
            return ""
        validated = validate_http_url(value, allow_empty=False)
        assert validated is not None
        return validated

    @field_validator("proxy")
    @classmethod
    def _check_proxy(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            return ""
        validated = validate_http_url(value, allow_empty=False)
        assert validated is not None
        return validated

    @field_validator("timeout_seconds")
    @classmethod
    def _check_timeout(cls, value: float | None) -> float | None:
        return validate_positive_timeout(value)
