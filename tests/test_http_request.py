"""http_request 无状态核心请求、透明回显、TLS、重定向与超长文本落盘端到端测试。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import json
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
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from mcp_server_api_client.config import ServerConfig
from mcp_server_api_client.server import create_mcp_server


class _NoSignalServer(uvicorn.Server):
    """避免测试夹具内的 uvicorn 覆盖 pytest 进程信号处理器。"""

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
async def local_http_server() -> AsyncIterator[str]:
    """启动本地异步 HTTP 测试服务端，覆盖方法回显、GraphQL、表单、多 Set-Cookie 等场景。"""

    async def echo(request: Request) -> JSONResponse:
        body_bytes = await request.body()
        resp = JSONResponse(
            {
                "method": request.method,
                "path": request.url.path,
                "query": dict(request.query_params),
                "headers": dict(request.headers),
                "cookies": dict(request.cookies),
                "body": body_bytes.decode("utf-8", errors="replace"),
            }
        )
        resp.set_cookie("sid", "session-abc-123", path="/")
        resp.set_cookie("csrf", "csrf-xyz-789", path="/")
        return resp

    async def graphql(request: Request) -> JSONResponse:
        payload = json.loads(await request.body())
        viewer = {"query": payload.get("query"), "vars": payload.get("variables")}
        return JSONResponse({"data": {"viewer": viewer}})

    async def form_submit(request: Request) -> JSONResponse:
        form = await request.form()
        return JSONResponse(
            {
                "content_type": request.headers.get("content-type"),
                "form": {k: str(v) for k, v in form.items()},
            }
        )

    async def raw_content(request: Request) -> PlainTextResponse:
        raw = (await request.body()).decode("utf-8")
        return PlainTextResponse(f"raw:{raw}")

    async def status_404(_request: Request) -> JSONResponse:
        return JSONResponse({"error": "not found"}, status_code=404)

    async def status_500(_request: Request) -> PlainTextResponse:
        return PlainTextResponse("internal server failure", status_code=500)

    async def status_204(_request: Request) -> Response:
        return Response(status_code=204)

    async def slow_endpoint(_request: Request) -> PlainTextResponse:
        await asyncio.sleep(0.4)
        return PlainTextResponse("slow-done")

    async def large_text(request: Request) -> PlainTextResponse:
        size = int(request.query_params.get("size", "500"))
        payload = "".join(f"[{i:04d}]" for i in range(size // 6 + 1))[:size]
        return PlainTextResponse(payload)

    async def redirect_same(request: Request) -> RedirectResponse:
        return RedirectResponse(url="/echo", status_code=302)

    app = Starlette(
        routes=[
            Route("/echo", echo, methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]),
            Route("/graphql", graphql, methods=["POST"]),
            Route("/form", form_submit, methods=["POST"]),
            Route("/raw", raw_content, methods=["PUT"]),
            Route("/status/404", status_404, methods=["GET"]),
            Route("/status/500", status_500, methods=["GET"]),
            Route("/status/204", status_204, methods=["GET"]),
            Route("/slow", slow_endpoint, methods=["GET"]),
            Route("/large", large_text, methods=["GET"]),
            Route("/redirect-same", redirect_same, methods=["GET"]),
        ]
    )
    port, server, task = await _start_uvicorn(app)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


async def test_http_request_executes_methods_payloads_and_unredacted_echo(
    local_http_server: str,
    tmp_path: Path,
) -> None:
    """验证 http_request 支持方法、载荷、Cookies 与敏感头原样透明回显。"""
    mcp = create_mcp_server(config=ServerConfig(temp_dir=tmp_path))

    tools = await mcp.list_tools()
    assert "http_request" in [tool.name for tool in tools]

    # 1. GET + query + 敏感 Authorization / Cookie 透明回显 + 多 Set-Cookie 保留
    get_res = await mcp.call_tool(
        "http_request",
        {
            "method": "GET",
            "url": f"{local_http_server}/echo",
            "params": {"page": "2", "tag": "alpha"},
            "headers": {
                "Authorization": "Bearer raw-debug-token",
                "X-Api-Key": "raw-api-key-value",
            },
            "cookies": {"debug_cookie": "cookie-raw-val"},
        },
    )
    data: dict[str, Any] = get_res.structured_content  # type: ignore[assignment]
    assert data["status_code"] == 200
    assert data["redirect_count"] == 0
    assert data["final_url"] == f"{local_http_server}/echo?page=2&tag=alpha"
    assert data["request_headers"]["authorization"] == "Bearer raw-debug-token"
    assert data["request_headers"]["x-api-key"] == "raw-api-key-value"
    assert "debug_cookie=cookie-raw-val" in data["request_headers"]["cookie"]
    set_cookies = data["headers"]["set-cookie"]
    assert isinstance(set_cookies, list)
    assert len(set_cookies) == 2
    assert data["body_type"] == "json"
    assert data["body"]["query"] == {"page": "2", "tag": "alpha"}

    # 2. GraphQL POST JSON
    gql_res = await mcp.call_tool(
        "http_request",
        {
            "method": "POST",
            "url": f"{local_http_server}/graphql",
            "json": {"query": "query { viewer { id } }", "variables": {"id": 42}},
        },
    )
    gql_data: dict[str, Any] = gql_res.structured_content  # type: ignore[assignment]
    assert gql_data["status_code"] == 200
    assert gql_data["body"]["data"]["viewer"]["vars"] == {"id": 42}

    # 3. Form data 编码提交
    form_res = await mcp.call_tool(
        "http_request",
        {
            "method": "POST",
            "url": f"{local_http_server}/form",
            "data": {"username": "ateng", "role": "admin"},
        },
    )
    form_data: dict[str, Any] = form_res.structured_content  # type: ignore[assignment]
    assert form_data["status_code"] == 200
    assert form_data["body"]["form"] == {"username": "ateng", "role": "admin"}

    # 4. Raw content 提交
    raw_res = await mcp.call_tool(
        "http_request",
        {
            "method": "PUT",
            "url": f"{local_http_server}/raw",
            "content": "hello-raw-body",
            "headers": {"Content-Type": "text/plain"},
        },
    )
    raw_data: dict[str, Any] = raw_res.structured_content  # type: ignore[assignment]
    assert raw_data["status_code"] == 200
    assert raw_data["body_type"] == "text"
    assert raw_data["body"] == "raw:hello-raw-body"


@pytest.mark.parametrize(
    "payload_args",
    [
        {"json": {"a": 1}, "data": {"b": 2}},
        {"json": {"a": 1}, "content": "raw"},
        {"data": {"b": 2}, "content": "raw"},
    ],
)
async def test_http_request_rejects_mutually_exclusive_payloads(
    local_http_server: str,
    payload_args: dict[str, Any],
) -> None:
    """验证请求发出前拦截 json/data/content 互斥载荷并抛出 [INVALID_PARAMS]。"""
    mcp = create_mcp_server()
    with pytest.raises(ToolError) as exc_info:
        await mcp.call_tool(
            "http_request",
            {
                "method": "POST",
                "url": f"{local_http_server}/echo",
                **payload_args,
            },
        )
    assert not isinstance(exc_info.value, UnexpectedToolError)
    assert "[INVALID_PARAMS]" in str(exc_info.value)


def _generate_self_signed_cert(cert_dir: Path) -> tuple[Path, Path]:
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
    cert_path = cert_dir / "cert.pem"
    key_path = cert_dir / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


@pytest.fixture
async def local_tls_server(tmp_path: Path) -> AsyncIterator[str]:
    """启动本地自签名 TLS 测试服务端。"""
    cert_path, key_path = _generate_self_signed_cert(tmp_path)

    async def tls_ping(_request: Request) -> JSONResponse:
        return JSONResponse({"tls": "ok"})

    app = Starlette(routes=[Route("/tls", tls_ping, methods=["GET"])])
    port, server, task = await _start_uvicorn(app, ssl_certfile=cert_path, ssl_keyfile=key_path)
    try:
        yield f"https://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


async def test_http_request_self_signed_tls_respects_verify_ssl(local_tls_server: str) -> None:
    """验证自签 TLS 下 verify_ssl=True 抛出 [TLS_ERROR]，verify_ssl=False 正常通过。"""
    mcp = create_mcp_server()

    with pytest.raises(ToolError) as exc_info:
        await mcp.call_tool(
            "http_request",
            {"url": f"{local_tls_server}/tls", "verify_ssl": True},
        )
    assert not isinstance(exc_info.value, UnexpectedToolError)
    assert "[TLS_ERROR]" in str(exc_info.value)

    ok_res = await mcp.call_tool(
        "http_request",
        {"url": f"{local_tls_server}/tls", "verify_ssl": False},
    )
    ok_data: dict[str, Any] = ok_res.structured_content  # type: ignore[assignment]
    assert ok_data["status_code"] == 200
    assert ok_data["body"] == {"tls": "ok"}


async def test_http_request_redirects_follow_rfc_and_no_follow_mode(
    local_http_server: str,
) -> None:
    """验证同域/跨域重定向（跨域剥离 Authorization）及 follow_redirects=False 行为。"""

    async def cross_target(request: Request) -> JSONResponse:
        return JSONResponse({"headers": dict(request.headers)})

    target_app = Starlette(routes=[Route("/target", cross_target, methods=["GET"])])
    t_port, t_server, t_task = await _start_uvicorn(target_app)

    async def cross_redirect(_request: Request) -> RedirectResponse:
        return RedirectResponse(url=f"http://127.0.0.1:{t_port}/target", status_code=302)

    origin_app = Starlette(routes=[Route("/jump", cross_redirect, methods=["GET"])])
    o_port, o_server, o_task = await _start_uvicorn(origin_app)

    try:
        mcp = create_mcp_server()

        # 1. 同域重定向保留 Authorization 并记录次数
        same_res = await mcp.call_tool(
            "http_request",
            {
                "url": f"{local_http_server}/redirect-same",
                "headers": {"Authorization": "Bearer keep-same-origin"},
                "follow_redirects": True,
            },
        )
        same_data: dict[str, Any] = same_res.structured_content  # type: ignore[assignment]
        assert same_data["status_code"] == 200
        assert same_data["redirect_count"] == 1
        assert same_data["final_url"] == f"{local_http_server}/echo"
        assert same_data["request_headers"]["authorization"] == "Bearer keep-same-origin"

        # 2. 跨域重定向自动剥离 Authorization，且临时 cookies 不跨重定向泄露
        cross_res = await mcp.call_tool(
            "http_request",
            {
                "url": f"http://127.0.0.1:{o_port}/jump",
                "headers": {"Authorization": "Bearer must-strip-cross-origin"},
                "cookies": {"temp_debug_cookie": "only-initial-origin"},
                "follow_redirects": True,
            },
        )
        cross_data: dict[str, Any] = cross_res.structured_content  # type: ignore[assignment]
        assert cross_data["status_code"] == 200
        assert cross_data["redirect_count"] == 1
        assert cross_data["final_url"] == f"http://127.0.0.1:{t_port}/target"
        assert "authorization" not in cross_data["request_headers"]
        assert "authorization" not in cross_data["body"]["headers"]
        assert "cookie" not in cross_data["request_headers"]
        assert "cookie" not in cross_data["body"]["headers"]

        # 3. follow_redirects=False 保留 3xx 响应
        no_follow = await mcp.call_tool(
            "http_request",
            {
                "url": f"{local_http_server}/redirect-same",
                "follow_redirects": False,
            },
        )
        no_follow_data: dict[str, Any] = no_follow.structured_content  # type: ignore[assignment]
        assert no_follow_data["status_code"] == 302
        assert no_follow_data["redirect_count"] == 0
        assert no_follow_data["headers"]["location"] == "/echo"
    finally:
        o_server.should_exit = True
        t_server.should_exit = True
        await o_task
        await t_task


async def test_http_request_returns_4xx_5xx_normally_and_maps_transport_errors(
    local_http_server: str,
) -> None:
    """验证 4xx/5xx 作为正常响应返回，连接失败/超时/非法 URL 转换为对应 ToolError。"""
    mcp = create_mcp_server()

    res_404 = await mcp.call_tool("http_request", {"url": f"{local_http_server}/status/404"})
    assert res_404.is_error is False
    data_404: dict[str, Any] = res_404.structured_content  # type: ignore[assignment]
    assert data_404["status_code"] == 404
    assert data_404["body"] == {"error": "not found"}

    res_500 = await mcp.call_tool("http_request", {"url": f"{local_http_server}/status/500"})
    assert res_500.is_error is False
    data_500: dict[str, Any] = res_500.structured_content  # type: ignore[assignment]
    assert data_500["status_code"] == 500
    assert data_500["body"] == "internal server failure"

    # 读取超时 -> [TIMEOUT]
    with pytest.raises(ToolError) as timeout_exc:
        await mcp.call_tool(
            "http_request",
            {"url": f"{local_http_server}/slow", "timeout_seconds": 0.05},
        )
    assert not isinstance(timeout_exc.value, UnexpectedToolError)
    assert "[TIMEOUT]" in str(timeout_exc.value)

    # 未监听端口连接拒绝 -> [CONNECTION_ERROR]
    unused_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    unused_sock.bind(("127.0.0.1", 0))
    closed_port = unused_sock.getsockname()[1]
    unused_sock.close()

    with pytest.raises(ToolError) as conn_exc:
        await mcp.call_tool(
            "http_request",
            {"url": f"http://127.0.0.1:{closed_port}/unreachable", "timeout_seconds": 5.0},
        )
    assert not isinstance(conn_exc.value, UnexpectedToolError)
    assert "[CONNECTION_ERROR]" in str(conn_exc.value)

    # DNS 解析失败 -> [CONNECTION_ERROR]
    with pytest.raises(ToolError) as dns_exc:
        await mcp.call_tool(
            "http_request",
            {"url": "http://nonexistent.invalid/api", "timeout_seconds": 2.0},
        )
    assert not isinstance(dns_exc.value, UnexpectedToolError)
    assert "[CONNECTION_ERROR]" in str(dns_exc.value)

    # 非法 URL / 非法 proxy / NaN 超时 / 非 ASCII 请求头 -> [INVALID_PARAMS]
    invalid_cases: list[dict[str, Any]] = [
        {"url": "ftp://example.invalid/file"},
        {"url": f"{local_http_server}/echo", "proxy": "not-a-proxy"},
        {"url": f"{local_http_server}/echo", "proxy": "socks5://127.0.0.1:1080"},
        {"url": f"{local_http_server}/echo", "timeout_seconds": float("nan")},
        {"url": f"{local_http_server}/echo", "headers": {"X-Bad": "中文头"}},
    ]
    for bad_args in invalid_cases:
        with pytest.raises(ToolError) as bad_exc:
            await mcp.call_tool("http_request", bad_args)
        assert not isinstance(bad_exc.value, UnexpectedToolError)
        assert "[INVALID_PARAMS]" in str(bad_exc.value)


async def test_http_request_forwards_through_explicit_proxy(local_http_server: str) -> None:
    """验证传入 proxy 参数时通过指定 HTTP 代理转发请求。"""
    proxied_targets: list[str] = []

    async def _handle_proxy(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            first_line = raw_head.decode("latin-1").split("\r\n", 1)[0]
            _method, target_url, _proto = first_line.split(" ", 2)
            proxied_targets.append(target_url)

            from urllib.parse import urlparse

            parsed = urlparse(target_url)
            up_reader, up_writer = await asyncio.open_connection(
                parsed.hostname or "127.0.0.1",
                parsed.port or 80,
            )
            path_q = parsed.path or "/"
            if parsed.query:
                path_q = f"{path_q}?{parsed.query}"
            raw_req = f"GET {path_q} HTTP/1.1\r\nHost: {parsed.netloc}\r\nConnection: close\r\n\r\n"
            up_writer.write(raw_req.encode("latin-1"))
            await up_writer.drain()
            upstream_bytes = await up_reader.read()
            writer.write(upstream_bytes)
            await writer.drain()
            up_writer.close()
        finally:
            writer.close()

    proxy_srv = await asyncio.start_server(_handle_proxy, "127.0.0.1", 0)
    proxy_port = proxy_srv.sockets[0].getsockname()[1]

    try:
        mcp = create_mcp_server()
        res = await mcp.call_tool(
            "http_request",
            {
                "url": f"{local_http_server}/echo",
                "proxy": f"http://127.0.0.1:{proxy_port}",
            },
        )
        data: dict[str, Any] = res.structured_content  # type: ignore[assignment]
        assert data["status_code"] == 200
        assert proxied_targets == [f"{local_http_server}/echo"]
    finally:
        proxy_srv.close()
        await proxy_srv.wait_closed()


async def test_http_request_handles_empty_body_and_spills_oversized_text(
    local_http_server: str,
    tmp_path: Path,
) -> None:
    """验证 204 空体不落盘，超长文本截断预览并自动将完整内容落盘到临时目录。"""
    mcp = create_mcp_server(config=ServerConfig(temp_dir=tmp_path, max_body_chars=60))

    empty_res = await mcp.call_tool("http_request", {"url": f"{local_http_server}/status/204"})
    empty_data: dict[str, Any] = empty_res.structured_content  # type: ignore[assignment]
    assert empty_data["status_code"] == 204
    assert empty_data["body_type"] == "empty"
    assert empty_data["body"] == ""
    assert empty_data["truncated"] is False
    assert empty_data["saved_to_path"] is None
    assert list(tmp_path.iterdir()) == []

    # 1. 使用 ServerConfig 默认截断阈值 (60)
    big_res = await mcp.call_tool(
        "http_request",
        {"url": f"{local_http_server}/large", "params": {"size": "300"}},
    )
    big_data: dict[str, Any] = big_res.structured_content  # type: ignore[assignment]
    assert big_data["status_code"] == 200
    assert big_data["body_type"] == "text"
    assert big_data["truncated"] is True
    assert big_data["body_chars"] == 300
    assert len(big_data["body"]) == 60
    assert big_data["saved_to_path"] is not None

    saved_file = Path(big_data["saved_to_path"])
    assert saved_file.parent == tmp_path
    full_saved = saved_file.read_text(encoding="utf-8")
    assert len(full_saved) == 300
    assert full_saved.startswith(big_data["body"])

    # 2. 单次请求参数 max_body_chars 覆写服务端默认值
    override_res = await mcp.call_tool(
        "http_request",
        {
            "url": f"{local_http_server}/large",
            "params": {"size": "150"},
            "max_body_chars": 200,
        },
    )
    override_data: dict[str, Any] = override_res.structured_content  # type: ignore[assignment]
    assert override_data["truncated"] is False
    assert len(override_data["body"]) == 150
    assert override_data["saved_to_path"] is None
