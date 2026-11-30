"""把Trusted Action跨账本编排接入Agent Runtime。

`TrustedActionSessionRuntime`把`trusted_action_session`里的单步操作包装成对象方法；模块级函数
接受可能为 None 的协调器（产品组合没有提供 Gateway 时为 None），让内核调用方不必各自判空。
没有协调器时：查询类函数返回空值或 False；必须由协调器完成的操作抛出`trusted_action_not_enabled`。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

from harnessix.agent.ports import TrustedActionGateway
from harnessix.agent.trusted_action_session import (
    FaultInjector,
    LockFactory,
    PendingCallExecutor,
    ToolContractValidator,
    _sync_action_decision_in_owned_thread,
    build_session_state,
    execute_action,
    prepare_action,
    record_action_decision,
    recover_action,
    resume_action_execution,
    sync_action_decision,
)
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ApprovalDecision, ToolDescriptor
from harnessix.session.ports import SessionStore
from harnessix.thread.models import (
    ApprovalContent,
    Thread,
    ToolCallContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
)

# 按（Thread ID，Turn ID，取消令牌）继续驱动一个 Turn（`AgentRuntime._continue`），
# 返回驱动后的 Turn。
type TurnContinuation = Callable[[UUID, UUID, CancelToken], Awaitable[Turn | None]]


class TrustedActionSessionRuntime:
    """保持Router先行决策、Session CAS提交及恢复只核对的不变量。

    生命周期：`AgentRuntime.__init__`经`build_trusted_action_runtime`创建（仅当产品组合提供
    Gateway），随 Runtime 存续；Runtime 关闭时调用`close`。
    使用者：`ToolCatalog`（工具归属）、`ToolCallExecutor`（准备与执行）、`AgentRuntime`（记录决定、
    同步决定、启动恢复）与`runtime_recovery`（终结时核对）。
    并发：本对象只持有构造时冻结的会话状态，没有可变成员；各方法的锁要求见方法说明。
    """

    def __init__(
        self,
        gateway: TrustedActionGateway,
        store: SessionStore,
        lock: LockFactory,
        validate_tool_contract: ToolContractValidator,
        fault: FaultInjector,
    ) -> None:
        """读取 Gateway 的工具目录，冻结跨账本操作需要的依赖。

        Args:
            gateway: 产品组合提供的 Trusted Action Gateway。
            store: Session 端口。
            lock: Thread 锁工厂（`AgentRuntime._lock`）。
            validate_tool_contract: 工具契约核对函数，绑定`AgentRuntime`的注册表。
            fault: 故障注入函数；生产环境是空函数。
        """
        self._state = build_session_state(gateway, store, lock, validate_tool_contract, fault)

    def definitions(self) -> tuple[ToolDescriptor, ...]:
        """返回构造时从 Gateway 读取的工具契约的深拷贝，调用方可以自由修改副本。

        Returns:
            Gateway 名下的全部工具契约，顺序与 Gateway 给出的相同。
        """
        return tuple(item.model_copy(deep=True) for item in self._state.definitions)

    def owns(self, call: ToolCallContent) -> bool:
        """判断一个调用是否归 Gateway 所有。

        Args:
            call: 已持久化的工具调用。

        Returns:
            调用的工具名在 Gateway 目录里时为 True。
        """
        return call.tool in self._state.tool_names

    def owns_name(self, tool: str) -> bool:
        """判断一个工具名是否归 Gateway 所有。

        Args:
            tool: 工具名。

        Returns:
            工具名在 Gateway 目录里时为 True。
        """
        return tool in self._state.tool_names

    def handles(self, content: object) -> bool:
        """判断一个审批内容是否是 Trusted Action 审批请求。

        Args:
            content: 审批 Item 的内容。

        Returns:
            `content`是`TrustedActionApprovalRequestContent`时为 True。
        """
        return isinstance(content, TrustedActionApprovalRequestContent)

    async def prepare(
        self, thread: Thread, turn: Turn, call: ToolCallContent, token: CancelToken
    ) -> TrustedActionApprovalRequestContent | ToolResultContent:
        """请 Gateway 为调用生成审批请求或直接结果，见`trusted_action_session.prepare_action`。

        Args:
            thread: 最新的 Thread。
            turn: 调用所在的 Turn。
            call: 归 Gateway 所有的持久调用。
            token: 本 Turn 的取消令牌。

        Returns:
            需要审批时的审批请求内容；否则是代替执行的 Tool Result。

        Raises:
            KernelError: Gateway 的错误码不在可转换为失败结果的集合里时原样抛出。
        """
        return await prepare_action(self._state, thread, turn, call, token)

    async def sync_decision(self, thread_id: UUID, turn_id: UUID) -> Turn | None:
        """在自己获取的 Thread 锁内，把 Router 已有、Session 尚缺的审批决定补进 Session。

        调用方不得已持有该 Thread 的锁。算法见`trusted_action_session._sync_action_decision`。

        Args:
            thread_id: 要同步的 Thread。
            turn_id: 要同步的 Turn。

        Returns:
            None 表示没有待同步的 Trusted Action 审批；读取到的 Turn 表示 Router 尚无决定；
            新 Turn 表示已补写决定。

        Raises:
            KernelError: 工具契约已变化、Session 追加失败，或 Gateway 抛出的错误。
        """
        return await sync_action_decision(self._state, thread_id, turn_id)

    async def _sync_decision_in_owned_thread(self, thread_id: UUID, turn_id: UUID) -> Turn | None:
        """仅供已持原 Thread 锁的宿主同步决定，不接入默认 dispatch。

        Args:
            thread_id: 要同步的 Thread；当前 Task 必须正持有它的`RuntimeThreadLock`。
            turn_id: 要同步的 Turn。

        Returns:
            与`sync_decision`相同。

        Raises:
            KernelError: `runtime_thread_lock_unowned`，当前 Task 没有持有原锁，或在任一账本边界
                发现锁、持锁 Task 或持锁代际已变化；以及`sync_decision`的其他错误。
        """

        return await _sync_action_decision_in_owned_thread(self._state, thread_id, turn_id)

    async def record_decision(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        item_id: UUID,
        content: TrustedActionApprovalRequestContent,
        decision: ApprovalDecision,
    ) -> Turn:
        """让 Router 先持久化决定，再以原决定时间 CAS 追加到 Session。

        调用方（`AgentRuntime._reply_approval`）必须已持有该 Thread 的锁。流程与故障注入点见
        `trusted_action_session.record_action_decision`。

        Args:
            thread: 锁内读取的 Thread。
            turn: 审批所在的 Turn。
            call: 审批对应的待执行调用。
            item_id: 审批请求 Item 的 ID。
            content: 审批请求 Item 当前的内容。
            decision: 用户或宿主应答器给出的决定。

        Returns:
            追加决定事件之后的 Turn。

        Raises:
            KernelError: Gateway 拒绝决定，或 Session 追加失败。
        """
        return await record_action_decision(
            self._state, thread, turn, call, item_id, content, decision
        )

    async def execute(
        self,
        thread_id: UUID,
        turn_id: UUID,
        call: ToolCallContent,
        token: CancelToken,
    ) -> ToolResultContent:
        """按 Session 里已持久化的决定执行或核对调用；不写 Session。

        Args:
            thread_id: 调用所在的 Thread。
            turn_id: 调用所在的 Turn。
            call: 归 Gateway 所有、契约已核对的待执行调用。
            token: 本 Turn 的取消令牌。

        Returns:
            Gateway 给出的有界 Tool Result。

        Raises:
            KernelError: `approval_mismatch`（没有 Trusted Action 审批）、`approval_missing`
                （审批尚未决定），或 Gateway 抛出的错误。
        """
        return await execute_action(self._state, thread_id, turn_id, call, token)

    async def recover(
        self, thread: Thread, turn: Turn, call: ToolCallContent
    ) -> ToolResultContent | None:
        """为一个未结算的调用只观察或对账出结果，不启动执行；核对失败记为`unknown`。

        Args:
            thread: 当前 Thread。
            turn: 调用所在的 Turn。
            call: 需要补结果的调用。

        Returns:
            Gateway 给出的结果；None 表示只读调用从未规划；核对失败时为`unknown`结果。
        """
        return await recover_action(self._state, thread, turn, call)

    async def resume_recovery(
        self,
        thread: Thread,
        turn: Turn,
        calls: list[ToolCallContent],
        execute_calls: PendingCallExecutor,
    ) -> Turn | None:
        """重启恢复时，第一个待执行调用归 Gateway 所有就续跑本步的待执行调用。

        Args:
            thread: 恢复时读取的 Thread。
            turn: 待恢复的 Turn。
            calls: `turn`的待执行调用，按持久顺序排列。
            execute_calls: 执行待执行调用的函数（`ToolCallExecutor.execute_calls`）。

        Returns:
            不满足续跑条件时为 None；续跑停在等待边界时为该 Turn；否则为重新读取的最新 Turn。

        Raises:
            KernelError: `execute_calls`抛出的错误。
        """
        return await resume_action_execution(self._state, thread, turn, calls, execute_calls)

    def close(self) -> None:
        """调用 Gateway 的`close`；产品实现只关闭能力视图，底层 Router 与存储由产品组合关闭。"""
        self._state.gateway.close()


def build_trusted_action_runtime(
    gateway: TrustedActionGateway | None,
    store: SessionStore,
    lock: LockFactory,
    validate_tool_contract: ToolContractValidator,
    fault: FaultInjector,
) -> TrustedActionSessionRuntime | None:
    """仅在产品组合提供Gateway时创建Session协调器。

    Args:
        gateway: 产品组合提供的 Gateway；None 表示没有配置 Trusted Action。
        store: Session 端口。
        lock: Thread 锁工厂。
        validate_tool_contract: 工具契约核对函数。
        fault: 故障注入函数。

    Returns:
        `gateway`不为 None 时返回新协调器；否则返回 None。
    """

    if gateway is None:
        return None
    return TrustedActionSessionRuntime(gateway, store, lock, validate_tool_contract, fault)


def action_definitions(
    runtime: TrustedActionSessionRuntime | None,
) -> tuple[ToolDescriptor, ...]:
    """返回协调器名下的工具契约，供`AgentRuntime.__init__`一并注册。

    Args:
        runtime: Trusted Action 协调器；None 表示没有配置。

    Returns:
        工具契约的深拷贝；没有协调器时为空元组。
    """
    return runtime.definitions() if runtime is not None else ()


def action_owned(runtime: TrustedActionSessionRuntime | None, call: ToolCallContent) -> bool:
    """判断调用是否归 Trusted Action 协调器所有。

    Args:
        runtime: Trusted Action 协调器；None 表示没有配置。
        call: 已持久化的工具调用。

    Returns:
        有协调器且调用的工具名在它的目录里时为 True；没有协调器时为 False。
    """
    return runtime is not None and runtime.owns(call)


def action_name_owned(runtime: TrustedActionSessionRuntime | None, tool: str) -> bool:
    """判断工具名是否归 Trusted Action 协调器所有；`ToolCatalog`据此决定写入类工具能否向模型广告。

    Args:
        runtime: Trusted Action 协调器；None 表示没有配置。
        tool: 工具名。

    Returns:
        有协调器且工具名在它的目录里时为 True；没有协调器时为 False。
    """
    return runtime is not None and runtime.owns_name(tool)


def close_trusted_actions(runtime: TrustedActionSessionRuntime | None) -> None:
    """Runtime 关闭时关闭协调器；没有协调器时什么也不做。

    Args:
        runtime: Trusted Action 协调器；None 表示没有配置。
    """
    if runtime is not None:
        runtime.close()


async def sync_trusted_action(
    runtime: TrustedActionSessionRuntime | None, thread_id: UUID, turn_id: UUID
) -> Turn | None:
    """有协调器时同步 Router 已有、Session 尚缺的审批决定（见`sync_decision`）。

    调用方不得已持有该 Thread 的锁。

    Args:
        runtime: Trusted Action 协调器；None 表示没有配置。
        thread_id: 要同步的 Thread。
        turn_id: 要同步的 Turn。

    Returns:
        没有协调器，或没有待同步的 Trusted Action 审批时为 None；否则为同步后的 Turn（Router
        尚无决定时是读取到的 Turn）。

    Raises:
        KernelError: 见`TrustedActionSessionRuntime.sync_decision`。
    """
    return await runtime.sync_decision(thread_id, turn_id) if runtime is not None else None


async def synchronize_waiting_action(
    runtime: TrustedActionSessionRuntime | None, thread: Thread, turn: Turn
) -> Turn:
    """启动恢复停在`waiting_approval`的 Turn 前，先把 Router 已有的决定同步进 Session。

    Args:
        runtime: Trusted Action 协调器；None 表示没有配置。
        thread: 恢复时读取的 Thread。
        turn: 停在`waiting_approval`的 Turn。

    Returns:
        同步给出 Turn 时返回它（从 Session 重新读取）；没有可同步的内容时返回传入的`turn`。

    Raises:
        KernelError: 见`TrustedActionSessionRuntime.sync_decision`。
    """
    projected = await sync_trusted_action(runtime, thread.thread_id, turn.turn_id)
    return projected or turn


async def resume_after_approval(
    runtime: TrustedActionSessionRuntime | None,
    thread_id: UUID,
    turn_id: UUID,
    token: CancelToken,
    continue_turn: TurnContinuation,
) -> Turn:
    """优先修复Router投影，再继续普通执行流。

    流程：
    1. 先同步 Router 决定（`sync_trusted_action`）；同步给出 Turn 时直接返回它，本次不继续驱动。
       这包括 Router 尚无决定（Turn 仍等待审批）与刚补写决定两种情况；补写后的 Turn 由下一次
       续跑消费决定；
    2. 没有可同步的内容时，调用`continue_turn`继续驱动 Turn。

    调用方不得已持有该 Thread 的锁。

    Args:
        runtime: Trusted Action 协调器；None 表示没有配置，此时直接进入第 2 步。
        thread_id: 要续跑的 Thread。
        turn_id: 要续跑的 Turn。
        token: 本次续跑的取消令牌。
        continue_turn: 继续驱动 Turn 的函数（`AgentRuntime._continue`）；本函数断言它返回的
            不是 None。

    Returns:
        同步给出的 Turn，或`continue_turn`返回的 Turn。

    Raises:
        KernelError: 同步失败，或`continue_turn`抛出的错误。
        TurnCancelled: 续跑期间 Turn 被取消。
    """

    synchronized = await sync_trusted_action(runtime, thread_id, turn_id)
    if synchronized is not None:
        return synchronized
    continued = await continue_turn(thread_id, turn_id, token)
    assert continued is not None
    return continued


async def resume_trusted_action(
    runtime: TrustedActionSessionRuntime | None,
    thread: Thread,
    turn: Turn,
    calls: list[ToolCallContent],
    execute_calls: PendingCallExecutor,
) -> Turn | None:
    """启动恢复时，有协调器就让它续跑归 Gateway 所有的执行边界（见`resume_recovery`）。

    Args:
        runtime: Trusted Action 协调器；None 表示没有配置。
        thread: 恢复时读取的 Thread。
        turn: 待恢复的 Turn。
        calls: `turn`的待执行调用，按持久顺序排列。
        execute_calls: 执行待执行调用的函数。

    Returns:
        没有协调器或不满足续跑条件时为 None；否则为续跑后的 Turn。

    Raises:
        KernelError: `execute_calls`抛出的错误。
    """
    if runtime is None:
        return None
    return await runtime.resume_recovery(thread, turn, calls, execute_calls)


def ensure_trusted_action_runtime(
    runtime: TrustedActionSessionRuntime | None, content: object
) -> None:
    """拒绝在没有协调器的 Runtime 里处理持久化的 Trusted Action 审批。

    Args:
        runtime: Trusted Action 协调器；None 表示没有配置。
        content: 审批 Item 的内容。

    Raises:
        KernelError: `trusted_action_not_enabled`，`content`是 Trusted Action 审批请求而`runtime`
            为 None（例如会话由配置了 Gateway 的宿主创建，现在的宿主没有配置）。
    """
    if isinstance(content, TrustedActionApprovalRequestContent) and runtime is None:
        raise KernelError("trusted_action_not_enabled", "持久Trusted Action审批缺少原Gateway")


async def record_trusted_action_decision(
    runtime: TrustedActionSessionRuntime | None,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    item_id: UUID,
    content: ApprovalContent,
    decision: ApprovalDecision,
) -> Turn | None:
    """审批是 Trusted Action 审批时交给协调器记录决定；其他审批返回 None 由调用方处理。

    调用方（`AgentRuntime._reply_approval`）必须已持有该 Thread 的锁。

    Args:
        runtime: Trusted Action 协调器；None 表示没有配置。
        thread: 锁内读取的 Thread。
        turn: 审批所在的 Turn。
        call: 审批对应的待执行调用，契约已核对。
        item_id: 审批请求 Item 的 ID。
        content: 审批请求 Item 当前的内容。
        decision: 用户或宿主应答器给出的决定。

    Returns:
        `content`不是 Trusted Action 审批时为 None；否则为记录决定之后的 Turn。

    Raises:
        KernelError: `trusted_action_not_enabled`，是 Trusted Action 审批但没有协调器；Gateway
            拒绝决定或 Session 追加失败。
    """
    if not isinstance(content, TrustedActionApprovalRequestContent):
        return None
    ensure_trusted_action_runtime(runtime, content)
    assert runtime is not None
    return await runtime.record_decision(thread, turn, call, item_id, content, decision)


async def prepare_trusted_action(
    runtime: TrustedActionSessionRuntime | None,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    token: CancelToken,
) -> tuple[ToolResultContent | None, TrustedActionApprovalRequestContent | None]:
    """让协调器准备调用，并把结果拆成（代替执行的结果，审批请求）二元组，两项恰有一项不为 None。

    Args:
        runtime: Trusted Action 协调器；None 时抛错。
        thread: 最新的 Thread。
        turn: 调用所在的 Turn。
        call: 归 Gateway 所有的持久调用。
        token: 本 Turn 的取消令牌。

    Returns:
        Gateway 直接给出结果（或准备失败被转换为失败结果）时为`(结果, None)`；需要审批时为
        `(None, 审批请求)`。

    Raises:
        KernelError: `trusted_action_not_enabled`，没有协调器；Gateway 抛出的不可转换错误。
    """
    if runtime is None:
        raise KernelError("trusted_action_not_enabled", "Trusted Action Gateway不可用")
    prepared = await runtime.prepare(thread, turn, call, token)
    if isinstance(prepared, ToolResultContent):
        return prepared, None
    return None, prepared


async def execute_trusted_action(
    runtime: TrustedActionSessionRuntime | None,
    thread_id: UUID,
    turn_id: UUID,
    call: ToolCallContent,
    token: CancelToken,
) -> ToolResultContent:
    """让协调器按 Session 里已持久化的决定执行调用。

    Args:
        runtime: Trusted Action 协调器；None 时抛错。
        thread_id: 调用所在的 Thread。
        turn_id: 调用所在的 Turn。
        call: 归 Gateway 所有、契约已核对的待执行调用。
        token: 本 Turn 的取消令牌。

    Returns:
        Gateway 给出的有界 Tool Result。

    Raises:
        KernelError: `trusted_action_not_enabled`，没有协调器；以及
            `TrustedActionSessionRuntime.execute`的错误。
    """
    if runtime is None:
        raise KernelError("trusted_action_not_enabled", "Trusted Action Gateway不可用")
    return await runtime.execute(thread_id, turn_id, call, token)


async def recover_trusted_action(
    runtime: TrustedActionSessionRuntime | None,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
) -> ToolResultContent | None:
    """让协调器为一个未结算的调用只观察或对账出结果。

    Args:
        runtime: Trusted Action 协调器；None 时抛错。
        thread: 当前 Thread。
        turn: 调用所在的 Turn。
        call: 需要补结果的调用。

    Returns:
        见`TrustedActionSessionRuntime.recover`。

    Raises:
        KernelError: `trusted_action_not_enabled`，没有协调器。
    """
    if runtime is None:
        raise KernelError("trusted_action_not_enabled", "Trusted Action Gateway不可用")
    return await runtime.recover(thread, turn, call)
