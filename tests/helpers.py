from __future__ import annotations

import asyncio
from collections.abc import Callable
from uuid import UUID

from harnessix.protocol.contracts import ThreadView
from harnessix.sdk.agent_client import AgentClient


async def wait_until(predicate: Callable[[], bool], *, timeout_seconds: float = 10) -> None:
    """轮询等待界面状态满足条件；超时抛`TimeoutError`。

    Textual的布局、RichLog的延迟写入和后台Controller都没有可订阅的完成事件，只等一次
    `pilot.pause()`在慢机器（Windows CI）上不够：控件尺寸未定时RichLog推迟写入，读到的是空的。
    """
    async with asyncio.timeout(timeout_seconds):
        while not predicate():  # noqa: ASYNC110 - 没有可订阅的完成事件
            await asyncio.sleep(0.02)


async def wait_for_turn_status(
    client: AgentClient,
    thread_id: UUID,
    status: str,
    *,
    timeout_seconds: float = 30.0,
) -> ThreadView:
    """等待后台Turn进入目标状态，避免把关闭动作或CI调度延迟当作同步原语。"""

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while True:
        thread = await client.get_thread(thread_id)
        turn = thread.latest_turn
        if turn is not None and turn.status == status:
            return thread
        if turn is not None and turn.status in {"completed", "failed", "cancelled", "interrupted"}:
            raise AssertionError(f"Turn提前进入非预期终态{turn.status}，期望{status}")
        if loop.time() >= deadline:
            raise AssertionError(f"Turn未在{timeout_seconds:g}秒内进入{status}")
        await asyncio.sleep(0.01)
