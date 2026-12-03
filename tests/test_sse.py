"""SSE 单次流请求与 SseSubscription 后台订阅缓冲池端到端测试。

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
from urllib.parse import urlparse

import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from mcp_server_api_client.config import ServerConfig
from mcp_server_api_client.server import LifecycleManager, create_mcp_server


class _NoSignalServer(uvicorn.Server):
    def install_signal_handlers(self) -> None:
        return None


@pytest.fixture
async def local_sse_server() -> AsyncIterator[str]:
    """启动本地异步 SSE 测试服务端，覆盖 GET/POST、注释行、多行 data、[DONE]、延迟与拒绝场景。"""

    async def stream_basic(_request: Request) -> StreamingResponse:
        async def _gen() -> AsyncIterator[bytes]:
            yield b": keep-alive ping\n\n"
            yield b"id: evt-1\nevent: update\ndata: line1\ndata: line2\n\n"
            yield b"data: second\n\n"
            yield b"data: [DONE]\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    async def stream_chat_post(request: Request) -> StreamingResponse:
        raw_body = await request.body()
        payload = json.loads(raw_body) if raw_body else {}
        auth = request.headers.get("authorization", "")

        async def _gen() -> AsyncIterator[bytes]:
            first = json.dumps({"auth": auth, "prompt": payload.get("prompt")})
            yield f"data: {first}\n\n".encode()
            yield b"data: not-json-fallback\n\n"
            yield b"data: [DONE]\n\n"

        resp = StreamingResponse(_gen(), media_type="text/event-stream")
        resp.set_cookie("sse_sid", "sse-cookie-val", path="/")
        return resp

    async def stream_slow_gap(_request: Request) -> StreamingResponse:
        async def _gen() -> AsyncIterator[bytes]:
            yield b"data: first-fast\n\n"
            await asyncio.sleep(0.5)
            yield b"data: delayed-second\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    async def stream_burst(request: Request) -> StreamingResponse:
        count = int(request.query_params.get("count", "5"))
        delay = float(request.query_params.get("delay", "0.0"))
        keep_open = request.query_params.get("keep_open", "0") == "1"

        async def _gen() -> AsyncIterator[bytes]:
            if delay > 0:
                await asyncio.sleep(delay)
            for idx in range(1, count + 1):
                yield f"id: {idx}\nevent: tick\ndata: {json.dumps({'n': idx})}\n\n".encode()
            if keep_open:
                await asyncio.sleep(10.0)

        resp = StreamingResponse(_gen(), media_type="text/event-stream")
        resp.set_cookie("sub_cookie", "sub-cookie-val", path="/")
        return resp

    async def reject_401(_request: Request) -> JSONResponse:
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    async def wrong_content_type(_request: Request) -> JSONResponse:
        return JSONResponse({"error": "not an event stream"}, status_code=200)

    async def echo_req(request: Request) -> StreamingResponse:
        raw_body = await request.body()
        payload_info = {
            "method": request.method,
            "query": dict(request.query_params),
            "custom": request.headers.get("x-custom"),
            "content_type": request.headers.get("content-type"),
            "body": raw_body.decode("utf-8", errors="replace"),
        }

        async def _gen() -> AsyncIterator[bytes]:
            yield f"data: {json.dumps(payload_info)}\n\n".encode()
            yield b"data: [DONE]\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    async def stream_cr_eol(_request: Request) -> StreamingResponse:
        async def _gen() -> AsyncIterator[bytes]:
            yield b"data: split-crlf\r"
            yield b"\n\ndata: cr-line1\r"
            yield b"\rdata: only-cr-end\r\r"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    async def stall_headers(_request: Request) -> StreamingResponse:
        await asyncio.sleep(0.5)

        async def _gen() -> AsyncIterator[bytes]:
            yield b"data: too-late\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    async def tick_stream(request: Request) -> StreamingResponse:
        count = int(request.query_params.get("count", "3"))
        gap = float(request.query_params.get("gap", "0.0"))
        init_delay = float(request.query_params.get("init_delay", "0.0"))

        async def _gen() -> AsyncIterator[bytes]:
            if init_delay > 0:
                await asyncio.sleep(init_delay)
            for idx in range(1, count + 1):
                yield f"id: {idx}\nevent: tick\ndata: {json.dumps({'n': idx})}\n\n".encode()
                if gap > 0 and idx < count:
                    await asyncio.sleep(gap)

        return StreamingResponse(_gen(), media_type="text/event-stream")

    app = Starlette(
        routes=[
            Route("/sse/basic", stream_basic, methods=["GET"]),
            Route("/sse/chat", stream_chat_post, methods=["POST"]),
            Route("/sse/slow", stream_slow_gap, methods=["GET"]),
            Route("/sse/burst", stream_burst, methods=["GET", "POST"]),
            Route("/sse/unauthorized", reject_401, methods=["GET"]),
            Route("/sse/not-sse", wrong_content_type, methods=["GET"]),
            Route("/sse/echo-req", echo_req, methods=["GET", "POST"]),
            Route("/sse/cr-eol", stream_cr_eol, methods=["GET"]),
            Route("/sse/stall-headers", stall_headers, methods=["GET"]),
            Route("/sse/tick-stream", tick_stream, methods=["GET"]),
        ]
    )

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(32)
    sock.setblocking(False)
    port = sock.getsockname()[1]

    server = _NoSignalServer(uvicorn.Config(app, log_level="critical"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


async def test_sse_request_parses_w3c_events_post_session_and_stop_conditions(
    local_sse_server: str,
) -> None:
    """验证 sse_request 的 W3C 解析、POST+ApiSession、parse_json、max_events 与空闲超时。"""
    mcp = create_mcp_server()
    tools = [t.name for t in await mcp.list_tools()]
    for name in ("sse_request", "sse_connect", "sse_read_events", "sse_list", "sse_close"):
        assert name in tools

    # 1. GET 基础解析：过滤 : keep-alive 注释，拼接多行 data，默认识别 [DONE] 结束
    r1 = await mcp.call_tool("sse_request", {"url": f"{local_sse_server}/sse/basic"})
    d1: dict[str, Any] = r1.structured_content  # type: ignore[assignment]
    assert d1["status_code"] == 200
    assert d1["done_received"] is True
    assert d1["eof"] is True
    assert d1["timed_out"] is False
    assert [(e["seq"], e["id"], e["event"], e["data"]) for e in d1["events"]] == [
        (1, "evt-1", "update", "line1\nline2"),
        (2, "evt-1", "message", "second"),
    ]

    # 2. stop_on_done=False 保留 [DONE] 事件；max_events 截断提前结束
    r2 = await mcp.call_tool(
        "sse_request",
        {"url": f"{local_sse_server}/sse/basic", "stop_on_done": False},
    )
    assert [e["data"] for e in r2.structured_content["events"]] == [  # type: ignore[index]
        "line1\nline2",
        "second",
        "[DONE]",
    ]

    r_cap = await mcp.call_tool(
        "sse_request",
        {"url": f"{local_sse_server}/sse/basic", "max_events": 1},
    )
    assert len(r_cap.structured_content["events"]) == 1  # type: ignore[index]

    # 3. POST + JSON + ApiSession 继承与 Set-Cookie 回写 + parse_json=True
    await mcp.call_tool(
        "session_set",
        {
            "session": "ai-chat",
            "base_url": local_sse_server,
            "headers": {"Authorization": "Bearer sse-session-token"},
        },
    )
    r3 = await mcp.call_tool(
        "sse_request",
        {
            "method": "POST",
            "url": "/sse/chat",
            "session": "ai-chat",
            "json": {"prompt": "hello-sse"},
            "parse_json": True,
        },
    )
    d3: dict[str, Any] = r3.structured_content  # type: ignore[assignment]
    assert d3["done_received"] is True
    assert d3["events"][0]["data"] == {
        "auth": "Bearer sse-session-token",
        "prompt": "hello-sse",
    }
    assert d3["events"][1]["data"] == "not-json-fallback"

    sess = await mcp.call_tool("session_get", {"session": "ai-chat"})
    assert {c["name"]: c["value"] for c in sess.structured_content["cookies"]} == {  # type: ignore[index]
        "sse_sid": "sse-cookie-val"
    }

    # 4. idle_timeout_seconds 提前超时返回已采集事件
    r_idle = await mcp.call_tool(
        "sse_request",
        {
            "url": f"{local_sse_server}/sse/slow",
            "timeout_seconds": 5.0,
            "idle_timeout_seconds": 0.08,
        },
    )
    assert r_idle.structured_content["timed_out"] is True  # type: ignore[index]
    assert [e["data"] for e in r_idle.structured_content["events"]] == ["first-fast"]  # type: ignore[index]


async def test_sse_connect_rejects_failed_handshakes_without_zombie_subscriptions(
    local_sse_server: str,
) -> None:
    """验证 sse_connect 遇到 4xx/非流式响应/连接失败时立即报错且不留僵尸订阅。"""
    mcp = create_mcp_server()

    for bad_url in (
        f"{local_sse_server}/sse/unauthorized",
        f"{local_sse_server}/sse/not-sse",
    ):
        with pytest.raises(ToolError) as err:
            await mcp.call_tool("sse_connect", {"url": bad_url})
        assert not isinstance(err.value, UnexpectedToolError)
        assert "[CONNECTION_ERROR]" in str(err.value)

    listed = await mcp.call_tool("sse_list", {})
    assert listed.structured_content == {"subscriptions": [], "total": 0}


async def test_sse_subscription_pool_cursor_replay_soft_wait_and_bounds(
    local_sse_server: str,
    tmp_path: Path,
) -> None:
    """验证 SseSubscription 游标增量、历史回放、软等待、溢出计数、池上限与空闲回收。"""
    lifecycle = LifecycleManager()
    mcp = create_mcp_server(
        config=ServerConfig(
            temp_dir=tmp_path,
            max_sse_connections=2,
            ring_buffer_size=3,
            idle_timeout_seconds=0.25,
        ),
        lifecycle=lifecycle,
    )

    await mcp.call_tool(
        "session_set",
        {"session": "stream-sess", "base_url": local_sse_server},
    )

    # 1. 连接 1：环形缓冲容量 3，推入 5 条并保持打开，测试游标溢出与回溯
    c1 = await mcp.call_tool(
        "sse_connect",
        {"url": "/sse/burst?count=5&keep_open=1", "session": "stream-sess"},
    )
    sse_id1 = c1.structured_content["sse_id"]  # type: ignore[index]
    assert c1.structured_content["status_code"] == 200  # type: ignore[index]

    # 等待 5 条事件写入环形缓冲
    await asyncio.sleep(0.1)
    read1 = await mcp.call_tool(
        "sse_read_events",
        {"sse_id": sse_id1, "max_events": 10, "timeout_seconds": 0.0, "parse_json": True},
    )
    d_read1: dict[str, Any] = read1.structured_content  # type: ignore[assignment]
    assert d_read1["dropped_count"] == 2
    assert [(e["seq"], e["data"]) for e in d_read1["events"]] == [
        (3, {"n": 3}),
        (4, {"n": 4}),
        (5, {"n": 5}),
    ]

    # 显式 since_seq=3 回放缓冲内保留的事件
    replay = await mcp.call_tool(
        "sse_read_events",
        {"sse_id": sse_id1, "since_seq": 3, "timeout_seconds": 0.0},
    )
    assert [e["seq"] for e in replay.structured_content["events"]] == [4, 5]  # type: ignore[index]

    # 空缓冲非阻塞 (0s) 与软超时 (0.05s)
    empty_nb = await mcp.call_tool(
        "sse_read_events",
        {"sse_id": sse_id1, "timeout_seconds": 0.0},
    )
    assert empty_nb.structured_content["events"] == []  # type: ignore[index]
    assert empty_nb.structured_content["timed_out"] is False  # type: ignore[index]

    empty_wait = await mcp.call_tool(
        "sse_read_events",
        {"sse_id": sse_id1, "timeout_seconds": 0.05},
    )
    assert empty_wait.structured_content["timed_out"] is True  # type: ignore[index]

    # Set-Cookie 已写回 ApiSession
    sess_snap = await mcp.call_tool("session_get", {"session": "stream-sess"})
    assert {c["name"]: c["value"] for c in sess_snap.structured_content["cookies"]} == {  # type: ignore[index]
        "sub_cookie": "sub-cookie-val"
    }

    # 2. 连接 2：延迟推流 + sse_read_events 软等待立即捕获
    c2 = await mcp.call_tool(
        "sse_connect",
        {"url": f"{local_sse_server}/sse/burst?count=1&delay=0.05&keep_open=1"},
    )
    sse_id2 = c2.structured_content["sse_id"]  # type: ignore[index]
    soft_hit = await mcp.call_tool(
        "sse_read_events",
        {"sse_id": sse_id2, "timeout_seconds": 1.5, "parse_json": True},
    )
    assert soft_hit.structured_content["timed_out"] is False  # type: ignore[index]
    assert soft_hit.structured_content["events"][0]["data"] == {"n": 1}  # type: ignore[index]

    # 3. 池上限为 2，第 3 个订阅触发 [POOL_LIMIT]
    with pytest.raises(ToolError) as pool_err:
        await mcp.call_tool("sse_connect", {"url": f"{local_sse_server}/sse/burst?keep_open=1"})
    assert not isinstance(pool_err.value, UnexpectedToolError)
    assert "[POOL_LIMIT]" in str(pool_err.value)

    # 4. sse_list 与幂等 sse_close
    listed = await mcp.call_tool("sse_list", {})
    assert listed.structured_content["total"] == 2  # type: ignore[index]

    closed1 = await mcp.call_tool("sse_close", {"sse_id": sse_id1})
    assert closed1.structured_content == {"sse_id": sse_id1, "closed": True, "found": True}
    closed1_again = await mcp.call_tool("sse_close", {"sse_id": sse_id1})
    assert closed1_again.structured_content == {
        "sse_id": sse_id1,
        "closed": False,
        "found": False,
    }

    with pytest.raises(ToolError) as missing_err:
        await mcp.call_tool("sse_read_events", {"sse_id": sse_id1})
    assert not isinstance(missing_err.value, UnexpectedToolError)
    assert "[NOT_FOUND]" in str(missing_err.value)

    # 5. 空闲超过 idle_timeout_seconds (0.25s) 自动回收剩余订阅
    await asyncio.sleep(0.35)
    after_idle = await mcp.call_tool("sse_list", {})
    assert after_idle.structured_content == {"subscriptions": [], "total": 0}

    # 6. sse_connect 支持 POST + JSON 体建连并读取，sse_read_events 非法参数抛出 [INVALID_PARAMS]
    c_post = await mcp.call_tool(
        "sse_connect",
        {
            "method": "POST",
            "url": "/sse/chat",
            "session": "stream-sess",
            "json": {"prompt": "post-connect"},
        },
    )
    post_id = c_post.structured_content["sse_id"]  # type: ignore[index]
    post_events = await mcp.call_tool(
        "sse_read_events",
        {"sse_id": post_id, "timeout_seconds": 1.0, "parse_json": True},
    )
    assert post_events.structured_content["events"][0]["data"]["prompt"] == "post-connect"  # type: ignore[index]

    for bad_read in (
        {"sse_id": ""},
        {"sse_id": post_id, "max_events": 0},
        {"sse_id": post_id, "timeout_seconds": -0.5},
        {"sse_id": post_id, "since_seq": -1},
    ):
        with pytest.raises(ToolError) as bad_read_err:
            await mcp.call_tool("sse_read_events", bad_read)
        assert not isinstance(bad_read_err.value, UnexpectedToolError)
        assert "[INVALID_PARAMS]" in str(bad_read_err.value)

    await lifecycle.aclose()


async def test_sse_request_payloads_cr_eol_session_timeout_and_errors(
    local_sse_server: str,
) -> None:
    """验证 params/headers/data/content、CR 分片换行、会话超时继承及错误码边界。"""
    mcp = create_mcp_server()

    # 1. GET params + headers
    r_get = await mcp.call_tool(
        "sse_request",
        {
            "url": f"{local_sse_server}/sse/echo-req",
            "params": {"mode": "stream", "v": "2"},
            "headers": {"X-Custom": "sse-hdr-val"},
            "parse_json": True,
        },
    )
    get_payload = r_get.structured_content["events"][0]["data"]  # type: ignore[index]
    assert get_payload["query"] == {"mode": "stream", "v": "2"}
    assert get_payload["custom"] == "sse-hdr-val"

    # 2. POST data (form) 与 content (raw text)
    r_form = await mcp.call_tool(
        "sse_request",
        {
            "method": "POST",
            "url": f"{local_sse_server}/sse/echo-req",
            "data": {"grant": "sse-form"},
            "parse_json": True,
        },
    )
    form_payload = r_form.structured_content["events"][0]["data"]  # type: ignore[index]
    assert "application/x-www-form-urlencoded" in form_payload["content_type"]
    assert "grant=sse-form" in form_payload["body"]

    r_raw = await mcp.call_tool(
        "sse_request",
        {
            "method": "POST",
            "url": f"{local_sse_server}/sse/echo-req",
            "content": "raw-sse-body",
            "headers": {"Content-Type": "text/plain"},
            "parse_json": True,
        },
    )
    raw_payload = r_raw.structured_content["events"][0]["data"]  # type: ignore[index]
    assert raw_payload["body"] == "raw-sse-body"

    # 3. CR-only 与跨分片 CRLF/CR 末尾空行不丢失
    r_cr = await mcp.call_tool("sse_request", {"url": f"{local_sse_server}/sse/cr-eol"})
    assert [e["data"] for e in r_cr.structured_content["events"]] == [  # type: ignore[index]
        "split-crlf",
        "cr-line1",
        "only-cr-end",
    ]

    # 4. 挂载 ApiSession 时省略 timeout_seconds 继承会话超时并在流中按总超时截断
    await mcp.call_tool(
        "session_set",
        {"session": "short-sse", "base_url": local_sse_server, "timeout_seconds": 0.14},
    )
    r_sess_timeout = await mcp.call_tool(
        "sse_request",
        {"url": "/sse/tick-stream?count=5&gap=0.08", "session": "short-sse"},
    )
    assert r_sess_timeout.structured_content["timed_out"] is True  # type: ignore[index]
    assert len(r_sess_timeout.structured_content["events"]) < 5  # type: ignore[index]

    # 5. 握手阻塞触发 [TIMEOUT]、未绑定端口触发 [CONNECTION_ERROR]、非法入参与缺失会话
    with pytest.raises(ToolError) as stall_err:
        await mcp.call_tool(
            "sse_request",
            {"url": f"{local_sse_server}/sse/stall-headers", "timeout_seconds": 0.1},
        )
    assert not isinstance(stall_err.value, UnexpectedToolError)
    assert "[TIMEOUT]" in str(stall_err.value)

    probe_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe_sock.bind(("127.0.0.1", 0))
    closed_port = probe_sock.getsockname()[1]
    probe_sock.close()

    with pytest.raises(ToolError) as conn_err:
        await mcp.call_tool(
            "sse_request",
            {"url": f"http://127.0.0.1:{closed_port}/down", "timeout_seconds": 5.0},
        )
    assert "[CONNECTION_ERROR]" in str(conn_err.value)

    with pytest.raises(ToolError) as conflict_err:
        await mcp.call_tool(
            "sse_request",
            {"url": f"{local_sse_server}/sse/basic", "json": {"a": 1}, "content": "raw"},
        )
    assert "[INVALID_PARAMS]" in str(conflict_err.value)

    with pytest.raises(ToolError) as missing_sess_err:
        await mcp.call_tool("sse_request", {"url": "/sse/basic", "session": "no-such-session"})
    assert "[NOT_FOUND]" in str(missing_sess_err.value)


def _generate_tls_pair(cert_dir: Path) -> tuple[Path, Path]:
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
    cert_path = cert_dir / "sse-cert.pem"
    key_path = cert_dir / "sse-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


async def test_sse_tls_verify_and_proxy_forwarding(
    local_sse_server: str,
    tmp_path: Path,
) -> None:
    """验证自签 TLS 下 verify_ssl 与 proxy 代理转发在 sse_request/sse_connect 中的行为。"""
    cert_path, key_path = _generate_tls_pair(tmp_path)

    async def tls_stream(_request: Request) -> StreamingResponse:
        async def _gen() -> AsyncIterator[bytes]:
            yield b'data: {"tls_sse": "ok"}\n\n'
            yield b"data: [DONE]\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    tls_app = Starlette(routes=[Route("/sse/tls", tls_stream, methods=["GET"])])
    tls_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tls_sock.bind(("127.0.0.1", 0))
    tls_sock.listen(16)
    tls_sock.setblocking(False)
    tls_port = tls_sock.getsockname()[1]
    tls_srv = _NoSignalServer(
        uvicorn.Config(
            tls_app,
            log_level="critical",
            ssl_certfile=str(cert_path),
            ssl_keyfile=str(key_path),
        )
    )
    tls_task = asyncio.create_task(tls_srv.serve(sockets=[tls_sock]))
    while not tls_srv.started:
        await asyncio.sleep(0.01)

    proxied_urls: list[str] = []

    async def _handle_proxy(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        up_writer: asyncio.StreamWriter | None = None
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            first_line = raw_head.decode("latin-1").split("\r\n", 1)[0]
            _method, target_url, _proto = first_line.split(" ", 2)
            proxied_urls.append(target_url)

            parsed = urlparse(target_url)
            up_reader, up_writer = await asyncio.open_connection(
                parsed.hostname or "127.0.0.1",
                parsed.port or 80,
            )
            path_q = parsed.path or "/"
            if parsed.query:
                path_q = f"{path_q}?{parsed.query}"
            req_bytes = (
                f"GET {path_q} HTTP/1.1\r\n"
                f"Host: {parsed.netloc}\r\n"
                "Accept: text/event-stream\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1")
            up_writer.write(req_bytes)
            await up_writer.drain()
            while True:
                chunk = await up_reader.read(4096)
                if not chunk:
                    break
                writer.write(chunk)
                await writer.drain()
        finally:
            if up_writer is not None:
                up_writer.close()
            writer.close()

    proxy_srv = await asyncio.start_server(_handle_proxy, "127.0.0.1", 0)
    proxy_port = proxy_srv.sockets[0].getsockname()[1]

    lifecycle = LifecycleManager()
    try:
        mcp = create_mcp_server(lifecycle=lifecycle)
        tls_url = f"https://127.0.0.1:{tls_port}/sse/tls"

        with pytest.raises(ToolError) as tls_req_err:
            await mcp.call_tool("sse_request", {"url": tls_url, "verify_ssl": True})
        assert "[TLS_ERROR]" in str(tls_req_err.value)

        tls_ok = await mcp.call_tool(
            "sse_request",
            {"url": tls_url, "verify_ssl": False, "parse_json": True},
        )
        assert tls_ok.structured_content["events"][0]["data"] == {"tls_sse": "ok"}  # type: ignore[index]

        with pytest.raises(ToolError) as tls_conn_err:
            await mcp.call_tool("sse_connect", {"url": tls_url, "verify_ssl": True})
        assert "[TLS_ERROR]" in str(tls_conn_err.value)
        assert (await mcp.call_tool("sse_list", {})).structured_content["total"] == 0  # type: ignore[index]

        conn_tls = await mcp.call_tool("sse_connect", {"url": tls_url, "verify_ssl": False})
        tls_sse_id = conn_tls.structured_content["sse_id"]  # type: ignore[index]
        tls_read = await mcp.call_tool(
            "sse_read_events",
            {"sse_id": tls_sse_id, "timeout_seconds": 1.0, "parse_json": True},
        )
        assert tls_read.structured_content["events"][0]["data"] == {"tls_sse": "ok"}  # type: ignore[index]
        await mcp.call_tool("sse_close", {"sse_id": tls_sse_id})

        proxy_url = f"http://127.0.0.1:{proxy_port}"
        prox_req = await mcp.call_tool(
            "sse_request",
            {"url": f"{local_sse_server}/sse/basic", "proxy": proxy_url},
        )
        assert prox_req.structured_content["done_received"] is True  # type: ignore[index]

        prox_conn = await mcp.call_tool(
            "sse_connect",
            {"url": f"{local_sse_server}/sse/basic", "proxy": proxy_url},
        )
        prox_id = prox_conn.structured_content["sse_id"]  # type: ignore[index]
        prox_read = await mcp.call_tool(
            "sse_read_events",
            {"sse_id": prox_id, "timeout_seconds": 1.0},
        )
        assert len(prox_read.structured_content["events"]) == 3  # type: ignore[index]
        await mcp.call_tool("sse_close", {"sse_id": prox_id})
        assert len(proxied_urls) == 2
    finally:
        await lifecycle.aclose()
        proxy_srv.close()
        await proxy_srv.wait_closed()
        tls_srv.should_exit = True
        await tls_task


async def test_sse_subscription_pagination_keepalive_errors_eof_and_aclose(
    local_sse_server: str,
    tmp_path: Path,
) -> None:
    """验证 sse_connect 异常、max_events 分页、读/收保活防误杀、EOF 与 aclose 优雅退出。"""
    lifecycle = LifecycleManager()
    mcp = create_mcp_server(
        config=ServerConfig(
            temp_dir=tmp_path,
            max_sse_connections=3,
            ring_buffer_size=20,
            idle_timeout_seconds=0.16,
        ),
        lifecycle=lifecycle,
    )

    try:
        # 1. 握手超时、拒连与缺失 ApiSession 不泄漏连接池配额
        with pytest.raises(ToolError) as stall_err:
            await mcp.call_tool(
                "sse_connect",
                {"url": f"{local_sse_server}/sse/stall-headers", "timeout_seconds": 0.1},
            )
        assert "[TIMEOUT]" in str(stall_err.value)

        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
        probe.close()
        with pytest.raises(ToolError) as refused_err:
            await mcp.call_tool("sse_connect", {"url": f"http://127.0.0.1:{closed_port}/down"})
        assert "[CONNECTION_ERROR]" in str(refused_err.value)

        with pytest.raises(ToolError) as miss_err:
            await mcp.call_tool("sse_connect", {"url": "/sse/basic", "session": "missing-sess"})
        assert "[NOT_FOUND]" in str(miss_err.value)
        assert (await mcp.call_tool("sse_list", {})).structured_content["total"] == 0  # type: ignore[index]

        # 2. max_events=2 分页增量读取全部 5 条缓冲事件
        c_page = await mcp.call_tool(
            "sse_connect",
            {"url": f"{local_sse_server}/sse/burst?count=5&keep_open=1"},
        )
        page_id = c_page.structured_content["sse_id"]  # type: ignore[index]
        await asyncio.sleep(0.08)

        b1 = await mcp.call_tool(
            "sse_read_events",
            {"sse_id": page_id, "max_events": 2, "timeout_seconds": 0.0, "parse_json": True},
        )
        b2 = await mcp.call_tool(
            "sse_read_events",
            {"sse_id": page_id, "max_events": 2, "timeout_seconds": 0.0, "parse_json": True},
        )
        b3 = await mcp.call_tool(
            "sse_read_events",
            {"sse_id": page_id, "max_events": 2, "timeout_seconds": 0.0, "parse_json": True},
        )
        assert [e["seq"] for e in b1.structured_content["events"]] == [1, 2]  # type: ignore[index]
        assert [e["seq"] for e in b2.structured_content["events"]] == [3, 4]  # type: ignore[index]
        assert [e["seq"] for e in b3.structured_content["events"]] == [5]  # type: ignore[index]
        await mcp.call_tool("sse_close", {"sse_id": page_id})

        # 3. 阻塞软等待 (> idle_timeout) 不被误杀，且自然 EOF 后返回 closed=True
        c_wait = await mcp.call_tool(
            "sse_connect",
            {"url": f"{local_sse_server}/sse/tick-stream?count=1&init_delay=0.24"},
        )
        wait_id = c_wait.structured_content["sse_id"]  # type: ignore[index]
        soft_res = await mcp.call_tool(
            "sse_read_events",
            {"sse_id": wait_id, "timeout_seconds": 0.6, "parse_json": True},
        )
        assert soft_res.structured_content["timed_out"] is False  # type: ignore[index]
        assert soft_res.structured_content["events"][0]["data"] == {"n": 1}  # type: ignore[index]

        await asyncio.sleep(0.05)
        eof_res = await mcp.call_tool(
            "sse_read_events",
            {"sse_id": wait_id, "timeout_seconds": 0.2},
        )
        assert eof_res.structured_content["closed"] is True  # type: ignore[index]
        snap_wait = await mcp.call_tool("sse_list", {})
        assert snap_wait.structured_content["subscriptions"][0]["closed"] is True  # type: ignore[index]
        await mcp.call_tool("sse_close", {"sse_id": wait_id})

        # 4. 持续接收事件刷新活跃时间 (总跨度 > idle_timeout 仍保持存活)
        c_keep = await mcp.call_tool(
            "sse_connect",
            {"url": f"{local_sse_server}/sse/tick-stream?count=4&gap=0.09"},
        )
        keep_id = c_keep.structured_content["sse_id"]  # type: ignore[index]
        await asyncio.sleep(0.32)
        keep_read = await mcp.call_tool(
            "sse_read_events",
            {"sse_id": keep_id, "max_events": 10, "timeout_seconds": 0.0},
        )
        assert len(keep_read.structured_content["events"]) >= 3  # type: ignore[index]
        await mcp.call_tool("sse_close", {"sse_id": keep_id})

        # 5. lifecycle.aclose() 优雅关闭活跃长订阅并清空连接池
        await mcp.call_tool("sse_connect", {"url": f"{local_sse_server}/sse/burst?keep_open=1"})
        assert (await mcp.call_tool("sse_list", {})).structured_content["total"] == 1  # type: ignore[index]
    finally:
        await lifecycle.aclose()

    assert (await mcp.call_tool("sse_list", {})).structured_content == {
        "subscriptions": [],
        "total": 0,
    }
