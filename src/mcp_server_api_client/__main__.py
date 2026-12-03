"""mcp-server-api-client 命令行启动入口模块。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable, Sequence
from typing import Literal

from mcp.server.mcpserver import MCPServer

from mcp_server_api_client import __version__
from mcp_server_api_client.server import create_mcp_server

TransportMode = Literal["stdio", "sse", "streamable-http"]


def configure_logging(level: str = "INFO") -> logging.Logger:
    """初始化严格输出至标准错误流 (stderr) 的受管日志器，避免污染 stdio JSON-RPC 通道。

    Args:
        level: 日志级别名称，如 DEBUG、INFO、WARNING、ERROR。

    Returns:
        配置完成的模块日志记录器。
    """
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
        force=True,
    )
    return logging.getLogger("mcp_server_api_client")


def build_parser() -> argparse.ArgumentParser:
    """构建命令行参数解析器。

    Returns:
        配置完成全部运行选项的 ArgumentParser 实例。
    """
    parser = argparse.ArgumentParser(
        prog="mcp-server-api-client",
        description="面向 AI Agent 的通用 API 客户端 MCP Server",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "sse", "streamable-http"),
        default="stdio",
        help="MCP 传输协议模式（默认: stdio）",
    )
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default="INFO",
        help="日志输出级别（默认: INFO，强制输出到 stderr）",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="打印版本号并退出",
    )
    return parser


def _default_runner(mcp: MCPServer, transport: TransportMode) -> None:
    mcp.run(transport=transport)


def main(
    argv: Sequence[str] | None = None,
    runner: Callable[[MCPServer, TransportMode], None] | None = None,
) -> int:
    """CLI 主入口函数，解析启动参数并运行 MCPServer 服务。

    Args:
        argv: 命令行参数列表；为 None 时读取 sys.argv[1:]。
        runner: 可选的服务运行回调（便于测试注入），默认调用 MCPServer.run。

    Returns:
        进程退出码（0 表示正常结束，非 0 表示启动异常）。
    """
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.version:
        sys.stdout.write(f"mcp-server-api-client {__version__}\n")
        sys.stdout.flush()
        return 0

    logger = configure_logging(level=args.log_level)
    transport: TransportMode = args.transport
    active_runner = runner if runner is not None else _default_runner

    try:
        mcp = create_mcp_server()
        logger.info("正在启动 %s (transport=%s)", mcp.name, transport)
        active_runner(mcp, transport)
    except KeyboardInterrupt:
        logger.info("收到中断信号，服务已停止。")
        return 0
    except Exception:
        logger.exception("MCP 服务运行发生未预期异常")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
