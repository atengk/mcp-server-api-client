"""零外部依赖的轻量纯 Python JSONPath 解析与提取模块。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from mcp_server_api_client.errors import ApiClientError, ErrorCode


@dataclass(frozen=True, slots=True)
class _FieldStep:
    key: str


@dataclass(frozen=True, slots=True)
class _IndexStep:
    index: int


@dataclass(frozen=True, slots=True)
class _WildcardStep:
    pass


@dataclass(frozen=True, slots=True)
class _SliceStep:
    start: int | None
    stop: int | None
    step: int | None


@dataclass(frozen=True, slots=True)
class _UnionStep:
    items: tuple[str | int, ...]


@dataclass(frozen=True, slots=True)
class _RecursiveStep:
    inner: _SimpleStep


_SimpleStep = _FieldStep | _IndexStep | _WildcardStep | _SliceStep | _UnionStep
_Step = _SimpleStep | _RecursiveStep


def _syntax_error(expr: str, detail: str) -> ApiClientError:
    return ApiClientError(
        ErrorCode.INVALID_PARAMS,
        f"非法 JSONPath 表达式 {expr!r}: {detail}",
    )


def _parse_quoted(expr: str, pos: int) -> tuple[str, int]:
    quote = expr[pos]
    idx = pos + 1
    chars: list[str] = []
    while idx < len(expr):
        ch = expr[idx]
        if ch == "\\":
            if idx + 1 >= len(expr):
                raise _syntax_error(expr, "转义字符未闭合")
            chars.append(expr[idx + 1])
            idx += 2
            continue
        if ch == quote:
            return "".join(chars), idx + 1
        chars.append(ch)
        idx += 1
    raise _syntax_error(expr, "引号字符串未闭合")


def _parse_int(expr: str, raw: str, *, allow_empty: bool) -> int | None:
    stripped = raw.strip()
    if not stripped:
        if allow_empty:
            return None
        raise _syntax_error(expr, "下标不能为空")
    try:
        return int(stripped)
    except ValueError as exc:
        raise _syntax_error(expr, f"非法的整数下标或切片参数: {stripped!r}") from exc


def _parse_bracket_content(expr: str, start: int) -> tuple[_SimpleStep, int]:
    idx = start
    length = len(expr)
    while idx < length and expr[idx].isspace():
        idx += 1

    if idx >= length:
        raise _syntax_error(expr, "方括号未闭合")

    # 1. 引号单键或引号键联合 ['a'] / ['a','b']
    if expr[idx] in ("'", '"'):
        keys: list[str] = []
        while idx < length:
            if expr[idx] not in ("'", '"'):
                raise _syntax_error(expr, "联合键名列表中缺少引号")
            key, idx = _parse_quoted(expr, idx)
            keys.append(key)
            while idx < length and expr[idx].isspace():
                idx += 1
            if idx < length and expr[idx] == ",":
                idx += 1
                while idx < length and expr[idx].isspace():
                    idx += 1
                continue
            if idx < length and expr[idx] == "]":
                step: _SimpleStep = (
                    _FieldStep(keys[0]) if len(keys) == 1 else _UnionStep(tuple(keys))
                )
                return step, idx + 1
            raise _syntax_error(expr, "方括号内存在意外字符")
        raise _syntax_error(expr, "方括号未闭合")

    # 2. 非引号内容：通配符 *、下标、切片或整数联合
    close_idx = expr.find("]", idx)
    if close_idx == -1:
        raise _syntax_error(expr, "方括号未闭合")

    inner = expr[idx:close_idx].strip()
    if not inner:
        raise _syntax_error(expr, "方括号不能为空")
    if inner == "*":
        return _WildcardStep(), close_idx + 1

    if ":" in inner:
        parts = inner.split(":")
        if len(parts) > 3:
            raise _syntax_error(expr, f"切片参数过多: {inner!r}")
        s_start = _parse_int(expr, parts[0], allow_empty=True)
        s_stop = _parse_int(expr, parts[1], allow_empty=True)
        s_step = _parse_int(expr, parts[2], allow_empty=True) if len(parts) == 3 else None
        if s_step == 0:
            raise _syntax_error(expr, "切片步长不能为 0")
        return _SliceStep(s_start, s_stop, s_step), close_idx + 1

    if "," in inner:
        indices: list[int] = []
        for part in inner.split(","):
            idx_val = _parse_int(expr, part, allow_empty=False)
            assert idx_val is not None
            indices.append(idx_val)
        return _UnionStep(tuple(indices)), close_idx + 1

    single_idx = _parse_int(expr, inner, allow_empty=False)
    assert single_idx is not None
    return _IndexStep(single_idx), close_idx + 1


def _parse_dot_target(expr: str, pos: int) -> tuple[_SimpleStep, int]:
    if pos >= len(expr):
        raise _syntax_error(expr, "点号后缺少属性名")
    if expr[pos] == "*":
        return _WildcardStep(), pos + 1
    end = pos
    while end < len(expr) and expr[end] not in ".[":
        end += 1
    name = expr[pos:end]
    if not name or name.strip() != name or "]" in name:
        raise _syntax_error(expr, f"非法的点号属性名: {name!r}")
    return _FieldStep(name), end


def parse_jsonpath(expr: str) -> list[_Step]:
    """将轻量 JSONPath 字符串编译为可执行步骤列表。

    Args:
        expr: JSONPath 表达式字符串（必须以 $ 开头）。

    Returns:
        按路径顺序排列的内部选择器步骤列表。

    Raises:
        ApiClientError: 表达式为空或存在语法错误时抛出 [INVALID_PARAMS]。
    """
    cleaned = expr.strip()
    if not cleaned or not cleaned.startswith("$"):
        raise _syntax_error(expr, "表达式必须以 $ 开头")

    steps: list[_Step] = []
    pos = 1
    length = len(cleaned)

    while pos < length:
        if cleaned[pos] == ".":
            if pos + 1 < length and cleaned[pos + 1] == ".":
                pos += 2
                if pos >= length:
                    raise _syntax_error(expr, "递归下降 .. 后缺少目标选择器")
                if cleaned[pos] == ".":
                    raise _syntax_error(expr, "不允许连续三个以上点号")
                if cleaned[pos] == "[":
                    inner, pos = _parse_bracket_content(cleaned, pos + 1)
                else:
                    inner, pos = _parse_dot_target(cleaned, pos)
                steps.append(_RecursiveStep(inner))
            else:
                inner, pos = _parse_dot_target(cleaned, pos + 1)
                steps.append(inner)
        elif cleaned[pos] == "[":
            step, pos = _parse_bracket_content(cleaned, pos + 1)
            steps.append(step)
        else:
            raise _syntax_error(expr, f"位置 {pos} 存在无法识别的字符: {cleaned[pos]!r}")

    return steps


def _iter_descendants_and_self(node: Any) -> Iterator[Any]:
    yield node
    if isinstance(node, dict):
        for val in node.values():
            yield from _iter_descendants_and_self(val)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_descendants_and_self(item)


def _apply_simple_step(node: Any, step: _SimpleStep) -> list[Any]:
    if isinstance(step, _FieldStep):
        if isinstance(node, dict) and step.key in node:
            return [node[step.key]]
        return []

    if isinstance(step, _IndexStep):
        if isinstance(node, list) and -len(node) <= step.index < len(node):
            return [node[step.index]]
        return []

    if isinstance(step, _WildcardStep):
        if isinstance(node, dict):
            return list(node.values())
        if isinstance(node, list):
            return list(node)
        return []

    if isinstance(step, _SliceStep):
        if isinstance(node, list):
            return list(node[slice(step.start, step.stop, step.step)])
        return []

    # _UnionStep
    matches: list[Any] = []
    for item in step.items:
        sub_step = _FieldStep(item) if isinstance(item, str) else _IndexStep(item)
        matches.extend(_apply_simple_step(node, sub_step))
    return matches


def _apply_step(node: Any, step: _Step) -> list[Any]:
    if isinstance(step, _RecursiveStep):
        matches: list[Any] = []
        for candidate in _iter_descendants_and_self(node):
            matches.extend(_apply_simple_step(candidate, step.inner))
        return matches
    return _apply_simple_step(node, step)


def extract_jsonpath(document: Any, expr: str) -> Any:
    """使用轻量 JSONPath 表达式从解析后的 JSON 文档中提取局部数据。

    单值确定路径（仅含字段与单一下标）返回单个匹配值或 None；
    含通配符、切片、联合或递归下降的多值路径返回匹配结果列表。

    Args:
        document: 已反序列化的 JSON Python 数据结构。
        expr: JSONPath 提取表达式（如 $.data.items[0:2].name）。

    Returns:
        提取到的标量、对象或列表。

    Raises:
        ApiClientError: 表达式语法非法时抛出 [INVALID_PARAMS]。
    """
    steps = parse_jsonpath(expr)
    if not steps:
        return document

    is_multi = any(
        isinstance(step, (_WildcardStep, _SliceStep, _UnionStep, _RecursiveStep)) for step in steps
    )
    if not is_multi:
        current: Any = document
        for step in steps:
            matched = _apply_step(current, step)
            if not matched:
                return None
            current = matched[0]
        return current

    nodes: list[Any] = [document]
    for step in steps:
        next_nodes: list[Any] = []
        for node in nodes:
            next_nodes.extend(_apply_step(node, step))
        nodes = next_nodes
    return nodes
