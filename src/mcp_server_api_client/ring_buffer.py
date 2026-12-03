"""面向后台长连接的定容单调序号环形缓冲与异步游标读取模块。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass
from typing import Generic, TypeVar

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class SequencedItem(Generic[T]):
    """带单调递增序号的缓冲消息条目。"""

    seq: int
    value: T


@dataclass(frozen=True, slots=True)
class RingReadResult(Generic[T]):
    """单次游标读取返回的结果视图。"""

    items: list[SequencedItem[T]]
    dropped_count: int
    timed_out: bool
    closed: bool
    error: str | None = None


@dataclass(frozen=True, slots=True)
class RingBufferStats:
    """缓冲池快照统计信息。"""

    buffered_count: int
    unread_count: int
    total_dropped: int
    last_seq: int
    closed: bool
    error: str | None = None


class SequenceRingBuffer(Generic[T]):
    """协程安全的有界单调序号环形缓冲，支持游标增量消费、历史回溯与软超时等待。"""

    def __init__(self, capacity: int = 200) -> None:
        """初始化指定容量的环形缓冲。

        Args:
            capacity: 最大保留条目数，超出时从头部自动淘汰最旧条目。

        Raises:
            ValueError: 当 capacity 小于 1 时抛出。
        """
        if capacity < 1:
            raise ValueError("capacity 必须大于等于 1")
        self._capacity = capacity
        self._items: deque[SequencedItem[T]] = deque(maxlen=capacity)
        self._cond = asyncio.Condition()
        self._last_seq = 0
        self._cursor_seq = 0
        self._closed = False
        self._error: str | None = None

    async def push(self, value: T) -> int:
        """向环形缓冲写入一条新数据并唤醒等待中的读取协程。

        Args:
            value: 待入队的事件或消息载荷。

        Returns:
            分配给该条目的单调递增序号 seq（从 1 开始）。
        """
        async with self._cond:
            self._last_seq += 1
            seq = self._last_seq
            self._items.append(SequencedItem(seq=seq, value=value))
            self._cond.notify_all()
            return seq

    async def mark_closed(self, error: str | None = None) -> None:
        """标记底层流已结束或关闭，并立即唤醒全部阻塞读取方。

        Args:
            error: 可选关闭或异常原因描述。
        """
        async with self._cond:
            self._closed = True
            if error is not None:
                self._error = error
            self._cond.notify_all()

    def _collect_unlocked(
        self,
        *,
        since_seq: int | None,
        limit: int,
    ) -> tuple[list[SequencedItem[T]], int]:
        after_seq = since_seq if since_seq is not None else self._cursor_seq
        if not self._items:
            return [], 0
        earliest_seq = self._items[0].seq
        missed = max(0, (earliest_seq - 1) - after_seq)
        matched = [item for item in self._items if item.seq > after_seq][:limit]
        if matched and since_seq is None:
            self._cursor_seq = matched[-1].seq
        return matched, missed

    async def read(
        self,
        *,
        since_seq: int | None = None,
        limit: int = 50,
        timeout_seconds: float = 0.0,
    ) -> RingReadResult[T]:
        """读取增量或指定序号之后的消息，支持软超时等待。

        Args:
            since_seq: 可选起始回溯序号（仅返回 seq > since_seq 的条目且不修改内置游标）；
                为 None 时使用内置游标并向后推进。
            limit: 单次最多返回条目数量。
            timeout_seconds: 当无匹配数据时最多阻塞等待的秒数（<= 0 表示立即返回）。

        Returns:
            包含本次条目列表、溢出错失计数、超时标志及关闭状态的 RingReadResult。
        """
        deadline = time.monotonic() + timeout_seconds if timeout_seconds > 0 else None

        async with self._cond:
            while True:
                matched, missed = self._collect_unlocked(since_seq=since_seq, limit=limit)
                if matched:
                    return RingReadResult(
                        items=matched,
                        dropped_count=missed,
                        timed_out=False,
                        closed=self._closed,
                        error=self._error,
                    )
                if self._closed or deadline is None:
                    return RingReadResult(
                        items=[],
                        dropped_count=missed if self._closed else 0,
                        timed_out=False,
                        closed=self._closed,
                        error=self._error,
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return RingReadResult(
                        items=[],
                        dropped_count=0,
                        timed_out=True,
                        closed=False,
                        error=None,
                    )
                try:
                    await asyncio.wait_for(self._cond.wait(), timeout=remaining)
                except TimeoutError:
                    matched, missed = self._collect_unlocked(since_seq=since_seq, limit=limit)
                    return RingReadResult(
                        items=matched,
                        dropped_count=missed if (matched or self._closed) else 0,
                        timed_out=not matched and not self._closed,
                        closed=self._closed,
                        error=self._error,
                    )

    async def snapshot_stats(self) -> RingBufferStats:
        """获取当前缓冲占用、未读数、历史总淘汰数及关闭状态快照。

        Returns:
            包含缓冲统计与关闭诊断状态的 RingBufferStats。
        """
        async with self._cond:
            buffered = len(self._items)
            unread = sum(1 for item in self._items if item.seq > self._cursor_seq)
            total_dropped = max(0, self._last_seq - buffered)
            return RingBufferStats(
                buffered_count=buffered,
                unread_count=unread,
                total_dropped=total_dropped,
                last_seq=self._last_seq,
                closed=self._closed,
                error=self._error,
            )
