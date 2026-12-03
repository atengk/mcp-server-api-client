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
WsPayloadFormat = Literal["text", "json", "hex"]
WsFrameType = Literal["text", "binary"]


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


def validate_positive_timeout(
    value: float | None,
    *,
    field_name: str = "timeout_seconds",
    allow_zero: bool = False,
) -> float | None:
    """校验超时秒数必须为有限正数（或可选允许 0）。

    Args:
        value: 待校验的超时秒数，为 None 时原样透传。
        field_name: 用于构造错误提示的字段名称。
        allow_zero: 是否允许传入 0（用于非阻塞软等待）。

    Returns:
        校验通过的浮点数或 None。

    Raises:
        ValueError: 数值为 NaN/Inf、负数或不符合正数边界时抛出。
    """
    if value is None:
        return None
    invalid = not math.isfinite(value) or (value < 0 if allow_zero else value <= 0)
    if invalid:
        desc = "非负有限数值" if allow_zero else "有限正数"
        raise ValueError(f"{field_name} 必须为{desc}，当前值: {value!r}")
    return value


def validate_http_url_and_payload(
    *,
    url: str,
    session: str | None,
    json_body: Any,
    data: dict[str, Any] | None,
    content: str | None,
    files: FilesMapping | None = None,
) -> None:
    """校验 HTTP/SSE/WS 上下文共享的 URL 协议约束与请求体互斥边界。

    Args:
        url: 目标 URL 或相对路径。
        session: 挂载的 ApiSession 名称，未挂载时要求 url 含 http/https 协议头。
        json_body: 可选 JSON 请求体。
        data: 可选表单字典请求体。
        content: 可选原始文本请求体。
        files: 可选 Multipart 上传文件映射。

    Raises:
        ValueError: URL 非法、非 http(s) 协议或请求体字段互斥冲突时抛出。
    """
    cleaned_url = url.strip()
    if session is None:
        validate_http_url(cleaned_url, allow_empty=False)
    else:
        parsed = urlparse(cleaned_url)
        if parsed.scheme and parsed.scheme.lower() not in ("http", "https"):
            raise ValueError(f"仅支持 http:// 或 https:// 协议，当前 URL 无效: {url!r}")

    if json_body is not None and any(x is not None for x in (data, content, files)):
        raise ValueError("请求体参数互斥：json 不能与 data、content 或 files 同时传入")
    if content is not None and any(x is not None for x in (data, files)):
        raise ValueError("请求体参数互斥：content 不能与 data 或 files 同时传入")


def validate_http_method(value: str) -> str:
    """校验并归一化 HTTP 方法名。

    Args:
        value: 原始 HTTP 方法字符串。

    Returns:
        去空白并转为全大写的标准 HTTP 方法名。

    Raises:
        ValueError: 方法名为空或包含非 ASCII Token 字符时抛出。
    """
    cleaned = value.strip().upper()
    if not cleaned or not cleaned.isascii() or not cleaned.replace("-", "").isalnum():
        raise ValueError(f"非法的 HTTP 方法: {value!r}")
    return cleaned


def validate_proxy_override(value: str | None) -> str | None:
    """校验可选 HTTP/HTTPS 代理 URL，保留空串以允许单次直连覆写。

    Args:
        value: 代理地址（None 表示继承，空串表示强制直连，非空串需为 http/https URL）。

    Returns:
        归一化后的代理地址、空串或 None。

    Raises:
        ValueError: 非空代理地址格式或协议非法时抛出。
    """
    if value is None:
        return None
    if value == "":
        return ""
    return validate_http_url(value, allow_empty=False)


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


class BaseNetworkTargetSpec(BaseModel):
    """HTTP、SSE 与 WebSocket 跨协议共享的目标网络参数与会话上下文校验基类。"""

    model_config = ConfigDict(frozen=True)

    url: str = Field(description="目标完整 URL 或挂载 ApiSession 时的相对路径")
    params: dict[str, Any] | None = Field(default=None, description="URL 查询参数映射")
    headers: dict[str, str] | None = Field(default=None, description="请求头键值对映射")
    cookies: dict[str, str] | None = Field(default=None, description="单次附加 Cookie 键值对")
    verify_ssl: bool | None = Field(
        default=None,
        description="是否校验服务端 TLS 证书（未传时继承 ApiSession 或默认 True）",
    )
    timeout_seconds: float | None = Field(
        default=None,
        description="建连与握手/读取超时秒数（未传时继承 ApiSession 或工具默认值）",
    )
    proxy: str | None = Field(default=None, description="可选 HTTP/HTTPS 代理 URL（空串强制直连）")
    session: str | None = Field(default=None, description="可选挂载的 ApiSession 名称")

    @field_validator("session")
    @classmethod
    def _validate_session(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_session_name(value)

    @field_validator("proxy")
    @classmethod
    def _validate_proxy(cls, value: str | None) -> str | None:
        return validate_proxy_override(value)

    @field_validator("timeout_seconds")
    @classmethod
    def _validate_timeout(cls, value: float | None) -> float | None:
        return validate_positive_timeout(value)


class BaseHttpTargetSpec(BaseNetworkTargetSpec):
    """HTTP 与 SSE 请求模型共享的方法、载荷及重定向校验基类。"""

    method: str = Field(default="GET", description="归一化后的 HTTP 方法名称")
    json_body: Any = Field(default=None, description="JSON 请求体内容")
    data: dict[str, Any] | None = Field(default=None, description="表单字段字典")
    content: str | None = Field(default=None, description="原始文本请求体")
    follow_redirects: bool | None = Field(
        default=None,
        description="是否自动跟随 3xx 重定向（未传时继承 ApiSession 或默认 True）",
    )

    @field_validator("method")
    @classmethod
    def _validate_method(cls, value: str) -> str:
        return validate_http_method(value)

    def _payload_files(self) -> FilesMapping | None:
        return None

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> BaseHttpTargetSpec:
        validate_http_url_and_payload(
            url=self.url,
            session=self.session,
            json_body=self.json_body,
            data=self.data,
            content=self.content,
            files=self._payload_files(),
        )
        return self


class HttpRequestSpec(BaseHttpTargetSpec):
    """单次 HTTP/HTTPS 请求经过前置校验后的强契约规格模型。"""

    files: FilesMapping | None = Field(
        default=None,
        description="Multipart 上传文件映射，支持路径字符串、列表或描述符对象",
    )
    max_body_chars: int | None = Field(default=None, description="文本正文预览截断字符上限")
    extract_path: str | None = Field(
        default=None,
        description="可选轻量 JSONPath 局部提取表达式（在截断前执行）",
    )
    save_to_path: str | None = Field(
        default=None,
        description="可选响应落盘路径（支持文件路径或目录路径）",
    )

    def _payload_files(self) -> FilesMapping | None:
        return self.files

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


class SseBaseRequestSpec(BaseHttpTargetSpec):
    """SSE 单次采集与后台长订阅共用的 HTTP 请求入参校验模型。"""


class SseRequestSpec(SseBaseRequestSpec):
    """sse_request 单次限时流读取参数规格模型。"""

    idle_timeout_seconds: float | None = Field(
        default=None,
        description="可选事件空闲间隔超时秒数",
    )
    max_events: int = Field(default=100, ge=1, description="单次最多采集事件条数")
    stop_on_done: bool = Field(
        default=True,
        description="收到 data == '[DONE]' 时是否视为流正常结束",
    )
    parse_json: bool = Field(
        default=False,
        description="是否自动将合法 JSON 事件 data 解析为对象",
    )

    @field_validator("idle_timeout_seconds")
    @classmethod
    def _check_idle_timeout(cls, value: float | None) -> float | None:
        return validate_positive_timeout(value, field_name="idle_timeout_seconds")


class SseEventItem(BaseModel):
    """单条解析后的 W3C SSE 事件结构模型。"""

    model_config = ConfigDict(frozen=True)

    seq: int = Field(description="单调递增事件序号（从 1 开始）")
    id: str | None = Field(default=None, description="W3C SSE 事件 id 字段（沿用 lastEventId）")
    event: str = Field(default="message", description="事件类型名称，默认 message")
    data: Any = Field(description="事件载荷（默认原始字符串；parse_json=True 时尽量解析为 JSON）")


class SseRequestResult(BaseModel):
    """sse_request 单次限时采集返回的聚合结果模型。"""

    model_config = ConfigDict(frozen=True)

    status_code: int = Field(description="HTTP 响应状态码")
    final_url: str = Field(description="最终请求 URL")
    headers: dict[str, str | list[str]] = Field(default_factory=dict, description="响应头原样映射")
    events: list[SseEventItem] = Field(default_factory=list, description="采集到的 SSE 事件列表")
    done_received: bool = Field(default=False, description="是否捕获到 [DONE] 结束标志")
    eof: bool = Field(default=False, description="流是否已自然结束")
    timed_out: bool = Field(default=False, description="是否因总超时或空闲超时提前结束")
    elapsed_ms: float = Field(description="本次采集总耗时（毫秒）")


class SseConnectResult(BaseModel):
    """sse_connect 握手成功创建的 SseSubscription 描述模型。"""

    model_config = ConfigDict(frozen=True)

    sse_id: str = Field(description="SseSubscription 全局唯一标识符")
    status_code: int = Field(description="握手响应状态码")
    final_url: str = Field(description="握手最终请求 URL")
    headers: dict[str, str | list[str]] = Field(default_factory=dict, description="握手响应头映射")
    session: str | None = Field(default=None, description="关联的 ApiSession 名称")


class SseReadEventsResult(BaseModel):
    """sse_read_events 读取到的事件批次与游标状态模型。"""

    model_config = ConfigDict(frozen=True)

    sse_id: str = Field(description="目标 SseSubscription 标识")
    events: list[SseEventItem] = Field(
        default_factory=list, description="本次读取到的 SSE 事件列表"
    )
    dropped_count: int = Field(default=0, description="因环形缓冲溢出而错过的事件数量")
    timed_out: bool = Field(default=False, description="软等待期间是否因未到新事件而超时")
    closed: bool = Field(default=False, description="底层流是否已关闭或结束")
    error: str | None = Field(default=None, description="异常断开时的诊断原因")


class SseSubscriptionSummary(BaseModel):
    """sse_list 返回的单条 SseSubscription 概览信息。"""

    model_config = ConfigDict(frozen=True)

    sse_id: str = Field(description="SseSubscription 唯一标识")
    url: str = Field(description="订阅目标 URL")
    method: str = Field(description="HTTP 请求方法")
    status_code: int = Field(description="握手状态码")
    session: str | None = Field(default=None, description="关联的 ApiSession 名称")
    closed: bool = Field(description="流是否已关闭")
    error: str | None = Field(default=None, description="流异常结束原因")
    buffered_count: int = Field(description="当前环形缓冲内保留事件条数")
    unread_count: int = Field(description="内置游标之后待消费事件数")
    dropped_count: int = Field(description="该订阅累计发生环形淘汰的事件总数")
    last_seq: int = Field(description="最新接收到的事件序号")
    idle_seconds: float = Field(description="距最近一次收包或读取的空闲秒数")


class SseListResult(BaseModel):
    """sse_list 返回的订阅池快照模型。"""

    model_config = ConfigDict(frozen=True)

    subscriptions: list[SseSubscriptionSummary] = Field(
        default_factory=list,
        description="活跃或尚未关闭清理的 SseSubscription 概览列表",
    )
    total: int = Field(description="订阅总数")


class SseCloseResult(BaseModel):
    """sse_close 返回的幂等关闭结果模型。"""

    model_config = ConfigDict(frozen=True)

    sse_id: str = Field(description="目标 SseSubscription 标识")
    closed: bool = Field(description="本次调用是否实际关闭并移除了订阅")
    found: bool = Field(description="关闭前订阅是否存在")


def validate_ws_target(url: str, *, session: str | None) -> str:
    """校验 WebSocket 请求的目标 URL 或相对路径。

    Args:
        url: 目标 WebSocket URL 或挂载 ApiSession 时的相对路径。
        session: 可选 ApiSession 名称。

    Returns:
        去除首尾空白后的目标字符串。

    Raises:
        ValueError: URL 为空、无会话时非 ws(s):// 或含非法协议头时抛出。
    """
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("WebSocket URL 不能为空")
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if session is None:
        if scheme not in ("ws", "wss") or not parsed.netloc:
            raise ValueError(f"无会话模式下仅支持有效的 ws:// 或 wss:// URL，当前值: {url!r}")
    elif scheme and (scheme not in ("ws", "wss", "http", "https") or not parsed.netloc):
        raise ValueError(f"WebSocket URL 协议无效: {url!r}")
    return cleaned


class WsBaseTargetSpec(BaseNetworkTargetSpec):
    """WebSocket 单次短交互与后台 WsConnection 建连共享的参数校验模型。"""

    @model_validator(mode="after")
    def _validate_url(self) -> WsBaseTargetSpec:
        validate_ws_target(self.url, session=self.session)
        return self


class WsSendOnceSpec(WsBaseTargetSpec):
    """ws_send_once 一次性短交互请求规格模型。"""

    message: Any = Field(description="待发送消息（依据 format 解释为文本、JSON 对象或 Hex 字节串）")
    format: WsPayloadFormat = Field(default="text", description="发送帧载荷格式：text、json 或 hex")
    max_messages: int = Field(default=1, ge=1, description="断开前最多接收的响应消息条数")


class WsMessageItem(BaseModel):
    """单条解析后的 WebSocket 接收消息结构模型。"""

    model_config = ConfigDict(frozen=True)

    seq: int = Field(description="单调递增消息序号（从 1 开始）")
    frame_type: WsFrameType = Field(description="接收帧类型：text 或 binary")
    data: str = Field(description="文本帧原始字符串或二进制帧的小写 Hex 编码字符串")
    byte_length: int = Field(description="接收帧原始字节长度")


class WsSendOnceResult(BaseModel):
    """ws_send_once 一次性 WebSocket 交互返回的结构化结果模型。"""

    model_config = ConfigDict(frozen=True)

    url: str = Field(description="实际连接的 WebSocket URL")
    status_code: int | None = Field(default=None, description="握手升级 HTTP 状态码（通常为 101）")
    headers: dict[str, str | list[str]] = Field(
        default_factory=dict,
        description="握手响应头原样透明回显",
    )
    sent_format: WsPayloadFormat = Field(description="本次发送使用的格式（text/json/hex）")
    sent_bytes: int = Field(description="发送帧的有效字节数")
    messages: list[WsMessageItem] = Field(
        default_factory=list,
        description="断连前采集到的响应消息列表",
    )
    timed_out: bool = Field(
        default=False,
        description="未收满 max_messages 前是否触发等待超时",
    )
    closed: bool = Field(default=False, description="接收期间对端是否主动关闭了连接")
    close_code: int | None = Field(default=None, description="对端主动关闭时的 RFC 6455 状态码")
    close_reason: str | None = Field(default=None, description="对端主动关闭时的原因说明")
    elapsed_ms: float = Field(description="本次连接收发总耗时（毫秒）")


class WsConnectResult(BaseModel):
    """ws_connect 握手成功创建的后台 WsConnection 描述模型。"""

    model_config = ConfigDict(frozen=True)

    ws_id: str = Field(description="WsConnection 全局唯一标识符")
    url: str = Field(description="握手建连的目标 WebSocket URL")
    status_code: int | None = Field(default=None, description="握手升级 HTTP 状态码")
    headers: dict[str, str | list[str]] = Field(
        default_factory=dict,
        description="握手响应头透明回显",
    )
    session: str | None = Field(default=None, description="关联的 ApiSession 名称")


class WsSendResult(BaseModel):
    """ws_send 发送消息后的确认结果模型。"""

    model_config = ConfigDict(frozen=True)

    ws_id: str = Field(description="目标 WsConnection 标识")
    sent_format: WsPayloadFormat = Field(description="本次发送使用的格式（text/json/hex）")
    sent_bytes: int = Field(description="发送帧的有效字节长度")


class WsRecvResult(BaseModel):
    """ws_recv 从环形缓冲读取到的消息批次与连接状态模型。"""

    model_config = ConfigDict(frozen=True)

    ws_id: str = Field(description="目标 WsConnection 标识")
    messages: list[WsMessageItem] = Field(
        default_factory=list,
        description="本次读取到的 WebSocket 消息列表",
    )
    dropped_count: int = Field(default=0, description="因环形缓冲淘汰而错过的消息条数")
    timed_out: bool = Field(default=False, description="软等待期间是否因未到新消息而超时")
    closed: bool = Field(default=False, description="底层 WebSocket 连接是否已关闭")
    close_code: int | None = Field(default=None, description="连接关闭时的 RFC 6455 状态码")
    close_reason: str | None = Field(default=None, description="连接关闭原因说明")
    error: str | None = Field(default=None, description="异常断开时的诊断信息")


class WsConnectionSummary(BaseModel):
    """ws_list 返回的单条 WsConnection 概览信息。"""

    model_config = ConfigDict(frozen=True)

    ws_id: str = Field(description="WsConnection 唯一标识")
    url: str = Field(description="连接目标 WebSocket URL")
    session: str | None = Field(default=None, description="关联的 ApiSession 名称")
    closed: bool = Field(description="连接是否已关闭")
    close_code: int | None = Field(default=None, description="关闭状态码")
    close_reason: str | None = Field(default=None, description="关闭原因说明")
    error: str | None = Field(default=None, description="异常断开诊断描述")
    buffered_count: int = Field(description="当前环形缓冲内保留消息数")
    unread_count: int = Field(description="内置游标之后待消费消息数")
    dropped_count: int = Field(description="该连接累计发生环形淘汰的消息总数")
    last_seq: int = Field(description="最新接收到的消息序号")
    idle_seconds: float = Field(description="距最近一次收发或读取的空闲秒数")


class WsListResult(BaseModel):
    """ws_list 返回的连接池快照模型。"""

    model_config = ConfigDict(frozen=True)

    connections: list[WsConnectionSummary] = Field(
        default_factory=list,
        description="活跃或尚未关闭清理的 WsConnection 概览列表",
    )
    total: int = Field(description="连接总数")


class WsCloseResult(BaseModel):
    """ws_close 返回的幂等关闭结果模型。"""

    model_config = ConfigDict(frozen=True)

    ws_id: str = Field(description="目标 WsConnection 标识")
    closed: bool = Field(description="本次调用是否实际关闭并移除了连接")
    found: bool = Field(description="关闭前连接是否存在")
