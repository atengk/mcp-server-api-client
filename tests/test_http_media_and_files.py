"""http_request 轻量 JSONPath 提取、ImageContent 内联与文件上传/落盘端到端测试。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import asyncio
import base64
import socket
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.types import ImageContent, TextContent
from starlette.applications import Starlette
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from mcp_server_api_client.config import ServerConfig
from mcp_server_api_client.server import create_mcp_server

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc\x00\x01\x00"
    b"\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _NoSignalServer(uvicorn.Server):
    def install_signal_handlers(self) -> None:
        return None


@pytest.fixture
async def media_http_server() -> AsyncIterator[str]:
    """启动支持大 JSON、图片、附件、二进制与 Multipart 上传的本地回环服务端。"""
    hits: list[str] = []

    async def big_json(_request: Request) -> JSONResponse:
        hits.append("big-json")
        items = [{"id": i, "name": f"item-{i}", "desc": "x" * 40} for i in range(25)]
        return JSONResponse({"data": {"total": len(items), "items": items}})

    async def plain_text(_request: Request) -> PlainTextResponse:
        return PlainTextResponse("plain-not-json")

    async def captcha_png(_request: Request) -> Response:
        return Response(content=TINY_PNG, media_type="image/png")

    async def huge_png(_request: Request) -> Response:
        oversized = TINY_PNG + (b"\x00" * (5 * 1024 * 1024 + 128))
        return Response(content=oversized, media_type="image/png")

    async def vector_svg(_request: Request) -> Response:
        return Response(content="<svg><circle r='5'/></svg>", media_type="image/svg+xml")

    async def binary_blob(_request: Request) -> Response:
        return Response(content=b"\x00\x01\x02\xff\xfe", media_type="application/octet-stream")

    async def attachment_csv(request: Request) -> Response:
        filename = request.query_params.get("name", "report.csv")
        return Response(
            content=b"id,name\n1,alice\n",
            media_type="text/plain",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    async def download_tail(_request: Request) -> Response:
        return Response(content=b"PK\x03\x04demo", media_type="application/octet-stream")

    async def root_bin(_request: Request) -> Response:
        return Response(content=b"\xaa\xbb\xcc", media_type="application/octet-stream")

    async def upload(request: Request) -> JSONResponse:
        form = await request.form()
        fields: dict[str, str] = {}
        uploaded: list[dict[str, Any]] = []
        for field_name, value in form.multi_items():
            if isinstance(value, UploadFile):
                raw = await value.read()
                uploaded.append(
                    {
                        "field": field_name,
                        "filename": value.filename,
                        "content_type": value.content_type,
                        "content": raw.decode("utf-8", errors="replace"),
                    }
                )
            else:
                fields[field_name] = str(value)
        return JSONResponse({"fields": fields, "files": uploaded, "hits": len(hits)})

    app = Starlette(
        routes=[
            Route("/", root_bin, methods=["GET"]),
            Route("/big-json", big_json, methods=["GET"]),
            Route("/plain", plain_text, methods=["GET"]),
            Route("/captcha.png", captcha_png, methods=["GET"]),
            Route("/huge.png", huge_png, methods=["GET"]),
            Route("/icon.svg", vector_svg, methods=["GET"]),
            Route("/blob", binary_blob, methods=["GET"]),
            Route("/export", attachment_csv, methods=["GET"]),
            Route("/download/archive.zip", download_tail, methods=["GET"]),
            Route("/upload", upload, methods=["POST"]),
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


async def test_http_request_extract_path_runs_before_truncation(
    media_http_server: str,
    tmp_path: Path,
) -> None:
    """验证 extract_path 在截断前提取 JSON，非 JSON 与非法语法抛 [INVALID_PARAMS]。"""
    mcp = create_mcp_server(config=ServerConfig(temp_dir=tmp_path, max_body_chars=80))

    res = await mcp.call_tool(
        "http_request",
        {
            "url": f"{media_http_server}/big-json",
            "extract_path": "$.data.items[0:2].name",
        },
    )
    data: dict[str, Any] = res.structured_content  # type: ignore[assignment]
    assert data["status_code"] == 200
    assert data["body_type"] == "json"
    assert data["truncated"] is False
    assert data["saved_to_path"] is None
    assert data["body"] == ["item-0", "item-1"]

    # 非 JSON 响应执行 extract_path -> [INVALID_PARAMS]
    with pytest.raises(ToolError) as non_json_exc:
        await mcp.call_tool(
            "http_request",
            {"url": f"{media_http_server}/plain", "extract_path": "$.a"},
        )
    assert not isinstance(non_json_exc.value, UnexpectedToolError)
    assert "[INVALID_PARAMS]" in str(non_json_exc.value)

    # 非法 JSONPath 表达式直接抛出 [INVALID_PARAMS]
    with pytest.raises(ToolError) as bad_expr_exc:
        await mcp.call_tool(
            "http_request",
            {"url": f"{media_http_server}/big-json", "extract_path": "bad_path"},
        )
    assert not isinstance(bad_expr_exc.value, UnexpectedToolError)
    assert "[INVALID_PARAMS]" in str(bad_expr_exc.value)


async def test_http_request_handles_raster_image_svg_and_oversized_image(
    media_http_server: str,
    tmp_path: Path,
) -> None:
    """验证小光栅图内联 ImageContent，>5MB 与指定 save_to_path 时落盘，SVG 返回文本源码。"""
    mcp = create_mcp_server(config=ServerConfig(temp_dir=tmp_path))

    # 1. <= 5MB 光栅 PNG 且未指定 save_to_path -> TextContent + ImageContent
    img_res = await mcp.call_tool("http_request", {"url": f"{media_http_server}/captcha.png"})
    assert img_res.structured_content is not None
    assert img_res.structured_content["body_type"] == "image"
    assert img_res.structured_content["body"] is None
    assert img_res.structured_content["saved_to_path"] is None
    assert len(img_res.content) == 2
    assert isinstance(img_res.content[0], TextContent)
    assert isinstance(img_res.content[1], ImageContent)
    assert img_res.content[1].mime_type == "image/png"
    assert base64.b64decode(img_res.content[1].data) == TINY_PNG

    # 2. > 5MB 光栅 PNG -> 降级落盘，不内联 ImageContent
    huge_res = await mcp.call_tool("http_request", {"url": f"{media_http_server}/huge.png"})
    assert len(huge_res.content) == 1
    assert isinstance(huge_res.content[0], TextContent)
    assert huge_res.structured_content is not None
    assert huge_res.structured_content["body_type"] == "image"
    saved_huge = huge_res.structured_content["saved_to_path"]
    assert saved_huge is not None
    assert Path(saved_huge).read_bytes().startswith(TINY_PNG)

    # 3. 显式传入 save_to_path 时保存图片且不内联 ImageContent
    explicit_img = tmp_path / "saved" / "captcha.png"
    save_res = await mcp.call_tool(
        "http_request",
        {"url": f"{media_http_server}/captcha.png", "save_to_path": str(explicit_img)},
    )
    assert len(save_res.content) == 1
    assert save_res.structured_content is not None
    assert save_res.structured_content["saved_to_path"] == explicit_img.as_posix()
    assert explicit_img.read_bytes() == TINY_PNG

    # 4. image/svg+xml 走文本分支返回源码
    svg_res = await mcp.call_tool("http_request", {"url": f"{media_http_server}/icon.svg"})
    assert len(svg_res.content) == 1
    assert svg_res.structured_content is not None
    assert svg_res.structured_content["body_type"] == "text"
    assert svg_res.structured_content["body"] == "<svg><circle r='5'/></svg>"


async def test_http_request_spills_binary_attachments_and_infers_save_to_path(
    media_http_server: str,
    tmp_path: Path,
) -> None:
    """验证二进制与 attachment 强制落盘，save_to_path 自动建父目录、覆写与目录文件名推断。"""
    mcp = create_mcp_server(config=ServerConfig(temp_dir=tmp_path / "spill"))

    # 1. 二进制自动落盘
    blob_res = await mcp.call_tool("http_request", {"url": f"{media_http_server}/blob"})
    blob_data: dict[str, Any] = blob_res.structured_content  # type: ignore[assignment]
    assert blob_data["body_type"] == "binary"
    assert blob_data["body"] is None
    assert blob_data["body_bytes"] == 5
    assert Path(blob_data["saved_to_path"]).read_bytes() == b"\x00\x01\x02\xff\xfe"

    # 2. text/plain + Content-Disposition: attachment 强制落盘
    att_res = await mcp.call_tool("http_request", {"url": f"{media_http_server}/export"})
    att_data: dict[str, Any] = att_res.structured_content  # type: ignore[assignment]
    assert att_data["body_type"] == "binary"
    assert att_data["body"] is None
    assert Path(att_data["saved_to_path"]).read_bytes() == b"id,name\n1,alice\n"

    # 3. save_to_path 为目录时按优先级推断文件名 (Content-Disposition -> URL 尾段 -> 默认扩展名)
    out_dir = tmp_path / "downloads"
    r1 = await mcp.call_tool(
        "http_request",
        {
            "url": f"{media_http_server}/export?name=../../safe-report.csv",
            "save_to_path": f"{out_dir.as_posix()}/",
        },
    )
    assert Path(r1.structured_content["saved_to_path"]) == out_dir / "safe-report.csv"  # type: ignore[index]
    assert (out_dir / "safe-report.csv").read_bytes() == b"id,name\n1,alice\n"

    r2 = await mcp.call_tool(
        "http_request",
        {
            "url": f"{media_http_server}/download/archive.zip",
            "save_to_path": str(out_dir),
        },
    )
    assert Path(r2.structured_content["saved_to_path"]) == out_dir / "archive.zip"  # type: ignore[index]
    assert (out_dir / "archive.zip").read_bytes() == b"PK\x03\x04demo"

    r3 = await mcp.call_tool(
        "http_request",
        {
            "url": f"{media_http_server}/",
            "save_to_path": str(out_dir),
        },
    )
    assert Path(r3.structured_content["saved_to_path"]) == out_dir / "response.bin"  # type: ignore[index]
    assert (out_dir / "response.bin").read_bytes() == b"\xaa\xbb\xcc"

    # 4. 显式文件路径支持创建父目录并覆写已有文件
    target_file = tmp_path / "new-parent" / "overwritten.dat"
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_bytes(b"stale-content")
    r4 = await mcp.call_tool(
        "http_request",
        {"url": f"{media_http_server}/blob", "save_to_path": str(target_file)},
    )
    assert Path(r4.structured_content["saved_to_path"]) == target_file  # type: ignore[index]
    assert target_file.read_bytes() == b"\x00\x01\x02\xff\xfe"

    # 5. 目标父路径被常规文件阻断导致无法落盘时，抛出 [INVALID_PARAMS] ToolError
    blocking_parent = tmp_path / "occupied-file"
    blocking_parent.write_text("occupied", encoding="utf-8")
    with pytest.raises(ToolError) as write_err:
        await mcp.call_tool(
            "http_request",
            {
                "url": f"{media_http_server}/blob",
                "save_to_path": str(blocking_parent / "child.bin"),
            },
        )
    assert not isinstance(write_err.value, UnexpectedToolError)
    assert "[INVALID_PARAMS]" in str(write_err.value)


async def test_http_request_multipart_files_and_validation(
    media_http_server: str,
    tmp_path: Path,
) -> None:
    """验证 files 支持单文件、多文件列表、描述符对象及与 data 共存，缺失文件抛 [INVALID_PARAMS]。"""
    mcp = create_mcp_server()
    f1 = tmp_path / "alpha.txt"
    f2 = tmp_path / "beta.txt"
    f1.write_text("content-alpha", encoding="utf-8")
    f2.write_text("content-beta", encoding="utf-8")

    # 1. 多文件列表 + 描述符对象 + data 表单字段共存
    res = await mcp.call_tool(
        "http_request",
        {
            "method": "POST",
            "url": f"{media_http_server}/upload",
            "data": {"bizType": "avatar-upload"},
            "files": {
                "docs": [str(f1), str(f2)],
                "avatar": {
                    "path": str(f1),
                    "filename": "custom-avatar.png",
                    "content_type": "image/png",
                },
            },
        },
    )
    body = res.structured_content["body"]  # type: ignore[index]
    assert body["fields"] == {"bizType": "avatar-upload"}
    assert len(body["files"]) == 3
    assert body["files"][0] == {
        "field": "docs",
        "filename": "alpha.txt",
        "content_type": "text/plain",
        "content": "content-alpha",
    }
    assert body["files"][1]["field"] == "docs"
    assert body["files"][1]["filename"] == "beta.txt"
    assert body["files"][2] == {
        "field": "avatar",
        "filename": "custom-avatar.png",
        "content_type": "image/png",
        "content": "content-alpha",
    }

    # 2. 单文件字符串简写
    single_res = await mcp.call_tool(
        "http_request",
        {
            "method": "POST",
            "url": f"{media_http_server}/upload",
            "files": {"single": str(f2)},
        },
    )
    assert single_res.structured_content["body"]["files"][0]["filename"] == "beta.txt"  # type: ignore[index]

    # 3. 缺失文件或互斥载荷抛出 [INVALID_PARAMS]
    for bad_args in (
        {"files": {"doc": str(tmp_path / "missing.txt")}},
        {"files": {"doc": str(f1)}, "json": {"a": 1}},
        {"files": {"doc": str(f1)}, "content": "raw"},
    ):
        with pytest.raises(ToolError) as exc_info:
            await mcp.call_tool(
                "http_request",
                {"method": "POST", "url": f"{media_http_server}/upload", **bad_args},
            )
        assert not isinstance(exc_info.value, UnexpectedToolError)
        assert "[INVALID_PARAMS]" in str(exc_info.value)
