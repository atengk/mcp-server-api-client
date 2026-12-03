"""运行时配置优先级、CLI 参数解析与 --check 环境自检探针测试。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer

from mcp_server_api_client import __version__
from mcp_server_api_client.__main__ import main
from mcp_server_api_client.config import ServerConfig


def test_cli_version_outputs_current_version(capsys: pytest.CaptureFixture[str]) -> None:
    """验证 -v/--version 向 stdout 打印版本号并退出码为 0。"""
    exit_code = main(["--version"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert __version__ in captured.out
    assert captured.err == ""


def test_config_precedence_cli_over_env_over_defaults(tmp_path: Path) -> None:
    """验证配置优先级遵循 CLI 参数 > MCP_API_CLIENT_* 环境变量 > 内置默认值。"""
    captured: list[tuple[str, ServerConfig]] = []

    def _fake_runner(server: MCPServer, config: ServerConfig) -> None:
        captured.append((server.name, config))

    env = {
        "MCP_API_CLIENT_TRANSPORT": "sse",
        "MCP_API_CLIENT_HOST": "0.0.0.0",
        "MCP_API_CLIENT_PORT": "9001",
        "MCP_API_CLIENT_AUTH_TOKEN": "env-secret-token",
        "MCP_API_CLIENT_LOG_LEVEL": "WARNING",
        "MCP_API_CLIENT_MAX_SSE_CONNECTIONS": "12",
        "MCP_API_CLIENT_MAX_WS_CONNECTIONS": "15",
        "MCP_API_CLIENT_RING_BUFFER_SIZE": "120",
        "MCP_API_CLIENT_IDLE_TIMEOUT_SECONDS": "180.5",
        "MCP_API_CLIENT_MAX_BODY_CHARS": "16384",
        "MCP_API_CLIENT_TEMP_DIR": str(tmp_path),
    }

    exit_code = main(
        [
            "--transport",
            "streamable-http",
            "--port",
            "9099",
            "--auth-token",
            "cli-override-token",
        ],
        env=env,
        runner=_fake_runner,
    )

    assert exit_code == 0
    assert len(captured) == 1
    server_name, cfg = captured[0]
    assert server_name == "mcp-server-api-client"
    assert cfg.transport == "streamable-http"
    assert cfg.host == "0.0.0.0"
    assert cfg.port == 9099
    assert cfg.auth_token == "cli-override-token"
    assert cfg.log_level == "WARNING"
    assert cfg.max_sse_connections == 12
    assert cfg.max_ws_connections == 15
    assert cfg.ring_buffer_size == 120
    assert cfg.idle_timeout_seconds == 180.5
    assert cfg.max_body_chars == 16384
    assert cfg.temp_dir == tmp_path


def test_doctor_check_reports_healthy_json_and_zero_exit(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验证 --check 与 --doctor 在健康环境下向 stdout 输出结构化 JSON 并返回 0。"""
    custom_tmp = tmp_path / "doctor-probe"
    exit_code = main(
        ["--check"],
        env={"MCP_API_CLIENT_TEMP_DIR": str(custom_tmp)},
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    payload: dict[str, Any] = json.loads(captured.out)
    assert payload["status"] == "ok"
    assert payload["exit_code"] == 0
    assert payload["python"]["ok"] is True
    for pkg in ("mcp", "httpx", "websockets", "pydantic"):
        assert payload["dependencies"]["packages"][pkg]["ok"] is True
        assert payload["dependencies"]["packages"][pkg]["version"]
    assert payload["temp_dir"]["ok"] is True
    assert Path(payload["temp_dir"]["path"]) == custom_tmp


def test_doctor_fails_when_temp_dir_is_unwritable(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验证临时目录路径被普通文件阻断不可写时，--doctor 输出异常报告并返回非 0。"""
    blocking_file = tmp_path / "not-a-directory"
    blocking_file.write_text("occupied", encoding="utf-8")

    exit_code = main(
        ["--doctor"],
        env={"MCP_API_CLIENT_TEMP_DIR": str(blocking_file)},
    )
    captured = capsys.readouterr()

    assert exit_code != 0
    payload = json.loads(captured.out)
    assert payload["status"] == "error"
    assert payload["exit_code"] != 0
    assert payload["temp_dir"]["ok"] is False
    assert payload["temp_dir"]["error"]


def test_non_loopback_remote_transport_without_auth_warns_to_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验证远端传输绑定非回环地址且未设 --auth-token 时即使 ERROR 级别也向 stderr 告警。"""
    started: list[str] = []

    def _fake_runner(_server: MCPServer, config: ServerConfig) -> None:
        started.append(f"{config.transport}://{config.host}:{config.port}")

    exit_code = main(
        ["--transport", "sse", "--host", "0.0.0.0", "--port", "8088", "--log-level", "error"],
        env={},
        runner=_fake_runner,
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    assert started == ["sse://0.0.0.0:8088"]
    assert captured.out == ""
    assert "--auth-token" in captured.err
    assert "0.0.0.0" in captured.err


def test_invalid_env_var_causes_non_zero_exit_with_stderr_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验证非法环境变量数值或枚举时 CLI 返回非 0 退出码并在 stderr 报错。"""
    exit_code = main([], env={"MCP_API_CLIENT_PORT": "not-an-int"})
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "MCP_API_CLIENT_PORT" in captured.err


def test_invalid_transport_env_var_causes_non_zero_exit(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验证非法传输协议环境变量返回非 0 退出码。"""
    exit_code = main([], env={"MCP_API_CLIENT_TRANSPORT": "grpc"})
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "MCP_API_CLIENT_TRANSPORT" in captured.err
