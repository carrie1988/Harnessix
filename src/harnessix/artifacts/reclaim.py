"""过期Artifact正文的自动回收：Runtime打开时回收一次，运行期间定期回收（ADR 0164）。"""

from __future__ import annotations

import asyncio
import logging
from time import monotonic
from typing import Protocol, runtime_checkable
from uuid import UUID

from harnessix.artifacts.contracts import CollectionReport

# 回收失败时记警告日志用的logger；日志只含异常类名，不含正文或标识。
_LOGGER = logging.getLogger(__name__)

# 每批扫描的行数（50行）；每批在一个写事务里完成；批次小，宿主同时提交的事件等待时间短。
RECLAIM_BATCH = 50
# 运行期间两轮回收之间的间隔，3600秒（1小时）。
RECLAIM_INTERVAL_SECONDS = 3600.0
# 打开Runtime时最多等这么久（2秒）；积压更多时剩余部分立即转入后台。
STARTUP_BUDGET_SECONDS = 2.0


@runtime_checkable
class ArtifactCollector(Protocol):
    """能分批回收过期正文的Artifact存储；`ArtifactReclaimer`只依赖这一个方法。"""

    async def collect(self, *, limit: int = 100, after: UUID | None = None) -> CollectionReport:
        """回收`after`之后的一批过期正文并返回本批结果；`next_after`为`None`表示一轮已扫完。

        Args:
            limit: 本批最多扫描的行数。
            after: 上一批的游标；None表示从头开始。

        Returns:
            本批的回收报告。
        """
        ...


class ArtifactReclaimer:
    """按游标扫完一轮到期正文；任何失败只记日志，等下一轮，不影响宿主与Turn。

    由`start_artifact_reclaim`在Agent Runtime打开时（恢复开放Turn之后）创建并启动，Runtime关闭时
    调用`stop`。同一时刻至多一个后台任务。
    """

    def __init__(
        self,
        store: ArtifactCollector,
        *,
        interval_seconds: float = RECLAIM_INTERVAL_SECONDS,
        startup_budget_seconds: float = STARTUP_BUDGET_SECONDS,
    ) -> None:
        """保存配置；不启动任何任务。

        Args:
            store: 能分批回收的Artifact存储。
            interval_seconds: 两轮回收之间的间隔（秒）。
            startup_budget_seconds: 启动时同步回收的时间预算（秒）。
        """
        self._store = store
        self._interval_seconds = interval_seconds
        self._startup_budget = startup_budget_seconds
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """先在启动预算内同步回收，再启动后台定期任务；预算内没扫完时后台立即从头接着扫。"""
        finished = await self._sweep(deadline=monotonic() + self._startup_budget)
        self._task = asyncio.create_task(
            self._periodic(0.0 if not finished else self._interval_seconds)
        )

    async def stop(self) -> None:
        """取消后台任务并等它结束；没有启动或已经停止时什么都不做。"""
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _periodic(self, delay_seconds: float) -> None:
        """后台任务主体：等`delay_seconds`秒后扫一轮，此后每隔`_interval_seconds`秒扫一轮，直到被`stop`取消。

        Args:
            delay_seconds: 第一轮之前的等待秒数；启动预算内没扫完时为0。
        """
        while True:
            await asyncio.sleep(delay_seconds)
            await self._sweep(deadline=None)
            delay_seconds = self._interval_seconds

    async def _sweep(self, *, deadline: float | None) -> bool:
        """从头按游标扫一轮，每批之间让出一次事件循环；返回是否扫完一轮。

        第一批总会执行；之后每批结束时检查`deadline`。

        Args:
            deadline: `time.monotonic()`时钟上的截止秒数；None表示不限时。

        Returns:
            扫完一轮时为True；到达`deadline`时为False；回收失败时记一条警告日志并返回True
            （本轮放弃，等下一轮）。

        Raises:
            asyncio.CancelledError: 任务被取消，原样传播。
        """
        after: UUID | None = None
        try:
            while True:
                report = await self._store.collect(limit=RECLAIM_BATCH, after=after)
                after = report.next_after
                if after is None:
                    return True
                if deadline is not None and monotonic() >= deadline:
                    return False
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            _LOGGER.warning("过期Artifact回收失败，等待下一轮：%s", type(error).__name__)
            return True


async def start_artifact_reclaim(store: object) -> ArtifactReclaimer | None:
    """只有能回收的Artifact存储才启动；其他发布器（测试替身等）不调度。

    Args:
        store: Agent Runtime使用的Artifact发布器；有`collect`方法才视为能回收。

    Returns:
        已启动的回收器（启动预算内的同步回收已完成）；`store`不能回收时为None。
    """
    if not isinstance(store, ArtifactCollector):
        return None
    reclaimer = ArtifactReclaimer(store)
    await reclaimer.start()
    return reclaimer
