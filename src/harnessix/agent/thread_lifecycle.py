"""Thread的生命周期操作：创建、重新附着、归档（`ThreadLifecycle`）与Fork（`ThreadForker`）。

这些操作承担`AgentRuntime.create_thread`、`resume_thread`、`archive_thread`与`fork_thread`四个公共
入口。它们只读写Thread级事实（`ThreadCreated`、`ThreadArchived`、`ThreadForked`），不接纳、不驱动
任何Turn。

并发：归档、重新附着与Fork在对应Thread的Runtime锁内读取与提交，与同一Thread的Turn命令串行；创建
不取锁，由Session的期望序号 0 保证同一ID只成功一次。锁不可重入，调用方不得已持有该Thread的锁。

本模块不负责：Turn的接纳与执行（`turn_admission`、`turn_running`）、启动恢复（`turn_recovery`）、
Fork快照的冻结规则（`thread.lifecycle.prepare_fork_snapshot`）。
"""

from __future__ import annotations

from uuid import UUID, uuid5

from harnessix.agent.compaction_runner import CompactionCoordinator
from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.public_boundary import PublicBoundary
from harnessix.agent.runtime_state import RuntimeState
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.ids import new_id
from harnessix.thread.lifecycle import prepare_fork_snapshot
from harnessix.thread.models import (
    EventDraft,
    Thread,
    ThreadArchived,
    ThreadCreated,
    ThreadForked,
    ThreadForkSnapshotV2,
)


def _require_same_fork(existing: Thread, source: Thread, snapshot: ThreadForkSnapshotV2) -> None:
    """核对已存在的子Thread来自同一来源历史：Workspace相同，冻结的快照也相同。

    Args:
        existing: 同一Fork请求先前创建的子Thread。
        source: 本次在来源Thread锁内读取的来源Thread。
        snapshot: 本次重新冻结的快照。

    Raises:
        KernelError: `event_conflict`，同一Fork请求已经绑定了另一段来源历史。
    """
    if existing.workspace != source.workspace or existing.fork_snapshot != snapshot:
        raise KernelError("event_conflict", "Fork请求已绑定其他来源历史")


class ThreadLifecycle:
    """创建、重新附着与归档Thread。

    生命周期：`assemble_runtime`创建一个实例，随Runtime存续。
    所有权：本类没有状态；全部事实经Session端口读写。
    并发：见模块文档；三个方法可以对不同Thread并发调用。
    """

    def __init__(
        self, services: KernelServices, state: RuntimeState, boundary: PublicBoundary
    ) -> None:
        """记下共用依赖、调度状态与入站保护。

        Args:
            services: Runtime的共用依赖；本类用到其中的Session与遥测。
            state: Runtime的调度状态；本类用它核对Runtime已经打开并取得Thread锁。
            boundary: 公共边界的保护检查；写入之前检查`workspace`与归档原因。
        """
        self._services = services
        self._state = state
        self._boundary = boundary

    async def create(self, workspace: str, *, thread_id: UUID | None = None) -> Thread:
        """创建一个绑定`workspace`的新Thread；指定的`thread_id`已存在且Workspace相同时原样返回。

        流程：
        1. 对`workspace`做入站保护检查。
        2. 给出`thread_id`时先读取：已存在且Workspace相同则返回它（幂等）；Workspace不同则以
           `thread_create_conflict`拒绝；不存在（`thread_not_found`）时继续创建；其他读取错误
           原样抛出。
        3. 以期望序号 0 追加`ThreadCreated`；并发创建了同一ID时由Session的CAS拒绝。

        本方法不取Thread锁：新Thread的创建由Session的期望序号保证只成功一次。

        Args:
            workspace: 见`AgentRuntime.create_thread`的同名参数。
            thread_id: 见`AgentRuntime.create_thread`的同名参数。

        Returns:
            见`AgentRuntime.create_thread`。

        Raises:
            KernelError: 见`AgentRuntime.create_thread`。
        """
        self._state.ensure_open()
        await self._boundary.validate_input({"workspace": workspace})
        identity = thread_id or new_id()
        if thread_id is not None:
            try:
                existing = await self._services.store.get_thread(identity)
            except KernelError as error:
                if error.code != "thread_not_found":
                    raise
            else:
                if existing.workspace != workspace:
                    raise KernelError("thread_create_conflict", "Thread身份已绑定其他Workspace")
                return existing
        return await self._services.store.append(
            identity,
            [EventDraft(payload=ThreadCreated(workspace=workspace))],
            expected_sequence=0,
        )

    async def resume(self, thread_id: UUID) -> Thread:
        """重新附着到已持久化Thread；恢复动作只发生在Runtime打开阶段。

        在Thread锁内读取投影，使返回值不会是某个状态命令提交到一半时的快照。本方法不写入事件，
        也不推进任何Turn；结果以`resume`遥测计数（`completed`或`rejected`）。

        Args:
            thread_id: 见`AgentRuntime.resume_thread`的同名参数。

        Returns:
            见`AgentRuntime.resume_thread`。

        Raises:
            KernelError: 见`AgentRuntime.resume_thread`。
        """
        self._state.ensure_open()
        try:
            async with self._state.lock(thread_id):
                thread = await self._services.store.get_thread(thread_id)
                if thread.archive is not None:
                    raise KernelError("thread_archived", "归档Thread不能恢复")
                resumed = thread.model_copy(deep=True)
                self._services.telemetry.thread_lifecycle("resume", "completed")
                return resumed
        except KernelError:
            self._services.telemetry.thread_lifecycle("resume", "rejected")
            raise

    async def archive(self, thread_id: UUID, *, reason: str | None = None) -> Thread:
        """将无活跃Turn的Thread原子标记为只读归档；重复请求返回已有状态。

        流程：
        1. 对`reason`做入站保护检查。
        2. 在Thread锁内读取：已经归档时，原因相同则返回已有状态（遥测`idempotent`），原因不同
           则以`thread_archive_conflict`拒绝；有活跃Turn时以`thread_busy`拒绝。
        3. 以CAS追加`ThreadArchived`。归档之后不能再接受新Turn、恢复或作为Fork来源。

        任一步抛出`KernelError`时上报`archive rejected`遥测，不写入事件。

        Args:
            thread_id: 见`AgentRuntime.archive_thread`的同名参数。
            reason: 见`AgentRuntime.archive_thread`的同名参数。

        Returns:
            见`AgentRuntime.archive_thread`。

        Raises:
            KernelError: 见`AgentRuntime.archive_thread`。
        """
        self._state.ensure_open()
        await self._boundary.validate_input({"reason": reason})
        try:
            async with self._state.lock(thread_id):
                thread = await self._services.store.get_thread(thread_id)
                if thread.archive is not None:
                    if reason != thread.archive.reason:
                        raise KernelError("thread_archive_conflict", "Thread已使用其他原因归档")
                    archived = thread.model_copy(deep=True)
                    self._services.telemetry.thread_lifecycle("archive", "idempotent")
                    return archived
                if thread.active_turn_id is not None:
                    raise KernelError("thread_busy", "活跃Turn结束前不能归档Thread")
                archived = await self._services.store.append(
                    thread_id,
                    [EventDraft(payload=ThreadArchived(reason=reason))],
                    expected_sequence=thread.sequence,
                )
                self._services.telemetry.thread_lifecycle("archive", "completed")
                return archived
        except KernelError:
            self._services.telemetry.thread_lifecycle("archive", "rejected")
            raise


class ThreadForker:
    """在终结Turn边界把来源Thread的模型历史冻结为一个独立的子Thread。

    生命周期：`assemble_runtime`创建一个实例，随Runtime存续。
    所有权：本类没有状态；子Thread的ID与事件ID都由来源Thread与`request_id`派生。
    并发：Fork在来源Thread的Runtime锁内完成；同一请求的并发Fork由Session以来源序号CAS拒绝其一。
    """

    def __init__(
        self,
        services: KernelServices,
        state: RuntimeState,
        boundary: PublicBoundary,
        compaction: CompactionCoordinator,
    ) -> None:
        """记下共用依赖、调度状态、边界保护与压缩协调者。

        Args:
            services: Runtime的共用依赖；本类用到其中的Session、工具结果视图策略与遥测。
            state: Runtime的调度状态；本类用它核对Runtime已经打开并取得来源Thread的锁。
            boundary: 公共边界的保护检查；检查`request_id`与将要公开的`ThreadForked`。
            compaction: 压缩协调者；本类只用它核对冻结的模型历史引用的Artifact。
        """
        self._services = services
        self._state = state
        self._boundary = boundary
        self._compaction = compaction

    async def fork(
        self,
        source_thread_id: UUID,
        *,
        request_id: str,
        through_turn_id: UUID | None = None,
    ) -> Thread:
        """在终结Turn边界冻结只读模型历史，并以来源CAS创建独立Thread。

        步骤：
        1. 核对`request_id`长度为 1 至 256 个字符并做入站保护检查；子Thread的ID由来源Thread与
           `request_id`派生，同一请求总是得到同一个子Thread。
        2. 在来源Thread的锁内：读取来源与已存在的子Thread（`_load_existing_fork`）；冻结截至
           `through_turn_id`的模型历史（`prepare_fork_snapshot`），并核对历史引用的Artifact。
        3. 子Thread已存在时，核对它来自同一来源历史（`_require_same_fork`）并原样返回；否则对
           `ThreadForked`做公开输出检查，以来源序号CAS创建子Thread。

        任一步抛出`KernelError`时上报`fork rejected`遥测，不创建子Thread。

        Args:
            source_thread_id: 见`AgentRuntime.fork_thread`的同名参数。
            request_id: 见`AgentRuntime.fork_thread`的同名参数。
            through_turn_id: 见`AgentRuntime.fork_thread`的同名参数。

        Returns:
            见`AgentRuntime.fork_thread`。

        Raises:
            KernelError: 见`AgentRuntime.fork_thread`。
        """
        self._state.ensure_open()
        try:
            # 第 1 步：校验请求身份，并派生确定的子Thread ID（身份命名空间固定为v1）。
            if not request_id or len(request_id) > 256:
                raise KernelError("thread_fork_invalid", "Fork request_id长度必须为1到256")
            await self._boundary.validate_input({"request_id": request_id})
            destination_thread_id = uuid5(
                source_thread_id, f"harnessix.thread-fork/v1:{request_id}"
            )
            # 第 2 步：持有来源Thread的锁，冻结期间来源不会被本Runtime的其他命令改变。
            async with self._state.lock(source_thread_id):
                source = await self._services.store.get_thread(source_thread_id)
                existing = await self._load_existing_fork(destination_thread_id)
                prepared = prepare_fork_snapshot(
                    source,
                    request_id=request_id,
                    through_turn_id=through_turn_id,
                    policy=self._services.tool_result_view_policy,
                )
                if prepared.model_history is not None:
                    await self._compaction.verify_history_artifacts(
                        source, prepared.model_history, CancelToken()
                    )
                # 事件ID由子Thread派生、时间取来源的`updated_at`，同一请求重复构造得到相同的事件，
                # Session据此把重复的Fork当作幂等。
                draft = EventDraft(
                    event_id=uuid5(destination_thread_id, "harnessix.thread-fork-event/v1"),
                    occurred_at=source.updated_at,
                    payload=ThreadForked(workspace=source.workspace, snapshot=prepared.snapshot),
                )
                # 第 3 步：已有子Thread时只核对来源一致；否则检查公开输出后以来源序号CAS创建。
                if existing is not None:
                    _require_same_fork(existing, source, prepared.snapshot)
                    self._services.telemetry.thread_lifecycle(
                        "fork", "completed", inherited_items=len(prepared.snapshot.items)
                    )
                    return existing
                await self._boundary.validate_output(draft.payload.model_dump(mode="json"))
                forked = await self._services.store.fork(
                    source_thread_id,
                    destination_thread_id,
                    draft,
                    expected_source_sequence=source.sequence,
                )
                self._services.telemetry.thread_lifecycle(
                    "fork",
                    "completed",
                    inherited_items=len(prepared.snapshot.items),
                )
                return forked
        except KernelError:
            self._services.telemetry.thread_lifecycle("fork", "rejected")
            raise

    async def _load_existing_fork(self, destination_thread_id: UUID) -> Thread | None:
        """读取同一Fork请求先前创建的子Thread；还没有创建时返回None。

        子Thread的ID沿用v1的身份命名空间，升级之后同一请求也不会生成第二个子Thread。

        Args:
            destination_thread_id: 由来源Thread与`request_id`派生的子Thread ID。

        Returns:
            已存在的子Thread；该ID上还没有Thread时为None。

        Raises:
            KernelError: `thread_fork_conflict`，该ID上已有一个不是Fork的Thread；读取失败时
                原样抛出。
        """
        try:
            existing = await self._services.store.get_thread(destination_thread_id)
        except KernelError as error:
            if error.code != "thread_not_found":
                raise
            return None
        if existing.fork_snapshot is None:
            raise KernelError("thread_fork_conflict", "目标Thread不是该请求的Fork")
        return existing
