"""SequenceRingBuffer 单调序号、游标消费与溢出计数单元测试。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import asyncio

from mcp_server_api_client.ring_buffer import SequenceRingBuffer


async def test_ring_buffer_cursor_overflow_and_replay() -> None:
    """验证游标增量消费、溢出淘汰计数 dropped_count 及 since_seq 无损回放。"""
    buf: SequenceRingBuffer[str] = SequenceRingBuffer(capacity=3)

    s1 = await buf.push("m1")
    s2 = await buf.push("m2")
    s3 = await buf.push("m3")
    assert (s1, s2, s3) == (1, 2, 3)

    # 1. 增量读取前 2 条并推进游标
    batch1 = await buf.read(limit=2)
    assert [(item.seq, item.value) for item in batch1.items] == [(1, "m1"), (2, "m2")]
    assert batch1.dropped_count == 0
    assert batch1.timed_out is False

    # 2. 继续推入 3 条触发环形溢出（容量 3，缓冲保留 seq 4, 5, 6；seq 3 在游标=2 之后被挤出）
    await buf.push("m4")
    await buf.push("m5")
    await buf.push("m6")

    batch2 = await buf.read(limit=10)
    assert [(item.seq, item.value) for item in batch2.items] == [(4, "m4"), (5, "m5"), (6, "m6")]
    assert batch2.dropped_count == 1

    # 3. 游标现已到达 6，传 since_seq=4 回放不破坏或回退当前已读游标
    replay = await buf.read(since_seq=4, limit=10)
    assert [(item.seq, item.value) for item in replay.items] == [(5, "m5"), (6, "m6")]
    assert replay.dropped_count == 0

    after_replay = await buf.read(limit=10)
    assert after_replay.items == []


async def test_ring_buffer_soft_wait_and_close_wakeup() -> None:
    """验证缓冲为空时等待超时软返回，以及后台推送或关闭时立即唤醒读取协程。"""
    buf: SequenceRingBuffer[str] = SequenceRingBuffer(capacity=5)

    timed = await buf.read(limit=10, timeout_seconds=0.05)
    assert timed.items == []
    assert timed.timed_out is True
    assert timed.closed is False

    async def _delayed_push() -> None:
        await asyncio.sleep(0.03)
        await buf.push("late-msg")

    pusher = asyncio.create_task(_delayed_push())
    woke = await buf.read(limit=10, timeout_seconds=1.0)
    await pusher
    assert [(i.seq, i.value) for i in woke.items] == [(1, "late-msg")]
    assert woke.timed_out is False

    async def _delayed_close() -> None:
        await asyncio.sleep(0.03)
        await buf.mark_closed(error="eof")

    closer = asyncio.create_task(_delayed_close())
    closed_read = await buf.read(limit=10, timeout_seconds=1.0)
    await closer
    assert closed_read.items == []
    assert closed_read.closed is True
    assert closed_read.timed_out is False
    assert closed_read.error == "eof"
