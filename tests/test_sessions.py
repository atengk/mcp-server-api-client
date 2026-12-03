"""ApiSession 命名内存会话工具与 http_request 跨请求复用端到端测试。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import socket
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route

from mcp_server_api_client.config import ServerConfig
from mcp_server_api_client.server import LifecycleManager, create_mcp_server


class _NoSignalServer(uvicorn.Server):
    def install_signal_handlers(self) -> None:
        return None


async def _start_uvicorn(
    app: Starlette,
    *,
    ssl_certfile: Path | None = None,
    ssl_keyfile: Path | None = None,
) -> tuple[int, _NoSignalServer, asyncio.Task[None]]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(32)
    sock.setblocking(False)
    port = sock.getsockname()[1]

    uv_config = uvicorn.Config(
        app,
        log_level="critical",
        ssl_certfile=str(ssl_certfile) if ssl_certfile is not None else None,
        ssl_keyfile=str(ssl_keyfile) if ssl_keyfile is not None else None,
    )
    server = _NoSignalServer(uv_config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)
    return port, server, task


@pytest.fixture
async def session_http_server() -> AsyncIterator[str]:
    """启动支持 prefix/login/me/echo 与重定向的本地 HTTP 测试服务端。"""

    async def login(request: Request) -> JSONResponse:
        resp = JSONResponse({"logged_in": True, "token": "jwt-demo-token"})
        resp.set_cookie("sid", "session-from-server", path="/")
        resp.set_cookie("role", "member", path="/")
        return resp

    async def logout(_request: Request) -> JSONResponse:
        resp = JSONResponse({"logged_out": True})
        resp.delete_cookie("sid", path="/")
        return resp

    async def echo(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "path": request.url.path,
                "query": dict(request.query_params),
                "headers": dict(request.headers),
                "cookies": dict(request.cookies),
            }
        )

    async def slow(_request: Request) -> JSONResponse:
        await asyncio.sleep(0.35)
        return JSONResponse({"slow": True})

    async def redirect_to_echo(_request: Request) -> RedirectResponse:
        return RedirectResponse(url="/api/v1/echo", status_code=302)

    app = Starlette(
        routes=[
            Route("/api/v1/login", login, methods=["POST"]),
            Route("/api/v1/logout", logout, methods=["POST"]),
            Route("/api/v1/echo", echo, methods=["GET"]),
            Route("/api/v1/slow", slow, methods=["GET"]),
            Route("/api/v1/redirect", redirect_to_echo, methods=["GET"]),
            Route("/external/ping", echo, methods=["GET"]),
        ]
    )
    port, server, task = await _start_uvicorn(app)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


async def test_session_crud_incremental_merge_and_idempotent_clear() -> None:
    """验证 session_set/get/list/clear 增量合并、None 删键、未知 [NOT_FOUND] 与幂等清理。"""
    lifecycle = LifecycleManager()
    mcp = create_mcp_server(lifecycle=lifecycle)

    tool_names = [t.name for t in await mcp.list_tools()]
    for expected in ("session_set", "session_get", "session_list", "session_clear"):
        assert expected in tool_names

    # 1. 空列表返回空容器
    empty_list = await mcp.call_tool("session_list", {})
    assert empty_list.structured_content == {"sessions": [], "total": 0}

    # 2. 首次创建 ApiSession
    created = await mcp.call_tool(
        "session_set",
        {
            "session": "admin-api",
            "base_url": "https://api.example.com/v1",
            "headers": {"Authorization": "Bearer init-token", "X-Tenant": "t1"},
            "cookies": {"preseed": "val-1", "dropme": "temp"},
            "verify_ssl": False,
            "timeout_seconds": 12.5,
        },
    )
    s1: dict[str, Any] = created.structured_content  # type: ignore[assignment]
    assert s1["session"] == "admin-api"
    assert s1["base_url"] == "https://api.example.com/v1"
    assert s1["headers"] == {"Authorization": "Bearer init-token", "X-Tenant": "t1"}
    assert {c["name"]: c["value"] for c in s1["cookies"]} == {
        "preseed": "val-1",
        "dropme": "temp",
    }
    assert s1["verify_ssl"] is False
    assert s1["timeout_seconds"] == 12.5

    # 3. 增量更新：大小写无关覆盖 Authorization、设为 None 删除 X-Tenant 与 dropme Cookie，其余保留
    updated = await mcp.call_tool(
        "session_set",
        {
            "session": "admin-api",
            "headers": {"authorization": "Bearer refreshed-token", "x-tenant": None},
            "cookies": {"dropme": None, "extra": "val-2"},
        },
    )
    s2: dict[str, Any] = updated.structured_content  # type: ignore[assignment]
    assert s2["base_url"] == "https://api.example.com/v1"
    assert s2["verify_ssl"] is False
    assert s2["timeout_seconds"] == 12.5
    assert s2["headers"] == {"authorization": "Bearer refreshed-token"}
    assert {c["name"]: c["value"] for c in s2["cookies"]} == {
        "preseed": "val-1",
        "extra": "val-2",
    }

    # 4. session_get 与 session_list
    fetched = await mcp.call_tool("session_get", {"session": "admin-api"})
    assert fetched.structured_content == s2

    listed = await mcp.call_tool("session_list", {})
    assert listed.structured_content["total"] == 1  # type: ignore[index]
    assert listed.structured_content["sessions"][0]["session"] == "admin-api"  # type: ignore[index]

    # 5. 查询未知会话 -> [NOT_FOUND] ToolError
    with pytest.raises(ToolError) as not_found_exc:
        await mcp.call_tool("session_get", {"session": "missing-session"})
    assert not isinstance(not_found_exc.value, UnexpectedToolError)
    assert "[NOT_FOUND]" in str(not_found_exc.value)

    # 6. session_clear 幂等删除，重复清除返回 found=False
    clr1 = await mcp.call_tool("session_clear", {"session": "admin-api"})
    assert clr1.structured_content == {"session": "admin-api", "cleared": True, "found": True}

    clr2 = await mcp.call_tool("session_clear", {"session": "admin-api"})
    assert clr2.structured_content == {"session": "admin-api", "cleared": False, "found": False}

    # 7. 非法参数校验 ([INVALID_PARAMS]) 与空串清空 base_url / proxy
    for bad_call in (
        {"session": "   "},
        {"session": "bad-url", "base_url": "ftp://example.invalid"},
        {"session": "bad-to", "timeout_seconds": float("nan")},
    ):
        with pytest.raises(ToolError) as err:
            await mcp.call_tool("session_set", bad_call)
        assert not isinstance(err.value, UnexpectedToolError)
        assert "[INVALID_PARAMS]" in str(err.value)

    await mcp.call_tool(
        "session_set",
        {
            "session": "clearable",
            "base_url": "https://example.invalid",
            "proxy": "http://127.0.0.1:8888",
        },
    )
    cleared_fields = await mcp.call_tool(
        "session_set",
        {"session": "clearable", "base_url": "", "proxy": ""},
    )
    assert cleared_fields.structured_content["base_url"] is None  # type: ignore[index]
    assert cleared_fields.structured_content["proxy"] is None  # type: ignore[index]

    # 8. 退出生命周期自动清空全部 ApiSession
    await lifecycle.aclose()
    after_close = await mcp.call_tool("session_list", {})
    assert after_close.structured_content == {"sessions": [], "total": 0}


async def test_http_request_with_session_reuses_prefix_headers_cookies_and_isolates_overrides(
    session_http_server: str,
) -> None:
    """验证 base_url 前缀保留、绝对 URL 覆盖、CookieJar 持久化及临时 cookies 不污染会话。"""
    mcp = create_mcp_server()

    await mcp.call_tool(
        "session_set",
        {
            "session": "app",
            "base_url": f"{session_http_server}/api/v1",
            "headers": {"Authorization": "Bearer session-token", "X-App": "demo"},
        },
    )

    # 1. 登录接口写入 Set-Cookie 到 CookieJar（保留 /api/v1 前缀）
    login_res = await mcp.call_tool(
        "http_request",
        {"method": "POST", "url": "/login", "session": "app"},
    )
    assert login_res.structured_content["final_url"] == f"{session_http_server}/api/v1/login"  # type: ignore[index]

    snap_after_login = await mcp.call_tool("session_get", {"session": "app"})
    jar_map = {c["name"]: c["value"] for c in snap_after_login.structured_content["cookies"]}  # type: ignore[index]
    assert jar_map == {"sid": "session-from-server", "role": "member"}

    # 2. 携带会话默认头与 CookieJar + 单次请求级大小写无关 Header 与临时 Cookie 覆盖
    echo_res = await mcp.call_tool(
        "http_request",
        {
            "method": "GET",
            "url": "echo?tab=1",
            "session": "app",
            "headers": {"x-app": "override-once", "X-Once": "yes"},
            "cookies": {"role": "temp-admin", "debug": "1"},
        },
    )
    echo_body = echo_res.structured_content["body"]  # type: ignore[index]
    assert echo_res.structured_content["final_url"] == f"{session_http_server}/api/v1/echo?tab=1"  # type: ignore[index]
    assert echo_body["headers"]["authorization"] == "Bearer session-token"
    assert echo_body["headers"]["x-app"] == "override-once"
    assert echo_body["headers"]["x-once"] == "yes"
    assert echo_body["cookies"] == {
        "sid": "session-from-server",
        "role": "temp-admin",
        "debug": "1",
    }

    # 3. 确认临时 cookies 未污染 CookieJar，后续无 cookies 参数请求仍只带回持久 Cookie
    follow_res = await mcp.call_tool(
        "http_request",
        {"method": "GET", "url": "/echo", "session": "app"},
    )
    assert follow_res.structured_content["body"]["cookies"] == {  # type: ignore[index]
        "sid": "session-from-server",
        "role": "member",
    }

    # 4. 传入完整绝对 URL 覆盖 base_url，但仍复用同一会话默认头与 Cookie
    abs_res = await mcp.call_tool(
        "http_request",
        {"method": "GET", "url": f"{session_http_server}/external/ping", "session": "app"},
    )
    assert abs_res.structured_content["final_url"] == f"{session_http_server}/external/ping"  # type: ignore[index]
    assert abs_res.structured_content["body"]["headers"]["authorization"] == "Bearer session-token"  # type: ignore[index]

    # 5. 无 session 请求完全无状态，不携带 app 会话的头与 Cookie
    stateless_res = await mcp.call_tool(
        "http_request",
        {"method": "GET", "url": f"{session_http_server}/api/v1/echo"},
    )
    assert "authorization" not in stateless_res.structured_content["body"]["headers"]  # type: ignore[index]
    assert stateless_res.structured_content["body"]["cookies"] == {}  # type: ignore[index]

    # 6. 服务端返回删除 Cookie (Max-Age=0) 时同步从 ApiSession CookieJar 移除
    await mcp.call_tool("http_request", {"method": "POST", "url": "/logout", "session": "app"})
    snap_after_logout = await mcp.call_tool("session_get", {"session": "app"})
    remaining_cookies = {
        c["name"]: c["value"] for c in snap_after_logout.structured_content["cookies"]
    }  # type: ignore[index]
    assert remaining_cookies == {"role": "member"}

    # 7. session_set 预置 Cookie 绑定域名，发包携带且被 Set-Cookie 覆盖与 Max-Age=0 删除（无双份）
    await mcp.call_tool(
        "session_set",
        {
            "session": "seeded",
            "base_url": f"{session_http_server}/api/v1",
            "cookies": {"sid": "preset-sid"},
        },
    )
    seeded_echo = await mcp.call_tool("http_request", {"url": "/echo", "session": "seeded"})
    assert seeded_echo.structured_content["body"]["cookies"] == {"sid": "preset-sid"}  # type: ignore[index]

    await mcp.call_tool("http_request", {"method": "POST", "url": "/login", "session": "seeded"})
    seeded_snap = await mcp.call_tool("session_get", {"session": "seeded"})
    sid_entries = [c for c in seeded_snap.structured_content["cookies"] if c["name"] == "sid"]  # type: ignore[index]
    assert len(sid_entries) == 1
    assert sid_entries[0]["value"] == "session-from-server"

    await mcp.call_tool("http_request", {"method": "POST", "url": "/logout", "session": "seeded"})
    seeded_after_logout = await mcp.call_tool("session_get", {"session": "seeded"})
    assert all(c["name"] != "sid" for c in seeded_after_logout.structured_content["cookies"])  # type: ignore[index]


async def test_session_proxy_and_timeout_overrides_per_request(
    session_http_server: str,
) -> None:
    """验证 ApiSession 的 proxy 与 timeout_seconds 继承及单次请求覆盖（含 proxy='' 切回直连）。"""
    mcp = create_mcp_server()
    unused_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    unused_sock.bind(("127.0.0.1", 0))
    dead_proxy_port = unused_sock.getsockname()[1]
    unused_sock.close()

    await mcp.call_tool(
        "session_set",
        {
            "session": "proxied",
            "base_url": f"{session_http_server}/api/v1",
            "proxy": f"http://127.0.0.1:{dead_proxy_port}",
            "timeout_seconds": 5.0,
        },
    )

    with pytest.raises(ToolError) as proxy_err:
        await mcp.call_tool("http_request", {"url": "/echo", "session": "proxied"})
    assert not isinstance(proxy_err.value, UnexpectedToolError)
    assert "[CONNECTION_ERROR]" in str(proxy_err.value)

    direct_res = await mcp.call_tool(
        "http_request",
        {"url": "/echo", "session": "proxied", "proxy": ""},
    )
    assert direct_res.structured_content["status_code"] == 200  # type: ignore[index]

    with pytest.raises(ToolError) as timeout_err:
        await mcp.call_tool(
            "http_request",
            {"url": "/slow", "session": "proxied", "proxy": "", "timeout_seconds": 0.05},
        )
    assert not isinstance(timeout_err.value, UnexpectedToolError)
    assert "[TIMEOUT]" in str(timeout_err.value)


async def test_session_network_defaults_inherited_and_overridable_per_request(
    tmp_path: Path,
) -> None:
    """验证 ApiSession 的 verify_ssl / follow_redirects / timeout_seconds 继承与单次覆盖。"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )

    async def tls_redirect(_request: Request) -> RedirectResponse:
        return RedirectResponse(url="/tls", status_code=302)

    async def tls_ok(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    app = Starlette(
        routes=[
            Route("/redir", tls_redirect, methods=["GET"]),
            Route("/tls", tls_ok, methods=["GET"]),
        ]
    )
    port, server, task = await _start_uvicorn(app, ssl_certfile=cert_path, ssl_keyfile=key_path)
    try:
        mcp = create_mcp_server(config=ServerConfig(temp_dir=tmp_path))
        await mcp.call_tool(
            "session_set",
            {
                "session": "tls-dev",
                "base_url": f"https://127.0.0.1:{port}",
                "verify_ssl": False,
                "follow_redirects": False,
                "timeout_seconds": 5.0,
            },
        )

        # 未显式传 verify_ssl / follow_redirects 时，继承会话默认 False / False
        r1 = await mcp.call_tool("http_request", {"url": "/redir", "session": "tls-dev"})
        assert r1.structured_content["status_code"] == 302  # type: ignore[index]

        # 单次显式传 follow_redirects=True 覆盖会话默认 False
        r2 = await mcp.call_tool(
            "http_request",
            {"url": "/redir", "session": "tls-dev", "follow_redirects": True},
        )
        assert r2.structured_content["status_code"] == 200  # type: ignore[index]

        # 单次显式传 verify_ssl=True 覆盖会话默认 False，触发自签 [TLS_ERROR]
        with pytest.raises(ToolError) as tls_exc:
            await mcp.call_tool(
                "http_request",
                {"url": "/tls", "session": "tls-dev", "verify_ssl": True},
            )
        assert not isinstance(tls_exc.value, UnexpectedToolError)
        assert "[TLS_ERROR]" in str(tls_exc.value)

        # 引用不存在的 session 抛出 [NOT_FOUND]
        with pytest.raises(ToolError) as missing_exc:
            await mcp.call_tool("http_request", {"url": "/tls", "session": "unknown-session"})
        assert not isinstance(missing_exc.value, UnexpectedToolError)
        assert "[NOT_FOUND]" in str(missing_exc.value)
    finally:
        server.should_exit = True
        await task
