"""WebSocket 短交互与 WsConnection 全双工连接池端到端测试。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import json
import socket
import ssl
from collections.abc import AsyncIterator
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
import websockets.asyncio.server as ws_server
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from websockets.datastructures import Headers
from websockets.http11 import Request as WsRequest
from websockets.http11 import Response as WsResponse

from mcp_server_api_client.config import ServerConfig
from mcp_server_api_client.server import LifecycleManager, create_mcp_server


@pytest.fixture
async def local_ws_server() -> AsyncIterator[dict[str, str]]:
    """启动本地异步 WebSocket 服务端，提供回显、二进制、慢响应与鉴权拒绝端点。"""

    def _process_request(
        _conn: ws_server.ServerConnection, request: WsRequest
    ) -> WsResponse | None:
        parsed = urlparse(request.path)
        if parsed.path == "/ws/unauthorized":
            return WsResponse(
                int(HTTPStatus.UNAUTHORIZED),
                "Unauthorized",
                Headers([("Content-Type", "text/plain")]),
                b"unauthorized",
            )
        if parsed.path == "/seed-cookies":
            return WsResponse(
                int(HTTPStatus.OK),
                "OK",
                Headers(
                    [
                        ("Content-Type", "text/plain"),
                        ("Set-Cookie", "sid_api=api-val; Path=/api"),
                        ("Set-Cookie", "sid_admin=admin-val; Path=/admin"),
                    ]
                ),
                b"ok",
            )
        return None

    async def _handler(conn: ws_server.ServerConnection) -> None:
        raw_path = conn.request.path if conn.request is not None else "/"
        parsed = urlparse(raw_path)
        path = parsed.path
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        headers = dict(conn.request.headers.raw_items()) if conn.request is not None else {}

        if path in ("/ws/echo", "/api/ws/echo"):
            await conn.send(
                json.dumps(
                    {
                        "event": "handshake",
                        "path": path,
                        "query": query,
                        "auth": headers.get("Authorization") or headers.get("authorization"),
                        "cookie": headers.get("Cookie") or headers.get("cookie"),
                    }
                )
            )
            async for msg in conn:
                if isinstance(msg, bytes):
                    await conn.send(msg + b"\x01")
                else:
                    await conn.send(f"echo:{msg}")
        elif path == "/ws/quiet":
            await asyncio.sleep(2.0)
        elif path == "/ws/burst":
            count = int(query.get("count", "5"))
            for idx in range(1, count + 1):
                await conn.send(json.dumps({"n": idx}))
            async for msg in conn:
                if isinstance(msg, bytes):
                    await conn.send(msg + b"\x02")
                else:
                    await conn.send(f"duplex:{msg}")
        elif path == "/ws/close-info":
            await conn.send("bye-msg")
            await conn.close(code=4001, reason="session expired by peer")
        elif path == "/ws/delayed":
            init_delay = float(query.get("init_delay", "0.2"))
            await asyncio.sleep(init_delay)
            await conn.send("delayed-ping")
            await asyncio.sleep(2.0)

    async with ws_server.serve(
        _handler,
        "127.0.0.1",
        0,
        process_request=_process_request,
    ) as server:
        port = server.sockets[0].getsockname()[1]
        yield {
            "ws": f"ws://127.0.0.1:{port}",
            "http": f"http://127.0.0.1:{port}",
        }


async def test_ws_send_once_formats_session_mapping_and_errors(
    local_ws_server: dict[str, str],
) -> None:
    """验证 ws_send_once 的 text/json/hex 收发、ApiSession http->ws 映射、Cookie 注入与边界异常。"""
    mcp = create_mcp_server()
    tools = [t.name for t in await mcp.list_tools()]
    assert "ws_send_once" in tools

    ws_base = local_ws_server["ws"]
    http_base = local_ws_server["http"]

    # 1. 无状态 text / json 发送与接收（max_messages=2 先收握手元信息再收回显）
    r_text = await mcp.call_tool(
        "ws_send_once",
        {
            "url": f"{ws_base}/ws/echo",
            "message": "hello-ws",
            "format": "text",
            "max_messages": 2,
        },
    )
    d_text: dict[str, Any] = r_text.structured_content  # type: ignore[assignment]
    assert d_text["sent_format"] == "text"
    assert d_text["timed_out"] is False
    assert len(d_text["messages"]) == 2
    assert d_text["messages"][1] == {
        "seq": 2,
        "frame_type": "text",
        "data": "echo:hello-ws",
        "byte_length": len(b"echo:hello-ws"),
    }

    r_json = await mcp.call_tool(
        "ws_send_once",
        {
            "url": f"{ws_base}/ws/echo",
            "message": {"cmd": "ping", "n": 7},
            "format": "json",
            "max_messages": 2,
        },
    )
    assert r_json.structured_content["messages"][1]["data"] == 'echo:{"cmd": "ping", "n": 7}'  # type: ignore[index]

    # 2. hex 二进制发送与响应 Hex 自动编码；非法 hex 抛出 [INVALID_PARAMS]
    r_hex = await mcp.call_tool(
        "ws_send_once",
        {
            "url": f"{ws_base}/ws/echo",
            "message": "de ad be ef",
            "format": "hex",
            "max_messages": 2,
        },
    )
    bin_msg = r_hex.structured_content["messages"][1]  # type: ignore[index]
    assert bin_msg["frame_type"] == "binary"
    assert bin_msg["data"] == "deadbeef01"
    assert bin_msg["byte_length"] == 5

    with pytest.raises(ToolError) as bad_hex:
        await mcp.call_tool(
            "ws_send_once",
            {"url": f"{ws_base}/ws/echo", "message": "not-hex-xyz", "format": "hex"},
        )
    assert not isinstance(bad_hex.value, UnexpectedToolError)
    assert "[INVALID_PARAMS]" in str(bad_hex.value)

    with pytest.raises(ToolError) as bad_text:
        await mcp.call_tool(
            "ws_send_once",
            {"url": f"{ws_base}/ws/echo", "message": {"k": 1}, "format": "text"},
        )
    assert "[INVALID_PARAMS]" in str(bad_text.value)

    # 3. 挂载 ApiSession (http:// + /api prefix)：自动转 ws://、按路径过滤 CookieJar 与 params
    await mcp.call_tool(
        "session_set",
        {
            "session": "ws-sess",
            "base_url": f"{http_base}/api",
            "headers": {"Authorization": "Bearer ws-token-123"},
        },
    )
    await mcp.call_tool(
        "http_request",
        {"url": f"{http_base}/seed-cookies", "session": "ws-sess"},
    )
    r_sess = await mcp.call_tool(
        "ws_send_once",
        {
            "url": "/ws/echo",
            "session": "ws-sess",
            "params": {"room": "alpha"},
            "cookies": {"tmp_ws": "once-only"},
            "message": "check-auth",
            "max_messages": 1,
        },
    )
    hs_payload = json.loads(r_sess.structured_content["messages"][0]["data"])  # type: ignore[index]
    assert hs_payload["path"] == "/api/ws/echo"
    assert hs_payload["query"] == {"room": "alpha"}
    assert hs_payload["auth"] == "Bearer ws-token-123"
    cookie_header = hs_payload["cookie"] or ""
    assert "sid_api=api-val" in cookie_header
    assert "tmp_ws=once-only" in cookie_header
    assert "sid_admin" not in cookie_header

    # 单次 cookies 不污染 ApiSession 持久 CookieJar
    sess_snap = await mcp.call_tool("session_get", {"session": "ws-sess"})
    cookies_map = {c["name"]: c["value"] for c in sess_snap.structured_content["cookies"]}  # type: ignore[index]
    assert cookies_map == {"sid_api": "api-val", "sid_admin": "admin-val"}

    # 4. 等待不足 max_messages 超时返回 timed_out=True；对端关闭返回 closed/close_code/close_reason
    r_quiet = await mcp.call_tool(
        "ws_send_once",
        {
            "url": f"{ws_base}/ws/quiet",
            "message": "nobody-answers",
            "timeout_seconds": 0.15,
            "max_messages": 1,
        },
    )
    assert r_quiet.structured_content["timed_out"] is True  # type: ignore[index]
    assert r_quiet.structured_content["messages"] == []  # type: ignore[index]

    r_closed_once = await mcp.call_tool(
        "ws_send_once",
        {
            "url": f"{ws_base}/ws/close-info",
            "message": "hi",
            "max_messages": 3,
        },
    )
    d_closed_once: dict[str, Any] = r_closed_once.structured_content  # type: ignore[assignment]
    assert d_closed_once["closed"] is True
    assert d_closed_once["close_code"] == 4001
    assert d_closed_once["close_reason"] == "session expired by peer"
    assert [m["data"] for m in d_closed_once["messages"]] == ["bye-msg"]


async def test_ws_connection_pool_duplex_cursor_close_info_and_limits(
    local_ws_server: dict[str, str],
    tmp_path: Path,
) -> None:
    """验证 WsConnectionPool 的握手拒连、全双工收发、游标/溢出错失、关闭状态、池上限与保活回收。"""
    lifecycle = LifecycleManager()
    mcp = create_mcp_server(
        config=ServerConfig(
            temp_dir=tmp_path,
            max_ws_connections=2,
            ring_buffer_size=3,
            idle_timeout_seconds=0.16,
        ),
        lifecycle=lifecycle,
    )
    ws_base = local_ws_server["ws"]
    http_base = local_ws_server["http"]

    try:
        # 1. 握手 401 拒绝建连且不留下僵尸连接
        with pytest.raises(ToolError) as unauth_err:
            await mcp.call_tool("ws_connect", {"url": f"{ws_base}/ws/unauthorized"})
        assert not isinstance(unauth_err.value, UnexpectedToolError)
        assert "[CONNECTION_ERROR]" in str(unauth_err.value)
        assert (await mcp.call_tool("ws_list", {})).structured_content == {
            "connections": [],
            "total": 0,
        }

        # 2. 挂载 ApiSession 建连后执行 session_clear 不应中断既有 WsConnection
        await mcp.call_tool(
            "session_set",
            {
                "session": "ws-pool-sess",
                "base_url": f"{http_base}/api",
                "headers": {"Authorization": "Bearer pool-tok"},
            },
        )
        c1 = await mcp.call_tool("ws_connect", {"url": "/ws/echo", "session": "ws-pool-sess"})
        ws_id1 = c1.structured_content["ws_id"]  # type: ignore[index]
        await mcp.call_tool("session_clear", {"session": "ws-pool-sess"})

        await mcp.call_tool("ws_send", {"ws_id": ws_id1, "message": "after-clear"})
        r_hs = await mcp.call_tool(
            "ws_recv",
            {"ws_id": ws_id1, "max_messages": 10, "timeout_seconds": 1.0},
        )
        all_msgs = [m["data"] for m in r_hs.structured_content["messages"]]  # type: ignore[index]
        if "echo:after-clear" not in all_msgs:
            r_echo = await mcp.call_tool(
                "ws_recv",
                {"ws_id": ws_id1, "max_messages": 10, "timeout_seconds": 1.0},
            )
            all_msgs.extend(m["data"] for m in r_echo.structured_content["messages"])  # type: ignore[index]
        assert "echo:after-clear" in all_msgs
        await mcp.call_tool("ws_close", {"ws_id": ws_id1})

        # 3. 环形缓冲淘汰、max_messages 分页与 since_seq 回放 + 双向 text/json/hex 发送
        c_burst = await mcp.call_tool("ws_connect", {"url": f"{ws_base}/ws/burst?count=5"})
        burst_id = c_burst.structured_content["ws_id"]  # type: ignore[index]
        for _ in range(25):
            snap = await mcp.call_tool("ws_list", {})
            conns = {c["ws_id"]: c for c in snap.structured_content["connections"]}  # type: ignore[index]
            if conns.get(burst_id, {}).get("last_seq", 0) >= 5:
                break
            await asyncio.sleep(0.02)

        p1 = await mcp.call_tool(
            "ws_recv",
            {"ws_id": burst_id, "max_messages": 2, "timeout_seconds": 0.0},
        )
        assert p1.structured_content["dropped_count"] == 2  # type: ignore[index]
        assert [m["seq"] for m in p1.structured_content["messages"]] == [3, 4]  # type: ignore[index]

        p2 = await mcp.call_tool(
            "ws_recv",
            {"ws_id": burst_id, "max_messages": 2, "timeout_seconds": 0.0},
        )
        assert [m["seq"] for m in p2.structured_content["messages"]] == [5]  # type: ignore[index]

        replay = await mcp.call_tool(
            "ws_recv",
            {"ws_id": burst_id, "since_seq": 3, "timeout_seconds": 0.0},
        )
        assert [m["seq"] for m in replay.structured_content["messages"]] == [4, 5]  # type: ignore[index]

        await mcp.call_tool(
            "ws_send",
            {"ws_id": burst_id, "message": {"ping": 1}, "format": "json"},
        )
        await mcp.call_tool(
            "ws_send",
            {"ws_id": burst_id, "message": "cafebabe", "format": "hex"},
        )
        collected_duplex: list[tuple[str, str]] = []
        for _ in range(5):
            if len(collected_duplex) >= 2:
                break
            r_duplex = await mcp.call_tool(
                "ws_recv",
                {"ws_id": burst_id, "max_messages": 10, "timeout_seconds": 1.0},
            )
            collected_duplex.extend(
                (m["frame_type"], m["data"])
                for m in r_duplex.structured_content["messages"]  # type: ignore[index]
            )
        assert collected_duplex == [
            ("text", 'duplex:{"ping": 1}'),
            ("binary", "cafebabe02"),
        ]

        # 非法 hex 发送与软等待超时
        with pytest.raises(ToolError) as bad_send_hex:
            await mcp.call_tool(
                "ws_send",
                {"ws_id": burst_id, "message": "xyz", "format": "hex"},
            )
        assert "[INVALID_PARAMS]" in str(bad_send_hex.value)

        r_to = await mcp.call_tool(
            "ws_recv",
            {"ws_id": burst_id, "timeout_seconds": 0.05},
        )
        assert r_to.structured_content["timed_out"] is True  # type: ignore[index]
        assert r_to.structured_content["messages"] == []  # type: ignore[index]

        # 4. 对端关闭码与原因传播；池上限限制为 2
        c_close_peer = await mcp.call_tool("ws_connect", {"url": f"{ws_base}/ws/close-info"})
        peer_id = c_close_peer.structured_content["ws_id"]  # type: ignore[index]
        with pytest.raises(ToolError) as pool_err:
            await mcp.call_tool("ws_connect", {"url": f"{ws_base}/ws/quiet"})
        assert "[POOL_LIMIT]" in str(pool_err.value)

        bye_texts: list[str] = []
        bye_meta: dict[str, Any] = {}
        for _ in range(5):
            r_bye = await mcp.call_tool("ws_recv", {"ws_id": peer_id, "timeout_seconds": 0.5})
            d_bye: dict[str, Any] = r_bye.structured_content  # type: ignore[assignment]
            bye_texts.extend(m["data"] for m in d_bye["messages"])
            bye_meta = d_bye
            if d_bye["closed"]:
                break
        assert bye_texts == ["bye-msg"]
        assert bye_meta["closed"] is True
        assert bye_meta["close_code"] == 4001
        assert bye_meta["close_reason"] == "session expired by peer"

        with pytest.raises(ToolError) as send_closed_err:
            await mcp.call_tool("ws_send", {"ws_id": peer_id, "message": "too-late"})
        assert "[CONNECTION_ERROR]" in str(send_closed_err.value)

        # 5. ws_list 字段完整校验与幂等 ws_close；活跃读者保护软等待不被 idle reaper 误杀
        listed = await mcp.call_tool("ws_list", {})
        assert listed.structured_content["total"] == 2  # type: ignore[index]
        by_id = {c["ws_id"]: c for c in listed.structured_content["connections"]}  # type: ignore[index]
        assert by_id[peer_id]["closed"] is True
        assert by_id[peer_id]["close_code"] == 4001
        assert by_id[peer_id]["close_reason"] == "session expired by peer"
        assert by_id[peer_id]["last_seq"] == 1
        assert by_id[burst_id]["closed"] is False
        assert by_id[burst_id]["last_seq"] == 7
        assert by_id[burst_id]["dropped_count"] == 4
        assert by_id[burst_id]["unread_count"] == 0
        assert by_id[burst_id]["buffered_count"] == 3
        assert (await mcp.call_tool("ws_close", {"ws_id": peer_id})).structured_content == {
            "ws_id": peer_id,
            "closed": True,
            "found": True,
        }
        assert (await mcp.call_tool("ws_close", {"ws_id": peer_id})).structured_content == {
            "ws_id": peer_id,
            "closed": False,
            "found": False,
        }
        await mcp.call_tool("ws_close", {"ws_id": burst_id})

        c_wait = await mcp.call_tool("ws_connect", {"url": f"{ws_base}/ws/delayed?init_delay=0.22"})
        wait_id = c_wait.structured_content["ws_id"]  # type: ignore[index]
        r_delayed = await mcp.call_tool(
            "ws_recv",
            {"ws_id": wait_id, "timeout_seconds": 0.6},
        )
        assert r_delayed.structured_content["timed_out"] is False  # type: ignore[index]
        assert r_delayed.structured_content["messages"][0]["data"] == "delayed-ping"  # type: ignore[index]

        # 超过 idle_timeout_seconds=0.16 后自动回收
        await asyncio.sleep(0.26)
        assert (await mcp.call_tool("ws_list", {})).structured_content == {
            "connections": [],
            "total": 0,
        }

        # 6. lifecycle.aclose() 优雅释放活跃长连接
        await mcp.call_tool("ws_connect", {"url": f"{ws_base}/ws/quiet"})
        assert (await mcp.call_tool("ws_list", {})).structured_content["total"] == 1  # type: ignore[index]
    finally:
        await lifecycle.aclose()

    assert (await mcp.call_tool("ws_list", {})).structured_content == {
        "connections": [],
        "total": 0,
    }


def _generate_ws_tls_pair(cert_dir: Path) -> tuple[Path, Path]:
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
    cert_path = cert_dir / "ws-cert.pem"
    key_path = cert_dir / "ws-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


async def test_ws_tls_proxy_timeouts_keepalive_and_error_contracts(
    local_ws_server: dict[str, str],
    tmp_path: Path,
) -> None:
    """验证 wss:// 自签 TLS、HTTP CONNECT 代理、握手超时、保活刷新及异常契约边界。"""
    cert_path, key_path = _generate_ws_tls_pair(tmp_path)
    srv_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ssl.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    async def _wss_handler(conn: ws_server.ServerConnection) -> None:
        async for msg in conn:
            await conn.send(f"wss:{msg}")

    # HTTP CONNECT 隧道代理与永不响应握手的 TCP 僵死桩
    connect_targets: list[str] = []

    async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass
        finally:
            writer.close()

    async def _handle_connect_proxy(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            first_line = raw_head.decode("latin-1").split("\r\n", 1)[0]
            _method, authority, _proto = first_line.split(" ", 2)
            connect_targets.append(authority)
            host, raw_port = authority.rsplit(":", 1)
            up_reader, up_writer = await asyncio.open_connection(host, int(raw_port))
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))
        except (OSError, asyncio.IncompleteReadError):
            writer.close()

    async def _handle_stall(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            await asyncio.sleep(1.0)
            await reader.read(64)
        finally:
            writer.close()

    proxy_srv = await asyncio.start_server(_handle_connect_proxy, "127.0.0.1", 0)
    proxy_port = proxy_srv.sockets[0].getsockname()[1]
    stall_srv = await asyncio.start_server(_handle_stall, "127.0.0.1", 0)
    stall_port = stall_srv.sockets[0].getsockname()[1]

    lifecycle = LifecycleManager()
    try:
        async with ws_server.serve(_wss_handler, "127.0.0.1", 0, ssl=srv_ssl) as wss_srv:
            wss_port = wss_srv.sockets[0].getsockname()[1]
            wss_url = f"wss://127.0.0.1:{wss_port}/ws/secure"

            mcp = create_mcp_server(
                config=ServerConfig(
                    temp_dir=tmp_path,
                    idle_timeout_seconds=0.18,
                ),
                lifecycle=lifecycle,
            )

            # 1. wss:// verify_ssl=True 抛出 [TLS_ERROR]，verify_ssl=False 成功
            with pytest.raises(ToolError) as tls_once_err:
                await mcp.call_tool(
                    "ws_send_once",
                    {"url": wss_url, "message": "tls", "verify_ssl": True},
                )
            assert "[TLS_ERROR]" in str(tls_once_err.value)

            ok_once = await mcp.call_tool(
                "ws_send_once",
                {"url": wss_url, "message": "tls-ok", "verify_ssl": False},
            )
            assert ok_once.structured_content["messages"][0]["data"] == "wss:tls-ok"  # type: ignore[index]

            with pytest.raises(ToolError) as tls_conn_err:
                await mcp.call_tool("ws_connect", {"url": wss_url, "verify_ssl": True})
            assert "[TLS_ERROR]" in str(tls_conn_err.value)

            conn_wss = await mcp.call_tool("ws_connect", {"url": wss_url, "verify_ssl": False})
            wss_id = conn_wss.structured_content["ws_id"]  # type: ignore[index]
            await mcp.call_tool("ws_send", {"ws_id": wss_id, "message": "ping-wss"})
            r_wss = await mcp.call_tool("ws_recv", {"ws_id": wss_id, "timeout_seconds": 1.0})
            assert r_wss.structured_content["messages"][0]["data"] == "wss:ping-wss"  # type: ignore[index]
            await mcp.call_tool("ws_close", {"ws_id": wss_id})

            # 1b. ApiSession https:// -> wss:// 自动映射与 verify_ssl=False / timeout_seconds 继承
            await mcp.call_tool(
                "session_set",
                {
                    "session": "wss-sess",
                    "base_url": f"https://127.0.0.1:{wss_port}/api",
                    "verify_ssl": False,
                    "timeout_seconds": 1.0,
                },
            )
            wss_sess_once = await mcp.call_tool(
                "ws_send_once",
                {"url": "/ws/secure", "session": "wss-sess", "message": "via-https-sess"},
            )
            assert wss_sess_once.structured_content["url"].startswith("wss://")  # type: ignore[index]
            assert (
                wss_sess_once.structured_content["messages"][0]["data"] == "wss:via-https-sess"  # type: ignore[index]
            )
            wss_sess_conn = await mcp.call_tool(
                "ws_connect",
                {"url": "/ws/secure", "session": "wss-sess"},
            )
            wss_sess_id = wss_sess_conn.structured_content["ws_id"]  # type: ignore[index]
            await mcp.call_tool("ws_close", {"ws_id": wss_sess_id})

            # 2. HTTP CONNECT 代理转发 ws_send_once 与 ws_connect
            proxy_url = f"http://127.0.0.1:{proxy_port}"
            ws_base = local_ws_server["ws"]
            prox_once = await mcp.call_tool(
                "ws_send_once",
                {
                    "url": f"{ws_base}/ws/echo",
                    "message": "via-proxy",
                    "max_messages": 2,
                    "proxy": proxy_url,
                },
            )
            assert prox_once.structured_content["messages"][1]["data"] == "echo:via-proxy"  # type: ignore[index]

            prox_conn = await mcp.call_tool(
                "ws_connect",
                {"url": f"{ws_base}/ws/echo", "proxy": proxy_url},
            )
            prox_id = prox_conn.structured_content["ws_id"]  # type: ignore[index]
            await mcp.call_tool("ws_close", {"ws_id": prox_id})
            assert len(connect_targets) == 2

            # 3. 握手僵死 [TIMEOUT]、端口拒连 [CONNECTION_ERROR]、缺失会话 [NOT_FOUND] 与非法入参
            with pytest.raises(ToolError) as stall_once_err:
                await mcp.call_tool(
                    "ws_send_once",
                    {
                        "url": f"ws://127.0.0.1:{stall_port}/stall",
                        "message": "x",
                        "timeout_seconds": 0.12,
                    },
                )
            assert "[TIMEOUT]" in str(stall_once_err.value)

            with pytest.raises(ToolError) as stall_conn_err:
                await mcp.call_tool(
                    "ws_connect",
                    {"url": f"ws://127.0.0.1:{stall_port}/stall", "timeout_seconds": 0.12},
                )
            assert "[TIMEOUT]" in str(stall_conn_err.value)

            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            probe.bind(("127.0.0.1", 0))
            closed_port = probe.getsockname()[1]
            probe.close()
            with pytest.raises(ToolError) as refused_err:
                await mcp.call_tool(
                    "ws_connect",
                    {"url": f"ws://127.0.0.1:{closed_port}/down", "timeout_seconds": 5.0},
                )
            assert "[CONNECTION_ERROR]" in str(refused_err.value)

            for bad_tool, bad_args, code in (
                (
                    "ws_send_once",
                    {"url": "http://127.0.0.1:8000/not-ws", "message": "hi"},
                    "[INVALID_PARAMS]",
                ),
                (
                    "ws_send_once",
                    {"url": "/ws", "message": "hi", "session": "no-sess"},
                    "[NOT_FOUND]",
                ),
                ("ws_connect", {"url": "/ws", "session": "no-sess"}, "[NOT_FOUND]"),
                ("ws_send", {"ws_id": "ws-missing", "message": "hi"}, "[NOT_FOUND]"),
                ("ws_recv", {"ws_id": "ws-missing", "timeout_seconds": 0.0}, "[NOT_FOUND]"),
                ("ws_send", {"ws_id": "", "message": "hi"}, "[INVALID_PARAMS]"),
                ("ws_recv", {"ws_id": "ws-x", "max_messages": 0}, "[INVALID_PARAMS]"),
                ("ws_recv", {"ws_id": "ws-x", "since_seq": -1}, "[INVALID_PARAMS]"),
                ("ws_close", {"ws_id": ""}, "[INVALID_PARAMS]"),
            ):
                with pytest.raises(ToolError) as err_box:
                    await mcp.call_tool(bad_tool, bad_args)
                assert not isinstance(err_box.value, UnexpectedToolError)
                assert code in str(err_box.value)

            # 4. 定期 ws_send / ws_recv 刷新活跃时间（总时长 > idle_timeout_seconds 仍保持活跃）
            keep_conn = await mcp.call_tool("ws_connect", {"url": f"{ws_base}/ws/echo"})
            keep_id = keep_conn.structured_content["ws_id"]  # type: ignore[index]
            await mcp.call_tool("ws_recv", {"ws_id": keep_id, "timeout_seconds": 0.5})
            for step in range(3):
                await asyncio.sleep(0.10)
                await mcp.call_tool("ws_send", {"ws_id": keep_id, "message": f"hb-{step}"})
                r_hb = await mcp.call_tool("ws_recv", {"ws_id": keep_id, "timeout_seconds": 0.5})
                assert r_hb.structured_content["messages"][0]["data"] == f"echo:hb-{step}"  # type: ignore[index]
            assert (await mcp.call_tool("ws_list", {})).structured_content["total"] == 1  # type: ignore[index]
            await mcp.call_tool("ws_close", {"ws_id": keep_id})
    finally:
        await lifecycle.aclose()
        proxy_srv.close()
        await proxy_srv.wait_closed()
        stall_srv.close()
        await stall_srv.wait_closed()
