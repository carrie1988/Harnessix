"""测试用的会话：像界面一样通过应用服务操作。"""

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4

from agentweft.contracts import ModelClient
from agentweft.storage.database import Database

from harnessix.app_server.service import AgentApplicationService
from harnessix.coding.agent import Abilities, Workbench
from harnessix.coding.containers import Container
from harnessix.coding.desk import Desk
from harnessix.coding.machine import SHELL, Machine
from harnessix.coding.tools import McpTools
from harnessix.host.engine import BoundModel, running_engine
from harnessix.host.records import SavedRecords
from harnessix.host.store import Store
from harnessix.host.timeline import turn_view
from harnessix.product_config.native_shells import POWERSHELL_ARGUMENTS, windows_powershell
from harnessix.protocol.contracts import (
    ApprovalRespondParams,
    EventsNextParams,
    EventsReplayParams,
    PublicApprovalDecision,
    PublicEvent,
    PublicItem,
    ThreadCreateParams,
    TurnCancelParams,
    TurnStartParams,
    TurnSteerParams,
    TurnView,
)
from harnessix.sandbox.confinement import Boundary, Confine

CLIENT = UUID(int=1)
# 等待任务的上限，超过说明任务卡住了。
_PATIENCE_S = 15.0
# 解释命令的程序，Windows 上是 PowerShell。
_SHELL = (str(windows_powershell(os.environ)), *POWERSHELL_ARGUMENTS) if os.name == "nt" else SHELL
_FINISHED = {"completed", "failed", "cancelled"}


@dataclass
class Session:
    """一个会话。

    Attributes:
        service: 应用服务。
        thread_id: 会话编号。
        events: 已经收到的事件。
    """

    service: AgentApplicationService
    thread_id: UUID
    events: list[PublicEvent] = field(default_factory=list)

    async def start(self, prompt: str, **options: object) -> TurnView:
        """开始一轮对话。"""
        params = TurnStartParams(
            thread_id=self.thread_id, request_id=uuid4().hex, prompt=prompt, **options
        )
        return (await self.service.start_turn(params)).turn

    async def ask(self, prompt: str, **options: object) -> TurnView:
        """开始一轮对话并等它结束。"""
        return await self.finished(await self.start(prompt, **options))

    async def finished(self, turn: TurnView) -> TurnView:
        """等待一轮对话结束。"""
        await self.until(
            lambda event: event.turn_id == turn.turn_id and _status(event) in _FINISHED
        )
        return await self.view(turn.turn_id)

    async def view(self, turn_id: UUID) -> TurnView:
        """读取一轮对话的现状。"""
        turn = await self.service.store.turn(self.thread_id, turn_id)
        assert turn is not None
        return turn_view(turn)

    async def until(self, wanted: Callable[[PublicEvent], bool]) -> PublicEvent:
        """接收事件，直到出现符合条件的一个。"""
        async with asyncio.timeout(_PATIENCE_S):
            while True:
                after = self.events[-1].cursor if self.events else 0
                params = EventsNextParams(
                    thread_id=self.thread_id, after_cursor=after, wait_ms=5000
                )
                found = (await self.service.next_events(params)).replay.events
                self.events.extend(found)
                for event in found:
                    if wanted(event):
                        return event

    async def approval(self) -> PublicItem:
        """等待下一个审批请求。"""
        event = await self.until(
            lambda event: (
                event.data.type == "item_started"
                and event.data.item.content.kind == "approval_request"
            )
        )
        return event.data.item

    async def decide(self, turn: TurnView, request: PublicItem, outcome: str, reason=None) -> None:
        """回答审批。"""
        await self.service.respond_approval(
            ApprovalRespondParams(
                request_id=uuid4().hex,
                thread_id=self.thread_id,
                turn_id=turn.turn_id,
                approval_id=request.content.approval_id,
                fingerprint=request.content.request_fingerprint,
                decision=PublicApprovalDecision(outcome=outcome, actor="user", reason=reason),
            ),
        )

    async def steer(self, turn: TurnView, text: str) -> None:
        """追加说明。"""
        params = TurnSteerParams(
            thread_id=self.thread_id, turn_id=turn.turn_id, request_id=uuid4().hex, text=text
        )
        await self.service.steer_turn(params)

    async def cancel(self, turn: TurnView) -> None:
        """取消一轮对话。"""
        params = TurnCancelParams(
            thread_id=self.thread_id, turn_id=turn.turn_id, request_id=uuid4().hex
        )
        await self.service.cancel_turn(params)

    async def history(self) -> list[PublicEvent]:
        """从头读取全部事件。"""
        params = EventsReplayParams(thread_id=self.thread_id, after_cursor=0, limit=1000)
        return list((await self.service.replay_events(params)).events)

    def items(self, kind: str) -> list[PublicItem]:
        """列出已经完成的某一类记录。"""
        return [
            event.data.item
            for event in self.events
            if event.data.type == "item_finished" and event.data.item.content.kind == kind
        ]


def _status(event: PublicEvent) -> str | None:
    """取出事件中的状态。"""
    return event.data.status if event.data.type == "turn_state_changed" else None


@asynccontextmanager
async def open_session(
    dsn: str,
    workspace: Path,
    model: ModelClient,
    *,
    thread_id: UUID | None = None,
    **options: object,
) -> AsyncIterator[Session]:
    """启动产品服务并打开会话。"""
    async with running_service(dsn, workspace, model, **options) as service:
        if thread_id is None:
            params = ThreadCreateParams(request_id=uuid4().hex, workspace=str(workspace))
            thread_id = (await service.create_thread(params, client=CLIENT)).thread.thread_id
        yield Session(service, thread_id)


@asynccontextmanager
async def running_service(
    dsn: str,
    workspace: Path,
    model: ModelClient,
    *,
    confine: Confine | None = None,
    trusted: bool = False,
    edits: bool = True,
    unattended: bool = False,
    mcp: McpTools | None = None,
    containers: tuple[Container, ...] = (),
    fallback: ModelClient | None = None,
) -> AsyncIterator[AgentApplicationService]:
    """启动产品服务。"""
    private = workspace.parent / "private"
    machine = Machine(
        Boundary(
            workspace=workspace, private=private, hidden=(private.parent,), home=Path("/nowhere")
        ),
        confine,
        timeout_s=60,
        output_bytes=1_000_000,
        shell=_SHELL,
    )
    machine.prepare()
    database = Database(dsn)
    await database.open()
    try:
        store = Store(database)
        await store.prepare()
        bench = Workbench(
            machine=machine,
            can=Abilities(trusted=trusted, edits=edits, host_commands=confine is not None),
            desk=Desk(),
            records=SavedRecords(database),
            containers=containers,
            mcp=mcp or McpTools(),
            secrets=("sk-very-secret",),
            fallbacks=int(fallback is not None),
            context_tokens=200_000,
            unattended=unattended,
            identity="You are a test model.",
            strict=unattended,
            read_timeout_s=None,
        )
        models = [BoundModel("test", client, 60) for client in (model, fallback) if client]
        async with running_engine(dsn, store, bench, models) as engine:
            service = AgentApplicationService(engine, workspace)
            yield service
            await service.close()
    finally:
        await database.close()
