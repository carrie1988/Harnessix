"""宿主引擎：在本进程中组装 AgentWeft，执行会话中的各轮对话。"""

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from agentweft.adapters.checkpoint import CHECKPOINT_SCHEMA
from agentweft.contracts import ModelClient, Principal, RunEvent
from agentweft.kernel.catalog import Catalog
from agentweft.kernel.publication import InstanceEntry, publish
from agentweft.kernel.services import Platform, Services, assemble
from agentweft.kernel.upkeep import upkeep
from agentweft.kernel.worker import Worker
from agentweft.storage.control import ControlStore
from agentweft.storage.database import Database

from harnessix.coding.agent import CODER, FALLBACKS, Workbench, coding_application
from harnessix.coding.contracts import Limits, Task
from harnessix.coding.desk import Desk
from harnessix.host.retention import clean_up
from harnessix.host.store import Row, Store

# 本机只有一个用户。
_OWNER = Principal("local", "owner", "local")
# 编程 Agent 的应用实例名称。
_INSTANCE = "coding"
# 提交与取消任务需要的权限。
_PERMISSION = "harnessix.use"
# 任务只能由同一版本的应用接着执行。固定不变，升级后仍能继续没有完成的任务。
_RELEASE = "1"
# 执行权的时长。数据库只有本进程使用，异常退出后由下次启动立即接管（见 `Store.prepare`），
# 因此可以很长，电脑休眠后任务不会被误判为无人执行。
_LEASE_S = 12 * 3600
# 退出时等待任务停止的时长。
_STOPPING_S = 5.0
# 一轮对话中，等待用户决定时的状态。
_WAITING = "waiting_approval"


@dataclass(frozen=True, slots=True)
class BoundModel:
    """一个可以调用的模型。

    Attributes:
        name: 模型名称，用于观测。
        client: 模型客户端。
        timeout_s: 一次调用的总时长上限，包括重试。
    """

    name: str
    client: ModelClient
    timeout_s: float


class _LocalUser:
    """本机用户的身份与权限。"""

    async def authenticate(self, headers: Mapping[str, str]) -> Principal:
        """识别调用方。

        Args:
            headers: 请求头，未使用。

        Returns:
            本机用户。
        """
        return _OWNER

    async def permissions(self, principal: Principal) -> frozenset[str]:
        """查询权限。

        Args:
            principal: 用户。

        Returns:
            全部权限。
        """
        return frozenset({_PERMISSION})


class Engine:
    """执行对话的引擎。

    Attributes:
        services: 框架的服务。
        store: 会话存储。
        desk: 进程内登记处。
    """

    def __init__(self, services: Services, store: Store, desk: Desk) -> None:
        """由 `running_engine` 创建。

        Args:
            services: 框架的服务。
            store: 会话存储。
            desk: 进程内登记处。
        """
        self.services = services
        self.store = store
        self.desk = desk

    async def submit(self, turn: Row) -> None:
        """把一轮对话交给框架执行。重复提交没有影响。

        Args:
            turn: 已经登记的一轮。
        """
        previous = await self.store.resumable(turn["thread_id"])
        cancelled = previous is not None and previous["state"] == "cancelled"
        task = Task(
            thread_id=turn["thread_id"],
            turn_id=turn["turn_id"],
            prompt=turn["prompt"],
            limits=Limits.model_validate(turn["limits"]),
            continues=previous["run_id"] if previous else None,
            after_cancellation=cancelled and turn["retry_of"] is None,
        )
        key = str(task.turn_id)
        ticket = await self.services.admission.accept(_OWNER, _INSTANCE, task, key)
        await self.store.assign(task.turn_id, ticket.run_id)

    async def cancel(self, run_id: UUID) -> None:
        """请求取消。

        Args:
            run_id: 任务。
        """
        await self.services.views.cancel(_OWNER, run_id)

    async def events(self, run_id: UUID, after: int) -> list[RunEvent]:
        """读取任务事件。

        Args:
            run_id: 任务。
            after: 从哪个序号之后开始。

        Returns:
            事件，每次最多一页。
        """
        return await self.services.views.events(_OWNER.tenant_id, run_id, after)

    async def stop_turns(self) -> bool:
        """退出前取消正在执行的各轮。等待用户决定的保留，下次启动时继续等待。

        Returns:
            还有没结束的轮时为 True。
        """
        pending = await self._running()
        for turn in pending:
            await self.cancel(turn["run_id"])
        ends_at = asyncio.get_running_loop().time() + _STOPPING_S
        while pending and asyncio.get_running_loop().time() < ends_at:
            await asyncio.sleep(0.02)
            pending = await self._running()
        return bool(await self.store.unfinished())

    async def _running(self) -> list[dict[str, Any]]:
        """列出正在执行、不在等待用户的各轮。

        Returns:
            各轮。
        """
        return [turn for turn in await self.store.unfinished() if turn["status"] != _WAITING]


@asynccontextmanager
async def running_engine(
    dsn: str, store: Store, bench: Workbench, models: Sequence[BoundModel]
) -> AsyncIterator[Engine]:
    """启动引擎，退出时停止执行。

    Args:
        dsn: 数据库连接串。
        store: 会话存储，使用同一数据库。
        bench: 执行任务所需的对象。
        models: 主模型与备用模型，至少一个。

    Yields:
        引擎。
    """
    desk = bench.desk
    catalog = Catalog(_RELEASE)
    catalog.add(coding_application(bench))
    for index, model in enumerate(models):
        catalog.model(f"model-{index}", model.client)
    user = _LocalUser()
    platform = Platform(catalog=catalog, identity=user, access=user, secrets=bench.secrets)
    saved = Database(dsn, search_path=CHECKPOINT_SCHEMA)
    await saved.open()
    try:
        await clean_up(store.database, saved)
        await publish(catalog, ControlStore(store.database), [_instance(models)])
        services = assemble(platform, store.database, saved)
        async with upkeep(services):
            engine = Engine(services, store, desk)
            for turn in await store.unassigned():
                await engine.submit(turn)
            worker = Worker(services, "local", lease_s=_LEASE_S)
            job = asyncio.create_task(worker.run())
            try:
                yield engine
            finally:
                waiting = await engine.stop_turns()
                desk.closing = True
                worker.stop(0)
                # 等待用户决定的任务要交还给数据库；没有时不必等 worker 发现停止标志。
                await asyncio.wait({job}, timeout=_STOPPING_S if waiting else 0)
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
    finally:
        await saved.close()


def _instance(models: Sequence[BoundModel]) -> InstanceEntry:
    """生成应用实例的配置，把模型角色绑定到模型。

    Args:
        models: 主模型与备用模型。

    Returns:
        实例。没有用到的备用角色绑定到主模型，只为满足声明，不会被调用。
    """
    bindings = {}
    for index, role in enumerate((CODER, *FALLBACKS)):
        used = index if index < len(models) else 0
        model = models[used]
        bindings[role.name] = {
            "client": f"model-{used}",
            "model": model.name,
            "timeout_s": model.timeout_s,
        }
    return InstanceEntry(
        tenant=_OWNER.tenant_id,
        id=_INSTANCE,
        application="harnessix.coding",
        config={"models": bindings},
    )
