"""远端 SSE 与 Streamable-HTTP 传输模式下 --auth-token Bearer 鉴权端到端测试。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from mcp_server_api_client.config import ServerConfig
from mcp_server_api_client.server import create_http_app, create_mcp_server


def _initialize_payload() -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "pytest-client", "version": "1.0.0"},
        },
    }


@pytest.mark.asyncio
async def test_streamable_http_enforces_bearer_auth_when_token_configured() -> None:
    """验证 streamable-http 启用 auth_token 后拒绝无令牌或错令牌请求，合法令牌正常完成 MCP 握手。"""
    config = ServerConfig(
        transport="streamable-http",
        host="127.0.0.1",
        port=8000,
        auth_token="test-bearer-token",
    )
    mcp = create_mcp_server(config=config)
    app = create_http_app(mcp, config)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:8000",
        ) as client:
            headers = {
                "Accept": "application/json, text/event-stream",
            }
            missing_resp = await client.post("/mcp", json=_initialize_payload(), headers=headers)
            assert missing_resp.status_code == 401

            wrong_resp = await client.post(
                "/mcp",
                json=_initialize_payload(),
                headers={**headers, "Authorization": "Bearer wrong-token"},
            )
            assert wrong_resp.status_code == 401

            valid_resp = await client.post(
                "/mcp",
                json=_initialize_payload(),
                headers={**headers, "Authorization": "Bearer test-bearer-token"},
            )
            assert valid_resp.status_code == 200
            assert "mcp-server-api-client" in valid_resp.text


@pytest.mark.asyncio
async def test_sse_enforces_bearer_auth_on_sse_and_messages_endpoints() -> None:
    """验证 sse 模式启用 auth_token 后同时保护 /sse 与 /messages/ 端点。"""
    config = ServerConfig(
        transport="sse",
        host="127.0.0.1",
        port=8000,
        auth_token="test-sse-token",
    )
    mcp = create_mcp_server(config=config)
    app = create_http_app(mcp, config)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1:8000",
        timeout=2.0,
    ) as client:
        unauth_sse = await asyncio.wait_for(client.get("/sse"), timeout=2.0)
        assert unauth_sse.status_code == 401

        wrong_msg = await client.post(
            "/messages/?session_id=00000000000000000000000000000000",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": "Bearer bad-token"},
        )
        assert wrong_msg.status_code == 401

        # 携带正确令牌后请求穿透鉴权中间件，交由 MCP SSE 传输层校验 session_id（返回非 401）
        authed_msg = await client.post(
            "/messages/?session_id=00000000000000000000000000000000",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": "Bearer test-sse-token"},
        )
        assert authed_msg.status_code != 401


@pytest.mark.asyncio
async def test_streamable_http_allows_requests_when_auth_token_is_unset() -> None:
    """验证未配置 auth_token 时，零配置模式下远端传输可直接访问。"""
    config = ServerConfig(
        transport="streamable-http",
        host="127.0.0.1",
        port=8000,
        auth_token=None,
    )
    mcp = create_mcp_server(config=config)
    app = create_http_app(mcp, config)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:8000",
        ) as client:
            resp = await client.post(
                "/mcp",
                json=_initialize_payload(),
                headers={"Accept": "application/json, text/event-stream"},
            )
            assert resp.status_code == 200
            assert "mcp-server-api-client" in resp.text
