"""命令行参数、环境变量契约解析与服务端受管日志配置模块。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import argparse
import ipaddress
import logging
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator

TransportMode = Literal["stdio", "sse", "streamable-http"]
LogLevelName = Literal["DEBUG", "INFO", "WARNING", "ERROR"]

VALID_TRANSPORTS: tuple[TransportMode, ...] = ("stdio", "sse", "streamable-http")
VALID_LOG_LEVELS: tuple[LogLevelName, ...] = ("DEBUG", "INFO", "WARNING", "ERROR")
LOGGER_NAME = "mcp_server_api_client"


def default_temp_dir() -> Path:
    """返回系统临时目录下默认的响应落盘目录路径。"""
    return Path(tempfile.gettempdir()) / "mcp-server-api-client"


class ServerConfig(BaseModel):
    """MCP 服务端运行期不可变配置模型。"""

    model_config = ConfigDict(frozen=True)

    transport: TransportMode = Field(
        default="stdio",
        description="MCP 传输协议模式（stdio、sse 或 streamable-http）",
    )
    host: str = Field(
        default="127.0.0.1",
        description="sse 或 streamable-http 模式绑定的监听地址",
    )
    port: int = Field(
        default=8000,
        ge=1,
        le=65535,
        description="sse 或 streamable-http 模式绑定的监听端口 (1-65535)",
    )
    auth_token: str | None = Field(
        default=None,
        description="远端 HTTP 传输模式的可选 Bearer 鉴权令牌",
    )
    log_level: LogLevelName = Field(
        default="INFO",
        description="严格输出至 stderr 的日志级别",
    )
    check: bool = Field(
        default=False,
        description="是否执行运行环境自检探针（--check / --doctor）并退出",
    )
    show_version: bool = Field(
        default=False,
        description="是否仅打印版本号并退出",
    )
    max_sse_connections: int = Field(
        default=20,
        ge=1,
        description="SseSubscription 后台订阅池最大活跃数",
    )
    max_ws_connections: int = Field(
        default=20,
        ge=1,
        description="WsConnection 后台连接池最大活跃数",
    )
    ring_buffer_size: int = Field(
        default=200,
        ge=1,
        description="单个 SSE/WebSocket 后台连接保留的环形缓冲条目上限",
    )
    idle_timeout_seconds: float = Field(
        default=600.0,
        gt=0.0,
        description="SSE/WebSocket 后台连接空闲自动回收秒数",
    )
    max_body_chars: int = Field(
        default=32768,
        ge=1,
        description="文本响应正文返回前的默认预览字符截断上限",
    )
    temp_dir: Path = Field(
        default_factory=default_temp_dir,
        description="下载文件、二进制或超长响应自动落盘的默认临时目录",
    )

    @field_validator("host")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("监听地址 host 不能为空")
        return cleaned

    @field_validator("auth_token")
    @classmethod
    def _normalize_auth_token(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned if cleaned else None


def is_loopback_host(host: str) -> bool:
    """判断给定监听地址是否仅限本机回环访问。

    Args:
        host: 待校验的主机名或 IP 字面量。

    Returns:
        属于本机回环地址时返回 True，否则返回 False。
    """
    normalized = host.strip().strip("[]").lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def configure_logging(level: LogLevelName = "INFO") -> logging.Logger:
    """初始化严格绑定至 stderr 的受管日志记录器，保证 stdio JSON-RPC 通道纯净。

    Args:
        level: 日志输出级别名称（DEBUG、INFO、WARNING、ERROR）。

    Returns:
        已配置完成的模块级标准日志器。
    """
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
        force=True,
    )
    return logging.getLogger(LOGGER_NAME)


def build_parser() -> argparse.ArgumentParser:
    """构建服务端命令行参数解析器。

    Returns:
        包含全部传输、鉴权、日志与自检参数的 ArgumentParser 实例。
    """
    epilog_text = (
        "环境变量对照 (优先级低于 CLI 参数，高于内置默认值):\n"
        "  MCP_API_CLIENT_TRANSPORT            传输模式 (stdio | sse | streamable-http)\n"
        "  MCP_API_CLIENT_HOST                 监听地址 (默认: 127.0.0.1)\n"
        "  MCP_API_CLIENT_PORT                 监听端口 (默认: 8000)\n"
        "  MCP_API_CLIENT_AUTH_TOKEN           远端 Bearer 鉴权令牌\n"
        "  MCP_API_CLIENT_LOG_LEVEL            日志级别 (DEBUG | INFO | WARNING | ERROR)\n"
        "  MCP_API_CLIENT_MAX_SSE_CONNECTIONS  SseSubscription 订阅池上限 (默认: 20)\n"
        "  MCP_API_CLIENT_MAX_WS_CONNECTIONS   WsConnection 连接池上限 (默认: 20)\n"
        "  MCP_API_CLIENT_RING_BUFFER_SIZE     单连接环形缓冲上限 (默认: 200)\n"
        "  MCP_API_CLIENT_IDLE_TIMEOUT_SECONDS 连接空闲回收秒数 (默认: 600)\n"
        "  MCP_API_CLIENT_MAX_BODY_CHARS       文本预览截断上限 (默认: 32768)\n"
        "  MCP_API_CLIENT_TEMP_DIR             默认响应落盘临时目录\n"
    )
    parser = argparse.ArgumentParser(
        prog="mcp-server-api-client",
        description="面向 AI Agent 的零配置通用 API 联调客户端 MCP Server",
        epilog=epilog_text,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-v",
        "--version",
        action="store_true",
        default=False,
        help="输出当前版本号并退出",
    )
    parser.add_argument(
        "--check",
        "--doctor",
        dest="check",
        action="store_true",
        default=False,
        help="执行运行环境自检探针并输出 JSON 诊断报告",
    )
    parser.add_argument(
        "-t",
        "--transport",
        choices=VALID_TRANSPORTS,
        default=None,
        help="MCP 传输协议模式 (可选: stdio, sse, streamable-http；默认: stdio)",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="sse 或 streamable-http 模式绑定的监听地址 (默认: 127.0.0.1)",
    )
    parser.add_argument(
        "-p",
        "--port",
        type=int,
        default=None,
        help="sse 或 streamable-http 模式绑定的监听端口 (默认: 8000)",
    )
    parser.add_argument(
        "--auth-token",
        dest="auth_token",
        default=None,
        help="启用 sse 或 streamable-http 时的 Bearer 鉴权令牌",
    )
    parser.add_argument(
        "--log-level",
        dest="log_level",
        type=str.upper,
        choices=VALID_LOG_LEVELS,
        default=None,
        help="日志级别（默认: INFO，严格输出到 stderr）",
    )
    return parser


def _env_str(env_map: Mapping[str, str], key: str) -> str | None:
    raw = env_map.get(key)
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped if stripped else None


def _env_int(env_map: Mapping[str, str], key: str, default: int) -> int:
    raw = _env_str(env_map, key)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {key} 必须为整数，当前值: {raw!r}") from exc


def _env_float(env_map: Mapping[str, str], key: str, default: float) -> float:
    raw = _env_str(env_map, key)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {key} 必须为数值，当前值: {raw!r}") from exc


def parse_config(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> ServerConfig:
    """按 CLI 参数 > MCP_API_CLIENT_* 环境变量 > 默认值 优先级构建运行配置。

    Args:
        argv: 命令行参数序列；为 None 时默认读取 sys.argv[1:]。
        env: 环境变量映射；为 None 时默认读取 os.environ。

    Returns:
        校验通过的不可变 ServerConfig 实例。

    Raises:
        ValueError: 当环境变量类型、枚举值或数值边界非法时抛出。
    """
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.version:
        return ServerConfig(show_version=True)

    env_map = env if env is not None else os.environ

    raw_transport = (
        args.transport
        if args.transport is not None
        else _env_str(env_map, "MCP_API_CLIENT_TRANSPORT")
    )
    transport_val = raw_transport if raw_transport is not None else "stdio"
    if transport_val not in VALID_TRANSPORTS:
        raise ValueError(
            f"环境变量 MCP_API_CLIENT_TRANSPORT 非法: {transport_val!r}，可选: {VALID_TRANSPORTS}"
        )

    raw_log_level = (
        args.log_level
        if args.log_level is not None
        else _env_str(env_map, "MCP_API_CLIENT_LOG_LEVEL")
    )
    log_level_val = (raw_log_level if raw_log_level is not None else "INFO").upper()
    if log_level_val not in VALID_LOG_LEVELS:
        raise ValueError(
            f"环境变量 MCP_API_CLIENT_LOG_LEVEL 非法: {log_level_val!r}，可选: {VALID_LOG_LEVELS}"
        )

    host = (
        args.host
        if args.host is not None
        else (_env_str(env_map, "MCP_API_CLIENT_HOST") or "127.0.0.1")
    )
    port = args.port if args.port is not None else _env_int(env_map, "MCP_API_CLIENT_PORT", 8000)
    auth_token = (
        args.auth_token
        if args.auth_token is not None
        else _env_str(env_map, "MCP_API_CLIENT_AUTH_TOKEN")
    )
    temp_dir_raw = _env_str(env_map, "MCP_API_CLIENT_TEMP_DIR")
    temp_dir = Path(temp_dir_raw) if temp_dir_raw is not None else default_temp_dir()

    return ServerConfig(
        transport=cast(TransportMode, transport_val),
        host=host,
        port=port,
        auth_token=auth_token,
        log_level=cast(LogLevelName, log_level_val),
        check=bool(args.check),
        max_sse_connections=_env_int(env_map, "MCP_API_CLIENT_MAX_SSE_CONNECTIONS", 20),
        max_ws_connections=_env_int(env_map, "MCP_API_CLIENT_MAX_WS_CONNECTIONS", 20),
        ring_buffer_size=_env_int(env_map, "MCP_API_CLIENT_RING_BUFFER_SIZE", 200),
        idle_timeout_seconds=_env_float(env_map, "MCP_API_CLIENT_IDLE_TIMEOUT_SECONDS", 600.0),
        max_body_chars=_env_int(env_map, "MCP_API_CLIENT_MAX_BODY_CHARS", 32768),
        temp_dir=temp_dir,
    )
