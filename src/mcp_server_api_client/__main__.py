"""mcp-server-api-client 命令行启动入口模块。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import atexit
import logging
import signal
import sys
from collections.abc import Callable, Mapping, Sequence
from types import FrameType

import uvicorn
from mcp.server.mcpserver import MCPServer

from mcp_server_api_client import __version__
from mcp_server_api_client.config import (
    ServerConfig,
    configure_logging,
    is_loopback_host,
    parse_config,
)
from mcp_server_api_client.doctor import run_doctor
from mcp_server_api_client.server import (
    LifecycleManager,
    create_http_app,
    create_mcp_server,
)


def _default_runner(mcp: MCPServer, config: ServerConfig) -> None:
    if config.transport == "stdio":
        mcp.run(transport="stdio")
        return

    app = create_http_app(mcp, config)
    uv_config = uvicorn.Config(
        app,
        host=config.host,
        port=config.port,
        log_level=config.log_level.lower(),
    )
    server = uvicorn.Server(uv_config)
    import anyio

    anyio.run(server.serve)


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    runner: Callable[[MCPServer, ServerConfig], None] | None = None,
) -> int:
    """CLI 主入口函数，解析配置并执行环境自检或启动 MCPServer 服务。

    Args:
        argv: 命令行参数序列；为 None 时默认读取 sys.argv[1:]。
        env: 环境变量映射；为 None 时默认读取 os.environ。
        runner: 可选的服务运行回调（便于测试注入），默认按传输协议启动服务。

    Returns:
        进程退出状态码（0 表示正常结束，非 0 表示自检或运行异常）。
    """
    # 1. 解析配置（优先级 CLI > 环境变量 > 默认值）并初始化 stderr 受管日志
    try:
        config = parse_config(argv=argv, env=env)
    except ValueError as exc:
        sys.stderr.write(f"配置参数校验失败: {exc}\n")
        sys.stderr.flush()
        return 1

    if config.show_version:
        sys.stdout.write(f"mcp-server-api-client {__version__}\n")
        sys.stdout.flush()
        return 0

    logger = configure_logging(level=config.log_level)

    # 2. 若指定 --check / --doctor，向 stdout 输出结构化自检 JSON 后直接退出
    if config.check:
        report = run_doctor(config)
        sys.stdout.write(report.to_json() + "\n")
        sys.stdout.flush()
        return report.exit_code

    # 3. 绑定非回环远端地址且未设 --auth-token 时仅在 stderr 告警，不阻断零配置启动
    if config.transport != "stdio" and not is_loopback_host(config.host) and not config.auth_token:
        warning_msg = (
            f"安全提示: {config.transport} 模式正在监听非回环地址 "
            f"{config.host}:{config.port} 且未配置 --auth-token，"
            "建议在生产或共享网络环境中启用 Bearer 鉴权。"
        )
        if logger.isEnabledFor(logging.WARNING):
            logger.warning("%s", warning_msg)
        else:
            sys.stderr.write(f"[WARNING] {warning_msg}\n")
            sys.stderr.flush()

    # 4. 初始化退出清理管理器并启动 MCPServer 服务
    lifecycle = LifecycleManager()
    atexit.register(lifecycle.run_cleanup)

    def _handle_termination(signum: int, _frame: FrameType | None) -> None:
        logger.info("接收到终止信号 (%s)，正在执行资源清理...", signum)
        lifecycle.run_cleanup()
        raise SystemExit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_termination)
        except (ValueError, OSError) as exc:
            logger.debug("当前线程或平台不支持注册信号处理器 (%s): %s", sig, exc)

    active_runner = runner if runner is not None else _default_runner
    try:
        mcp = create_mcp_server(config=config, lifecycle=lifecycle)
        logger.info(
            "正在启动 %s (transport=%s, host=%s, port=%d, auth_enabled=%s)",
            mcp.name,
            config.transport,
            config.host,
            config.port,
            bool(config.auth_token),
        )
        active_runner(mcp, config)
    except KeyboardInterrupt:
        logger.info("收到中断信号，服务已停止。")
        return 0
    except Exception:
        logger.exception("MCP 服务运行发生未预期异常")
        return 1
    finally:
        lifecycle.run_cleanup()
        atexit.unregister(lifecycle.run_cleanup)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
