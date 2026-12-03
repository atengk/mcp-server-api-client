"""零外部依赖轻量 JSONPath 解析与提取器单元测试。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import pytest

from mcp_server_api_client.errors import ApiClientError, ErrorCode
from mcp_server_api_client.jsonpath import extract_jsonpath

SAMPLE_DOC = {
    "code": 200,
    "meta": {"request.id": "req-99", "x-trace": "trace-1"},
    "data": {
        "user": {"id": 101, "name": "Ateng"},
        "items": [
            {"id": 1, "name": "alpha", "tags": ["a", "b"]},
            {"id": 2, "name": "beta", "tags": ["c"]},
            {"id": 3, "name": "gamma", "tags": []},
        ],
    },
}


def test_jsonpath_extracts_root_dot_bracket_and_negative_index() -> None:
    """验证根路径 $、点号访问、引号键名与正负数组下标。"""
    assert extract_jsonpath(SAMPLE_DOC, "$") == SAMPLE_DOC
    assert extract_jsonpath(SAMPLE_DOC, "$.data.user.name") == "Ateng"
    assert extract_jsonpath(SAMPLE_DOC, '$.meta["request.id"]') == "req-99"
    assert extract_jsonpath(SAMPLE_DOC, "$.meta['x-trace']") == "trace-1"
    assert extract_jsonpath(SAMPLE_DOC, "$.data.items[0].name") == "alpha"
    assert extract_jsonpath(SAMPLE_DOC, "$.data.items[-1].id") == 3
    assert extract_jsonpath(SAMPLE_DOC, "$.data.missing.deep") is None
    assert extract_jsonpath(SAMPLE_DOC, "$.data.items[99]") is None


def test_jsonpath_extracts_wildcard_slice_union_and_recursive_descent() -> None:
    """验证通配符 [*]/.*、数组切片 [a:b]、联合选择器与递归下降 ..。"""
    assert extract_jsonpath(SAMPLE_DOC, "$.data.items[*].name") == ["alpha", "beta", "gamma"]
    assert extract_jsonpath(SAMPLE_DOC, "$.data.items[0:2].id") == [1, 2]
    assert extract_jsonpath(SAMPLE_DOC, "$.data.items[1:].name") == ["beta", "gamma"]
    assert extract_jsonpath(SAMPLE_DOC, "$.data.items[-2:].id") == [2, 3]
    assert extract_jsonpath(SAMPLE_DOC, "$.data.items[0,2].name") == ["alpha", "gamma"]
    assert extract_jsonpath(SAMPLE_DOC, "$.data.user.*") == [101, "Ateng"]
    assert extract_jsonpath(SAMPLE_DOC, "$..id") == [101, 1, 2, 3]
    assert extract_jsonpath(SAMPLE_DOC, "$..['request.id']") == ["req-99"]
    assert extract_jsonpath(SAMPLE_DOC, "$.data.items[*].missing") == []


@pytest.mark.parametrize(
    "bad_expr",
    [
        "",
        "   ",
        "data.items",
        "$.",
        "$..",
        "$...",
        "$.items[]",
        "$.items[abc]",
        "$.items[0:2:0]",
        "$.items[0",
        "$.meta['unclosed]",
        "$.a]",
    ],
)
def test_jsonpath_rejects_invalid_syntax(bad_expr: str) -> None:
    """验证非法 JSONPath 表达式抛出 [INVALID_PARAMS] ApiClientError。"""
    with pytest.raises(ApiClientError) as exc_info:
        extract_jsonpath(SAMPLE_DOC, bad_expr)
    assert exc_info.value.code == ErrorCode.INVALID_PARAMS
