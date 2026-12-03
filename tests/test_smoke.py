"""mcp-server-api-client 基础包结构、MCPServer 骨架与生命周期清理冒烟测试。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from mcp_server_api_client import __version__
from mcp_server_api_client.__main__ import main
from mcp_server_api_client.config import ServerConfig
from mcp_server_api_client.server import LifecycleManager, create_http_app, create_mcp_server


def test_package_version_is_defined() -> None:
    """验证包版本号已按预期定义。"""
    assert __version__ == "0.1.0"


async def test_create_mcp_server_removes_placeholder_ping_tool() -> None:
    """验证默认创建的服务端不包含已移除的占位 ping 工具，并可注入 ServerConfig。"""
    config = ServerConfig(max_body_chars=4096)
    mcp = create_mcp_server(config=config)
    tools = await mcp.list_tools()
    tool_names = [tool.name for tool in tools]

    assert "ping" not in tool_names
    assert mcp.name == "mcp-server-api-client"


def test_lifecycle_manager_runs_callbacks_in_reverse_and_idempotently() -> None:
    """验证 LifecycleManager 按后进先出顺序清理，单项异常不阻断其余回调且仅触发一次。"""
    order: list[str] = []

    def _failing_callback() -> None:
        order.append("failing")
        raise RuntimeError("cleanup boom")

    lifecycle = LifecycleManager()
    lifecycle.register(lambda: order.append("first"))
    lifecycle.register(_failing_callback)
    lifecycle.register(lambda: order.append("third"))

    lifecycle.run_cleanup()
    lifecycle.run_cleanup()

    assert order == ["third", "failing", "first"]


async def test_lifecycle_manager_aclose_runs_async_callbacks_on_lifespan_exit() -> None:
    """验证 create_mcp_server 挂载的生命周期钩子在 ASGI lifespan 退出时执行异步清理。"""
    cleaned: list[str] = []

    async def _async_cleanup() -> None:
        cleaned.append("async-done")

    lifecycle = LifecycleManager()
    lifecycle.register(_async_cleanup)
    config = ServerConfig(transport="streamable-http")
    mcp = create_mcp_server(config=config, lifecycle=lifecycle)
    app = create_http_app(mcp, config)

    async with app.router.lifespan_context(app):
        assert cleaned == []

    assert cleaned == ["async-done"]


def test_create_http_app_rejects_stdio_transport() -> None:
    """验证 stdio 传输模式调用 create_http_app 时显式抛出 ValueError。"""
    config = ServerConfig(transport="stdio")
    mcp = create_mcp_server(config=config)

    with pytest.raises(ValueError, match="stdio"):
        create_http_app(mcp, config)


def test_cli_invokes_runner_with_parsed_server_config() -> None:
    """验证 CLI 入口按传入参数构建 ServerConfig 并交给 runner 启动。"""
    captured_calls: list[tuple[str, str, str, int]] = []

    def _fake_runner(server: MCPServer, config: ServerConfig) -> None:
        captured_calls.append((server.name, config.transport, config.host, config.port))

    exit_code = main(
        ["--transport", "streamable-http", "--log-level", "WARNING", "--port", "8123"],
        env={},
        runner=_fake_runner,
    )

    assert exit_code == 0
    assert captured_calls == [("mcp-server-api-client", "streamable-http", "127.0.0.1", 8123)]


EXPECTED_TOOLS: frozenset[str] = frozenset(
    {
        "http_request",
        "session_set",
        "session_get",
        "session_list",
        "session_clear",
        "sse_request",
        "sse_connect",
        "sse_read_events",
        "sse_list",
        "sse_close",
        "ws_send_once",
        "ws_connect",
        "ws_send",
        "ws_recv",
        "ws_list",
        "ws_close",
    }
)


async def test_create_mcp_server_registers_exact_16_orthogonal_tools() -> None:
    """验证默认创建的服务端严格暴露全部 16 个正交工具并具备完整元数据。"""
    mcp = create_mcp_server()
    tools = await mcp.list_tools()
    tool_names = [tool.name for tool in tools]

    assert len(tool_names) == 16
    assert set(tool_names) == EXPECTED_TOOLS
    for tool in tools:
        assert tool.description
        assert tool.input_schema is not None


def test_dockerfile_security_and_entrypoint_contract() -> None:
    """验证 Dockerfile 基于 python:3.11-slim、使用非 root 用户并兼容忽略规则。"""
    repo_root = Path(__file__).resolve().parent.parent
    dockerfile = repo_root / "Dockerfile"
    assert dockerfile.is_file()
    df_text = dockerfile.read_text(encoding="utf-8")
    assert "python:3.11-slim" in df_text
    assert 'ENTRYPOINT ["mcp-server-api-client"]' in df_text

    user_lines = [line.strip() for line in df_text.splitlines() if line.strip().startswith("USER ")]
    assert user_lines
    for user_line in user_lines:
        uid_token = user_line.removeprefix("USER ").strip().split(":", 1)[0]
        assert uid_token not in ("root", "0")

    dockerignore = (repo_root / ".dockerignore").read_text(encoding="utf-8")
    for required_ctx in ("src", "pyproject.toml", "uv.lock", "README.md", "LICENSE"):
        assert required_ctx not in {
            line.strip().rstrip("/")
            for line in dockerignore.splitlines()
            if line.strip() and not line.strip().startswith("#")
        }


def test_readme_traceability_and_json_contract() -> None:
    """验证 README.md 覆盖全量 16 个工具、所有 Tested-By 真实可溯源且 JSON 块合法。"""
    repo_root = Path(__file__).resolve().parent.parent
    readme_text = (repo_root / "README.md").read_text(encoding="utf-8")
    assert "file:///" not in readme_text
    for tool_name in EXPECTED_TOOLS:
        assert tool_name in readme_text

    tested_by_refs = re.findall(r"<!--\s*Tested-By:\s*([^#>\s]+)#([^\s>]+)\s*-->", readme_text)
    assert len(tested_by_refs) >= 12
    for rel_file, func_name in tested_by_refs:
        test_file = repo_root / rel_file
        assert test_file.is_file(), f"Tested-By 文件不存在: {rel_file}"
        src = test_file.read_text(encoding="utf-8")
        assert re.search(rf"^\s*(?:async\s+)?def\s+{re.escape(func_name)}\b", src, re.MULTILINE), (
            f"Tested-By 未找到测试函数: {rel_file}#{func_name}"
        )

    json_blocks = re.findall(r"```json\r?\n(.*?)\r?\n```", readme_text, re.DOTALL)
    assert len(json_blocks) >= 10
    for block in json_blocks:
        json.loads(block)
