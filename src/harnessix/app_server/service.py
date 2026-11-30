"""App Server的应用服务：把每个协议方法落到Agent Runtime与Session上。

命令经幂等账本执行（`command_runtime`），查询经只读边界执行（`query_runtime`）；两者的输入与输出
都过公开数据保护。除此之外这里只管两件连接期的事：让Turn在后台继续执行的任务，以及供
`events/next`取走的实时增量缓冲。

本模块不负责：Turn的状态机与工具执行（Agent Runtime）、持久化（Session）、JSON-RPC的状态与
编解码（`server`）。
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import UUID, uuid5

from harnessix.agent.runtime import AgentRuntime
from harnessix.app_server.artifacts import ScopedProtocolArtifactReader
from harnessix.app_server.command_runtime import AgentServiceError as AgentServiceError
from harnessix.app_server.command_runtime import execute_command
from harnessix.app_server.preview_streams import NO_PREVIEWS, PreviewStreams
from harnessix.app_server.query_runtime import (
    ThreadSignals,
    execute_query,
    poll_events,
    replay_snapshot,
)
from harnessix.domain.models import ApprovalDecision, ApprovalOutcome
from harnessix.protocol.contracts import (
    ApprovalRespondParams,
    ArtifactPageResult,
    ArtifactReadParams,
    CommandParams,
    EventsNextParams,
    EventsNextResult,
    EventsReplayParams,
    EventsReplayResult,
    ProtocolModel,
    PublicItemDelta,
    QuestionRespondParams,
    ThreadArchiveParams,
    ThreadCreateParams,
    ThreadForkParams,
    ThreadGetParams,
    ThreadListParams,
    ThreadListResult,
    ThreadResult,
    ThreadResumeParams,
    TurnCancelParams,
    TurnResult,
    TurnResumeParams,
    TurnRetryParams,
    TurnStartParams,
    TurnSteerParams,
)
from harnessix.protocol.projection import project_thread, project_turn
from harnessix.protocol.requests import ProtocolRequestStore
from harnessix.session.ports import SessionStore
from harnessix.thread.approvals import SYSTEM_APPROVAL_ACTOR_PREFIX
from harnessix.thread.models import Budget, ItemDelta, Thread, Turn, TurnStatus


def _budget(value: object) -> Budget | None:
    """把公开预算换成内核预算；客户端没有给预算时返回`None`，由内核取默认值。"""
    if value is None:
        return None
    assert isinstance(value, ProtocolModel)
    # 公共JSON保持驼峰；领域模型只接收Python字段名，不能继承协议默认别名。
    return Budget.model_validate(value.model_dump(by_alias=False))


def _resolved_workspace(value: str) -> Path:
    return Path(value).resolve(strict=True)


class AgentApplicationService:
    """协议方法的执行者：每个公开方法对应一个协议方法，领域状态都在Runtime与Session里。

    它自己只持有连接期的内存状态：后台执行Turn的任务（每个Turn至多一个），以及每个Thread最近的
    实时增量（上限1000条，溢出时丢弃最旧的并记下缺口）。这些状态不持久化；进程重启后由客户端
    调用`thread/resume`让Turn继续。

    方法失败时抛出`AgentServiceError`，`code`取自内核的`KernelError`或账本错误。`close()`之后
    不再调度后台Turn。

    Args:
        runtime: Agent Runtime。
        store: Session；必须就是`runtime`使用的那个。
        requests: 命令幂等账本。
        artifact_reader: Artifact读取端口；省略时不提供`artifact/read`。
        workspace: 本服务绑定的Workspace；给出后`thread/create`只接受这一个Workspace。

    Raises:
        ValueError: `store`或`artifact_reader`绑定的Session与`runtime`的不是同一个。
        OSError: `workspace`不存在或无法解析。
    """

    def __init__(
        self,
        runtime: AgentRuntime,
        store: SessionStore,
        requests: ProtocolRequestStore,
        artifact_reader: ScopedProtocolArtifactReader | None = None,
        workspace: str | Path | None = None,
    ) -> None:
        if runtime.store is not store:
            raise ValueError("App Server必须绑定Agent Runtime的同一Session")
        if artifact_reader is not None and artifact_reader.session is not store:
            raise ValueError("Artifact Reader必须绑定App Server的同一Session")
        self.runtime = runtime
        self.store = store
        self.requests = requests
        self.artifact_reader = artifact_reader
        self.workspace = None if workspace is None else Path(workspace).resolve(strict=True)
        self._tasks: dict[UUID, asyncio.Task[Turn]] = {}
        # 每个Thread缓冲的实时增量条数上限；也是events/next一次能取走的最大条数。
        self._delta_limit = 1000
        self._deltas: dict[UUID, deque[ItemDelta]] = {}
        self._delta_gaps: set[UUID] = set()
        self._signals = ThreadSignals(store.appends)
        self._unsubscribe_deltas = runtime.subscribe_deltas(self._receive_delta)
        self._closed = False

    def _receive_delta(self, delta: ItemDelta) -> None:
        """Runtime的增量回调：存入该Thread的缓冲并唤醒长轮询。

        缓冲已满时丢弃最旧的一条并记下缺口，下一次`events/next`以`live_gap`告诉客户端。
        """
        buffer = self._deltas.setdefault(delta.thread_id, deque())
        if len(buffer) >= self._delta_limit:
            buffer.popleft()
            self._delta_gaps.add(delta.thread_id)
        buffer.append(delta.model_copy(deep=True))
        self._signals.wake(delta.thread_id)

    def _spawn(self, thread_id: UUID, turn_id: UUID) -> None:
        """在后台任务里继续执行一个Turn；该Turn已有未结束的任务，或服务已关闭时不作处理。

        任务的异常在完成回调里取走：失败已由Runtime写入Turn，不需要再向外报告。
        """
        if self._closed:
            return
        existing = self._tasks.get(turn_id)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(
            self.runtime.resume_turn(thread_id, turn_id),
            name=f"harnessix-turn-{turn_id}",
        )
        self._tasks[turn_id] = task

        def settled(completed: asyncio.Task[Turn]) -> None:
            if self._tasks.get(turn_id) is completed:
                self._tasks.pop(turn_id, None)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(settled)

    async def close(self, *, grace_seconds: float = 5.0) -> None:
        """关闭服务：停止接收增量、放行全部长轮询，并结束后台Turn；可以重复调用。

        Args:
            grace_seconds: 等待后台Turn自行结束的时间；到时仍在执行的任务被取消，
                由Runtime为它们提交确定的取消终态。
        """

        if self._closed:
            return
        self._closed = True
        self._unsubscribe_deltas()
        self._signals.close()
        tasks = tuple(self._tasks.values())
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=grace_seconds)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    async def _command[Params: CommandParams, Result: ProtocolModel](
        self,
        client_instance_id: UUID,
        method: str,
        params: Params,
        operation: Callable[[], Awaitable[Result]],
        result_model: type[Result],
        *,
        after_result: Callable[[Result], None] | None = None,
    ) -> Result:
        """经幂等账本执行一条命令（见`execute_command`）。"""
        return await execute_command(
            self.runtime,
            self.requests,
            client_instance_id,
            method,
            params,
            operation,
            result_model,
            after_result=after_result,
        )

    async def create_thread(
        self, client_instance_id: UUID, params: ThreadCreateParams
    ) -> ThreadResult:
        """执行`thread/create`。

        Thread的身份由客户端身份与request_id派生，所以同一条命令无论重发多少次都得到同一个Thread。
        服务绑定了Workspace时，请求的Workspace解析后必须与它相同。

        Raises:
            AgentServiceError: `workspace_not_configured`——请求的Workspace不是本服务绑定的那个；
                其余见`execute_command`。
        """

        async def operation() -> ThreadResult:
            workspace = params.workspace
            if self.workspace is not None:
                try:
                    resolved = await asyncio.to_thread(_resolved_workspace, workspace)
                except (OSError, RuntimeError):
                    raise AgentServiceError(
                        "workspace_not_configured", "Thread Workspace不属于当前产品运行时"
                    ) from None
                # Path在Windows上按大小写不敏感规则比较；POSIX仍保持精确路径身份。
                if resolved != self.workspace:
                    raise AgentServiceError(
                        "workspace_not_configured", "Thread Workspace不属于当前产品运行时"
                    )
                workspace = str(resolved)
            identity = uuid5(
                client_instance_id,
                f"harnessix.protocol-thread/v1:{params.request_id}",
            )
            thread = await self.runtime.create_thread(workspace, thread_id=identity)
            return ThreadResult(thread=project_thread(thread))

        return await self._command(
            client_instance_id, "thread/create", params, operation, ThreadResult
        )

    async def get_thread(self, params: ThreadGetParams) -> ThreadResult:
        """执行`thread/get`：读取Thread快照。"""

        async def operation() -> ThreadResult:
            return ThreadResult(
                thread=project_thread(await self.store.get_thread(params.thread_id))
            )

        return await execute_query(self.runtime, params, operation)

    async def list_threads(self, params: ThreadListParams) -> ThreadListResult:
        """执行`thread/list`：游标是上一页最后一个Thread的身份。

        Raises:
            AgentServiceError: `invalid_cursor`——游标不是合法的Thread身份；其余见`execute_query`。
        """

        async def operation() -> ThreadListResult:
            after: UUID | None = None
            if params.cursor is not None:
                try:
                    after = UUID(params.cursor)
                except ValueError:
                    raise AgentServiceError("invalid_cursor", "Thread列表游标无效") from None
            selected, has_more = await self.store.list_thread_page(
                after=after, archived=params.archived, limit=params.limit
            )
            next_cursor = str(selected[-1].thread_id) if has_more else None
            return ThreadListResult(
                threads=tuple(project_thread(thread) for thread in selected),
                next_cursor=next_cursor,
            )

        return await execute_query(self.runtime, params, operation)

    async def resume_thread(self, params: ThreadResumeParams) -> ThreadResult:
        """执行`thread/resume`：返回Thread快照，并在后台继续它尚未结束的活动Turn。

        只有快照通过公开数据保护之后才调度后台任务。活动Turn处于已接受、执行工具中、等待审批或等待
        动作时才继续。

        Raises:
            AgentServiceError: `server_closing`——服务已关闭，不能再调度；其余见`execute_query`。
        """
        thread: Thread | None = None

        async def operation() -> ThreadResult:
            nonlocal thread
            thread = await self.runtime.resume_thread(params.thread_id)
            return ThreadResult(thread=project_thread(thread))

        def drive(_result: ThreadResult) -> None:
            # 原聚合决定恢复对象；完整公开DTO检查通过前不得调度后台Turn。
            assert thread is not None
            if thread.active_turn_id is not None:
                turn = next(item for item in thread.turns if item.turn_id == thread.active_turn_id)
                if turn.status in {
                    TurnStatus.ACCEPTED,
                    TurnStatus.EXECUTING_TOOLS,
                    TurnStatus.WAITING_APPROVAL,
                    TurnStatus.WAITING_ACTION,
                }:
                    if self._closed:
                        raise AgentServiceError("server_closing", "服务端正在关闭")
                    self._spawn(thread.thread_id, turn.turn_id)

        return await execute_query(self.runtime, params, operation, after_result=drive)

    async def fork_thread(self, client_instance_id: UUID, params: ThreadForkParams) -> ThreadResult:
        """执行`thread/fork`：以来源Thread的历史创建新Thread。"""

        async def operation() -> ThreadResult:
            thread = await self.runtime.fork_thread(
                params.source_thread_id,
                request_id=params.request_id,
                through_turn_id=params.through_turn_id,
            )
            return ThreadResult(thread=project_thread(thread))

        return await self._command(
            client_instance_id, "thread/fork", params, operation, ThreadResult
        )

    async def archive_thread(
        self, client_instance_id: UUID, params: ThreadArchiveParams
    ) -> ThreadResult:
        """执行`thread/archive`：把Thread标记为只读归档。"""

        async def operation() -> ThreadResult:
            thread = await self.runtime.archive_thread(params.thread_id, reason=params.reason)
            return ThreadResult(thread=project_thread(thread))

        return await self._command(
            client_instance_id, "thread/archive", params, operation, ThreadResult
        )

    async def start_turn(self, client_instance_id: UUID, params: TurnStartParams) -> TurnResult:
        """执行`turn/start`：持久接受用户输入后即返回，Turn的执行交给后台任务。"""

        async def operation() -> TurnResult:
            turn = await self.runtime.accept_turn(
                params.thread_id,
                params.prompt,
                request_id=params.request_id,
                budget=_budget(params.budget),
            )
            return TurnResult(turn=project_turn(turn))

        def drive(result: TurnResult) -> None:
            if result.turn.status == TurnStatus.ACCEPTED.value:
                self._spawn(params.thread_id, result.turn.turn_id)

        return await self._command(
            client_instance_id,
            "turn/start",
            params,
            operation,
            TurnResult,
            after_result=drive,
        )

    async def retry_turn(self, client_instance_id: UUID, params: TurnRetryParams) -> TurnResult:
        """执行`turn/retry`：持久接受重试Turn后即返回，执行交给后台任务。"""

        async def operation() -> TurnResult:
            turn = await self.runtime.accept_retry_turn(
                params.thread_id,
                params.source_turn_id,
                request_id=params.request_id,
                budget=_budget(params.budget),
            )
            return TurnResult(turn=project_turn(turn))

        def drive(result: TurnResult) -> None:
            if result.turn.status == TurnStatus.ACCEPTED.value:
                self._spawn(params.thread_id, result.turn.turn_id)

        return await self._command(
            client_instance_id,
            "turn/retry",
            params,
            operation,
            TurnResult,
            after_result=drive,
        )

    async def resume_turn(self, client_instance_id: UUID, params: TurnResumeParams) -> TurnResult:
        """执行`turn/resume`：在本次请求内继续执行Turn，到它结束或再次等待才返回。"""

        async def operation() -> TurnResult:
            return TurnResult(
                turn=project_turn(await self.runtime.resume_turn(params.thread_id, params.turn_id))
            )

        return await self._command(client_instance_id, "turn/resume", params, operation, TurnResult)

    async def cancel_turn(self, client_instance_id: UUID, params: TurnCancelParams) -> TurnResult:
        """执行`turn/cancel`：记录取消请求并通知正在执行的Turn。"""

        async def operation() -> TurnResult:
            return TurnResult(
                turn=project_turn(await self.runtime.cancel(params.thread_id, params.turn_id))
            )

        return await self._command(client_instance_id, "turn/cancel", params, operation, TurnResult)

    async def steer_turn(self, client_instance_id: UUID, params: TurnSteerParams) -> TurnResult:
        """执行`turn/steer`：把补充说明追加为当前Turn的用户消息。"""

        async def operation() -> TurnResult:
            turn = await self.runtime.steer_turn(
                params.thread_id,
                params.turn_id,
                params.text,
                request_id=params.request_id,
            )
            return TurnResult(turn=project_turn(turn))

        return await self._command(
            client_instance_id,
            "turn/steer",
            params,
            operation,
            TurnResult,
        )

    async def respond_approval(
        self, client_instance_id: UUID, params: ApprovalRespondParams
    ) -> TurnResult:
        """执行`approval/respond`：决定落盘后在后台继续执行Turn。

        客户端不能以系统身份作决定，审计中的系统批准只来自宿主（ADR 0113）。

        Raises:
            AgentServiceError: `invalid_params`——审批人使用了系统保留前缀；其余见`execute_command`。
        """
        if params.decision.actor.startswith(SYSTEM_APPROVAL_ACTOR_PREFIX):
            raise AgentServiceError("invalid_params", "审批人不能使用系统保留前缀")

        async def operation() -> TurnResult:
            decision = ApprovalDecision(
                outcome=ApprovalOutcome(params.decision.outcome),
                actor=params.decision.actor,
                reason=params.decision.reason,
            )
            turn = await self.runtime.reply_approval(
                params.thread_id,
                params.turn_id,
                params.approval_id,
                fingerprint=params.fingerprint,
                decision=decision,
            )
            return TurnResult(turn=project_turn(turn))

        def drive(result: TurnResult) -> None:
            if result.turn.status in {
                TurnStatus.EXECUTING_TOOLS.value,
                TurnStatus.WAITING_APPROVAL.value,
            }:
                self._spawn(params.thread_id, result.turn.turn_id)

        return await self._command(
            client_instance_id,
            "approval/respond",
            params,
            operation,
            TurnResult,
            after_result=drive,
        )

    async def respond_question(
        self, client_instance_id: UUID, params: QuestionRespondParams
    ) -> TurnResult:
        """执行`question/respond`：回答落盘后，Turn回到执行工具状态时在后台继续执行。"""

        async def operation() -> TurnResult:
            turn = await self.runtime.reply_question(
                params.thread_id,
                params.turn_id,
                params.question_id,
                answer=params.answer,
            )
            return TurnResult(turn=project_turn(turn))

        def drive(result: TurnResult) -> None:
            if result.turn.status == TurnStatus.EXECUTING_TOOLS.value:
                self._spawn(params.thread_id, result.turn.turn_id)

        return await self._command(
            client_instance_id,
            "question/respond",
            params,
            operation,
            TurnResult,
            after_result=drive,
        )

    async def replay_events(self, params: EventsReplayParams) -> EventsReplayResult:
        """执行`events/replay`：读取一页持久事件，不等待。"""
        return await execute_query(
            self.runtime, params, lambda: replay_snapshot(self.store, params)
        )

    async def read_artifact(self, params: ArtifactReadParams) -> ArtifactPageResult:
        """执行`artifact/read`：经Artifact读取端口读取一页。

        Raises:
            AgentServiceError: `artifact_not_enabled`——没有装配读取端口；其余见`execute_query`。
        """

        async def operation() -> ArtifactPageResult:
            if self.artifact_reader is None:
                raise AgentServiceError("artifact_not_enabled", "App Server未配置Artifact读取端口")
            return await self.artifact_reader.read(
                params.thread_id, params.artifact_id, offset=params.offset, limit=params.limit
            )

        return await execute_query(self.runtime, params, operation)

    def _take_deltas(
        self, thread_id: UUID, limit: int
    ) -> tuple[tuple[PublicItemDelta, ...], bool, bool]:
        """取走该Thread缓冲里最多`limit`条增量，并清除缺口标记。

        Returns:
            （取走的增量，缓冲里是否还有剩余，此前是否因溢出丢过增量）。
        """
        buffer = self._deltas.get(thread_id)
        selected: list[ItemDelta] = []
        if buffer is not None:
            while buffer and len(selected) < limit:
                selected.append(buffer.popleft())
            if not buffer:
                self._deltas.pop(thread_id, None)
        gap = thread_id in self._delta_gaps
        self._delta_gaps.discard(thread_id)
        return (
            tuple(PublicItemDelta.model_validate(delta.model_dump()) for delta in selected),
            bool(buffer),
            gap,
        )

    async def _next_snapshot(
        self, params: EventsNextParams, *, include_deltas: bool
    ) -> EventsNextResult | None:
        """`events/next`的一次快照；没有可返回的内容时为`None`。

        有新的持久事件时只返回事件，增量留在缓冲里等下一次取走；没有新事件且连接协商了增量时，
        返回缓冲的增量（或只报告缺口）。
        """
        replay = await replay_snapshot(
            self.store,
            EventsReplayParams(
                thread_id=params.thread_id,
                after_cursor=params.after_cursor,
                limit=params.limit,
            ),
        )
        if replay.scanned_through > params.after_cursor or replay.has_more:
            return EventsNextResult(replay=replay)
        if not include_deltas:
            return None
        deltas, has_more, gap = self._take_deltas(params.thread_id, params.limit)
        if deltas or gap:
            return EventsNextResult(
                replay=replay,
                deltas=deltas,
                live_has_more=has_more,
                live_gap=gap,
            )
        return None

    async def next_events(
        self,
        params: EventsNextParams,
        *,
        include_deltas: bool = True,
        previews: PreviewStreams = NO_PREVIEWS,
    ) -> EventsNextResult:
        """执行`events/next`：长轮询持久事件与实时增量。

        增量只供显示、可以丢失；取走即从缓冲里移除。结果在返回前统一过公开数据保护。

        Args:
            params: 查询参数。
            include_deltas: 连接是否协商了实时增量；没有协商时只返回持久事件。
            previews: 连接声明的预览流；没有声明的预览增量在返回前去掉。

        Raises:
            AgentServiceError: `invalid_params`——开关参数的类型不对；其余见`execute_query`。
        """
        if type(include_deltas) is not bool or type(previews) is not PreviewStreams:
            raise AgentServiceError("invalid_params", "协议参数无效")

        async def operation() -> EventsNextResult:
            page = await poll_events(
                params,
                signal=self._signals.setdefault(params.thread_id, asyncio.Event()),
                snapshot=lambda: self._next_snapshot(params, include_deltas=include_deltas),
                replay=lambda: replay_snapshot(
                    self.store,
                    EventsReplayParams(
                        thread_id=params.thread_id,
                        after_cursor=params.after_cursor,
                        limit=params.limit,
                    ),
                ),
                closed=lambda: self._closed,
            )
            return previews.visible(page)

        return await execute_query(self.runtime, params, operation)
