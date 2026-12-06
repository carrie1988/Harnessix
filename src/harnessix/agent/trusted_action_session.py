"""Trusted Action Gateway与Agent Session双账本的一致性操作。

两本账：Router（经`TrustedActionGateway`访问）是批准与执行的权威，先提交；Session随后以CAS
追加同一投影。本模块提供准备、记录决定、同步决定、执行、恢复与续跑的单步操作，由
`trusted_action_runtime.TrustedActionSessionRuntime`对外包装。规则见`docs/modules/agent.md`
第 24 节。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from harnessix.agent.ports import TrustedActionGateway
from harnessix.agent.runtime_thread_lock import RuntimeThreadLock
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import AgentFailure, KernelError
from harnessix.domain.models import ApprovalDecision, ToolDescriptor
from harnessix.session.ports import SessionStore
from harnessix.thread.approvals import approval_for
from harnessix.thread.models import (
    EventDraft,
    ItemFinished,
    ItemStatus,
    Thread,
    ToolCallContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    TrustedActionEffect,
    Turn,
    TurnStatus,
)
from harnessix.thread.reducer_support import get_turn, pending_calls

# 按 Thread ID 取得该 Thread 的 Runtime 锁；同一 Thread 总是返回同一把锁（`RuntimeState.lock`）。
type LockFactory = Callable[[UUID], asyncio.Lock]
# 核对持久调用登记时的工具契约仍与当前注册一致，不一致时抛出`tool_contract_changed`。
type ToolContractValidator = Callable[[ToolCallContent], None]
# 故障注入点：测试在指定点名抛出异常或终止进程，生产环境是空函数。
type FaultInjector = Callable[[str], None]
# 按（Thread ID，Turn ID，取消令牌）执行该 Turn 的待执行调用（`ToolCallExecutor.execute_calls`）；
# Turn 停在等待边界时返回该 Turn，全部调用都有结果时返回 None。
type PendingCallExecutor = Callable[[UUID, UUID, CancelToken], Awaitable[Turn | None]]

# Gateway 准备调用时抛出、可以转成失败 Tool Result 交给模型改正的错误码：参数不合法、
# 资源不合法、参数里出现原始 Secret，以及规划期对模型所请求路径只读观察得出的确定结果
# （父目录不存在、路径被拒绝、快照超出上限）。这些失败发生时还没有路由计划或效果。
# 不在集合里的错误（宿主绑定、平台、观察故障、Store 或 Router 故障）照常抛出，失败关闭。
_PREPARE_FAILURES = frozenset(
    {
        "tool_invalid_arguments",
        "action_resource_invalid",
        "raw_secret_rejected",
        # 规划期只读观察模型所请求路径得出的确定结果，尚无路由计划或效果，可交给模型改正；
        # 宿主绑定、平台或观察故障仍失败关闭。
        "workspace_parent_missing",
        "workspace_path_denied",
        "workspace_snapshot_limit",
    }
)


@dataclass(frozen=True, slots=True)
class TrustedActionSessionState:
    """跨账本操作依赖及构造时冻结的Tool目录。

    由`build_session_state`在`TrustedActionSessionRuntime`构造时创建一次，之后不变；本模块的
    每个操作都以它为第一个参数。冻结且只读，可在任意 Task 中使用。

    Attributes:
        gateway: Trusted Action Gateway；Router 在它背后持有批准与执行权。
        store: Session 端口；本模块直接以`expected_sequence`做 CAS 追加，
            不经`KernelServices.commit`。
        lock: Thread 锁工厂，见`LockFactory`。
        validate_tool_contract: 工具契约核对函数，见`ToolContractValidator`。
        fault: 故障注入函数，见`FaultInjector`。
        definitions: 构造时从 Gateway 读取的工具契约，之后不再重读。
        tool_names: `definitions`中全部工具名，用于判断一个调用是否归 Gateway 所有。
    """

    gateway: TrustedActionGateway
    store: SessionStore
    lock: LockFactory
    validate_tool_contract: ToolContractValidator
    fault: FaultInjector
    definitions: tuple[ToolDescriptor, ...]
    tool_names: frozenset[str]


def build_session_state(
    gateway: TrustedActionGateway,
    store: SessionStore,
    lock: LockFactory,
    validate_tool_contract: ToolContractValidator,
    fault: FaultInjector,
) -> TrustedActionSessionState:
    """读取一次 Gateway 的工具目录，与各依赖一起冻结为`TrustedActionSessionState`。

    Args:
        gateway: 产品组合提供的 Trusted Action Gateway。
        store: Session 端口。
        lock: Thread 锁工厂。
        validate_tool_contract: 工具契约核对函数。
        fault: 故障注入函数。

    Returns:
        冻结的会话状态；`tool_names`由`definitions`的工具名构成。
    """
    definitions = gateway.definitions()
    return TrustedActionSessionState(
        gateway=gateway,
        store=store,
        lock=lock,
        validate_tool_contract=validate_tool_contract,
        fault=fault,
        definitions=definitions,
        tool_names=frozenset(item.name for item in definitions),
    )


async def prepare_action(
    state: TrustedActionSessionState,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    token: CancelToken,
) -> TrustedActionApprovalRequestContent | ToolResultContent:
    """请 Gateway 为一个持久调用生成审批请求或直接结果；只把可公开的参数类失败转换为 Tool Result。

    流程：
    1. 经过`runtime.before_trusted_action_prepare`故障注入点；
    2. 调用`gateway.prepare`；它抛出的`KernelError`错误码属于`_PREPARE_FAILURES`时，转换成这次
       调用的`failed`结果交给模型改正；其他错误原样抛出（Store 或 Router 故障失败关闭）；
    3. 经过`runtime.after_trusted_action_prepare`故障注入点后返回。

    调用方不持有 Thread 锁；本函数不写 Session。

    Args:
        state: 会话状态。
        thread: 调用方读取的最新 Thread。
        turn: 调用所在的当前 Turn。
        call: 已持久化、归 Gateway 所有的工具调用。
        token: 本 Turn 的取消令牌，交给 Gateway。

    Returns:
        Gateway 需要审批时返回审批请求内容（调用方随后提交审批请求 Item 并进入`waiting_approval`）；
        Gateway 直接给出结果或准备失败被转换时返回 Tool Result，调用方以它代替执行。

    Raises:
        KernelError: Gateway 抛出的、错误码不在`_PREPARE_FAILURES`里的错误。
        TurnCancelled: 准备期间 Turn 被取消（由 Gateway 抛出）。
    """

    state.fault("runtime.before_trusted_action_prepare")
    try:
        prepared = await state.gateway.prepare(thread, turn, call, token)
    except KernelError as error:
        if error.code not in _PREPARE_FAILURES:
            raise
        prepared = ToolResultContent(
            call_id=call.call_id,
            outcome="failed",
            error=error.to_failure(),
        )
    state.fault("runtime.after_trusted_action_prepare")
    return prepared


async def sync_action_decision(
    state: TrustedActionSessionState, thread_id: UUID, turn_id: UUID
) -> Turn | None:
    """恢复Router已提交、Session尚未提交的审批决定。

    本函数自己获取 Thread 锁（锁不可重入），调用方不得已持有该锁；同步算法见
    `_sync_action_decision`。

    Args:
        state: 会话状态。
        thread_id: 要同步的 Thread。
        turn_id: 要同步的 Turn。

    Returns:
        见`_sync_action_decision`：None 表示没有需要同步的 Trusted Action 审批；与读取时相同的
        Turn 表示 Router 尚无决定；新 Turn 表示已把 Router 的决定补进 Session。

    Raises:
        KernelError: 见`_sync_action_decision`。
    """

    async with state.lock(thread_id):
        return await _sync_action_decision(state, thread_id, turn_id)


async def _sync_action_decision_in_owned_thread(
    state: TrustedActionSessionState, thread_id: UUID, turn_id: UUID
) -> Turn | None:
    """私有宿主原语：借用当前 Task 的原锁，不获取、释放或重入。

    供已经持有该 Thread 的`RuntimeThreadLock`的宿主在同一把锁内同步 Router 决定（见
    `docs/modules/agent.md`第 24.3 节）。本函数只同步原 Router 决定，不新建决定、不执行、
    不重试。

    Args:
        state: 会话状态。
        thread_id: 要同步的 Thread；当前 Task 必须正持有它的 Runtime 锁。
        turn_id: 要同步的 Turn。

    Returns:
        与`_sync_action_decision`相同。

    Raises:
        KernelError: `runtime_thread_lock_unowned`，锁工厂返回的不是`RuntimeThreadLock`本类
            （子类也拒绝），或当前 Task 不是持锁者；以及`_sync_action_decision`的其他错误。
    """

    lock = state.lock(thread_id)
    if type(lock) is not RuntimeThreadLock:
        raise KernelError("runtime_thread_lock_unowned", "当前 Task 未持有 Runtime Thread 锁")
    lock.require_current_owner()
    return await _sync_action_decision(state, thread_id, turn_id, owned_lock=lock)


async def _sync_action_decision(
    state: TrustedActionSessionState,
    thread_id: UUID,
    turn_id: UUID,
    *,
    owned_lock: RuntimeThreadLock | None = None,
) -> Turn | None:
    """唯一同步算法；借用时在每个账本边界核对原锁、原 Task 和本次代际。

    流程：
    1. 读取 Thread；Turn 不在`waiting_approval`、没有待执行调用、第一个待执行调用没有 Trusted
       Action 审批 Item、审批 Item 不是`started`或已带决定时，返回 None，不访问 Gateway；
    2. 核对工具契约（失败抛`tool_contract_changed`），向 Gateway 询问 Router 是否已有决定
       （`gateway.sync_decision`，同步调用）；没有决定时返回读到的 Turn；
    3. 有决定时以读取时的序号做 CAS，追加审批 Item 的完成事件，事件时间取 Router 决定的原时间
       （`_decision_event`），返回追加后的 Turn。

    借用锁时（`owned_lock`不为 None），在读取 Session、调用 Gateway、追加事件的前后都核对：
    锁工厂仍返回同一把锁、当前 Task 仍是持锁者、持锁代际未变（同一 Task 释放后重新获取也不算）。
    核对失败抛`runtime_thread_lock_unowned`；若失败发生在追加成功之后，已提交的 Session 事实不撤销。

    Args:
        state: 会话状态。
        thread_id: 要同步的 Thread。
        turn_id: 要同步的 Turn。
        owned_lock: 调用方借出的、当前 Task 正持有的锁；None 表示调用方已经通过
            `sync_action_decision`以普通方式取得锁，不做借用核对。

    Returns:
        没有需要同步的审批时返回 None；Router 尚无决定时返回读取到的 Turn（仍在等待审批）；
        补写决定后返回 CAS 追加之后的 Turn（审批 Item 已完成，Turn 仍是`waiting_approval`，
        由后续执行消费决定）。

    Raises:
        KernelError: `runtime_thread_lock_unowned`（仅借用锁时）；`tool_contract_changed`；
            Session 读取或追加失败（包括序号冲突）；Gateway 抛出的错误原样传出。
    """

    # 借用锁时冻结本次持锁的观察函数：之后每次核对都与这一代际比较。
    observer = owned_lock.observe_owner() if owned_lock is not None else None

    def require_owned_lock() -> None:
        """借用锁时核对锁身份、持锁 Task 与持锁代际；未借用锁时直接返回。

        Raises:
            KernelError: `runtime_thread_lock_unowned`，任一项核对失败。
        """
        if owned_lock is None:
            return
        if state.lock(thread_id) is not owned_lock:
            raise KernelError("runtime_thread_lock_unowned", "当前 Task 未持有 Runtime Thread 锁")
        # observer 允许子 Task 观察；同步权限还必须由实际持锁 Task 核对。
        owned_lock.require_current_owner()
        assert observer is not None
        observer()

    # 第 1 步：读取 Session，筛掉不需要同步的情况。
    require_owned_lock()
    thread = await state.store.get_thread(thread_id)
    require_owned_lock()
    turn = get_turn(thread, turn_id)
    calls = pending_calls(turn)
    if turn.status != TurnStatus.WAITING_APPROVAL or not calls:
        return None
    item = approval_for(turn, calls[0])
    if item is None or not isinstance(item.content, TrustedActionApprovalRequestContent):
        return None
    if item.status != ItemStatus.STARTED or item.content.decision is not None:
        return None
    # 第 2 步：契约仍有效时询问 Router 是否已有决定。
    call = calls[0]
    state.validate_tool_contract(call)
    require_owned_lock()
    projected = state.gateway.sync_decision(thread, turn, call, item.content)
    require_owned_lock()
    if projected is None:
        return turn
    assert projected.decision is not None
    # 第 3 步：以读取时的序号 CAS 追加 Router 的决定；期间 Session 有新事件时追加失败。
    require_owned_lock()
    updated = await state.store.append(
        thread_id,
        [_decision_event(turn_id, item.item_id, projected)],
        expected_sequence=thread.sequence,
    )
    require_owned_lock()
    return get_turn(updated, turn_id)


async def resume_action_execution(
    state: TrustedActionSessionState,
    thread: Thread,
    turn: Turn,
    calls: list[ToolCallContent],
    execute_calls: PendingCallExecutor,
) -> Turn | None:
    """重开时只续跑属于Gateway的执行边界，并返回最新Turn。

    进程重启恢复（`TurnRecovery._recover_open_turn`）在 Turn 停在`executing_tools`、第一个待执行
    调用归 Gateway 所有时调用本函数：从该调用开始按`execute_calls`续跑本步全部待执行调用。
    Router 按稳定 Plan 身份保证已完成的效果不会被执行第二次（见`docs/modules/agent.md`第 24.5 节）。
    续跑使用新建的`CancelToken`，因为恢复时没有正在驱动该 Turn 的取消令牌。

    Args:
        state: 会话状态。
        thread: 恢复时读取的 Thread。
        turn: 待恢复的 Turn。
        calls: `turn`的待执行调用，按持久顺序排列。
        execute_calls: 执行待执行调用的函数，见`PendingCallExecutor`。

    Returns:
        条件不满足（Turn 不在`executing_tools`、没有待执行调用、第一个调用不归 Gateway 所有）时
        返回 None，调用方继续按其他规则恢复；续跑停在等待边界时返回该 Turn；全部调用都有结果时
        返回重新读取的最新 Turn。

    Raises:
        KernelError: `execute_calls`抛出的错误原样传出。
        TurnCancelled: 续跑中整组补丁运行因取消而停止。
    """

    if (
        turn.status is not TurnStatus.EXECUTING_TOOLS
        or not calls
        or calls[0].tool not in state.tool_names
    ):
        return None
    waiting = await execute_calls(thread.thread_id, turn.turn_id, CancelToken())
    if waiting is not None:
        return waiting
    return get_turn(await state.store.get_thread(thread.thread_id), turn.turn_id)


async def record_action_decision(
    state: TrustedActionSessionState,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    item_id: UUID,
    content: TrustedActionApprovalRequestContent,
    decision: ApprovalDecision,
) -> Turn:
    """Router先提交批准权威；Session随后以原时间戳CAS追加相同投影。

    流程：
    1. 经过`runtime.before_approval_decision`故障注入点；
    2. `gateway.decide`让 Router 持久化决定并返回带原决定时间的审批投影；失败时原样抛出，
       Session 不变；
    3. 经过`runtime.after_trusted_action_decision`故障注入点；此后进程中断时，Router 已有决定而
       Session 没有，由`sync_action_decision`补写；
    4. 以`thread.sequence`做 CAS 追加审批 Item 的完成事件，再经过`runtime.after_approval_decision`。

    调用方（`ApprovalReplies._reply_approval`）已持有该 Thread 的锁，因此这里直接调用 Store 追加。

    Args:
        state: 会话状态。
        thread: 调用方在锁内读取的 Thread。
        turn: 审批所在的 Turn。
        call: 审批对应的待执行调用，契约已核对。
        item_id: 审批请求 Item 的 ID。
        content: 审批请求 Item 当前的内容（尚无决定）。
        decision: 用户或宿主应答器给出的决定。

    Returns:
        追加决定事件之后的 Turn。

    Raises:
        KernelError: Gateway 拒绝决定（例如与 Router 已有决定冲突）时抛出的错误；Session 追加失败
            （包括序号冲突）。
    """

    state.fault("runtime.before_approval_decision")
    projected = state.gateway.decide(thread, turn, call, content, decision)
    assert projected.decision is not None
    state.fault("runtime.after_trusted_action_decision")
    updated = await state.store.append(
        thread.thread_id,
        [_decision_event(turn.turn_id, item_id, projected)],
        expected_sequence=thread.sequence,
    )
    state.fault("runtime.after_approval_decision")
    return get_turn(updated, turn.turn_id)


def _decision_event(
    turn_id: UUID,
    item_id: UUID,
    projected: TrustedActionApprovalRequestContent,
) -> EventDraft:
    """构造把审批 Item 标为完成、内容换成 Router 投影的事件草稿。

    事件时间取 Router 决定的`decided_at`，使 Session 与 Router 的决定时间一致，重复同步得到
    相同事实。

    Args:
        turn_id: 审批所在的 Turn。
        item_id: 审批请求 Item 的 ID。
        projected: Gateway 返回的、带决定的审批投影；调用方保证`decision`不为 None。

    Returns:
        `ItemFinished`（状态`completed`）事件草稿。
    """
    assert projected.decision is not None
    return EventDraft(
        turn_id=turn_id,
        occurred_at=projected.decision.decided_at,
        payload=ItemFinished(
            item_id=item_id,
            status=ItemStatus.COMPLETED,
            content=projected,
        ),
    )


async def execute_action(
    state: TrustedActionSessionState,
    thread_id: UUID,
    turn_id: UUID,
    call: ToolCallContent,
    token: CancelToken,
) -> ToolResultContent:
    """从Session重取决定，拒绝调用方传入游离审批对象。

    流程：
    1. 重新读取 Thread，找到调用对应的审批 Item；不存在或不是 Trusted Action 审批时抛
       `approval_mismatch`；尚未完成或没有决定时抛`approval_missing`；
    2. 经过`runtime.before_tool`故障注入点，交给`gateway.execute`按持久决定执行或核对（被拒绝的
       决定也由 Gateway 给出结果）；
    3. 经过`runtime.after_tool`故障注入点后返回结果。本函数不写 Session，结果由调用方记录。

    Args:
        state: 会话状态。
        thread_id: 调用所在的 Thread。
        turn_id: 调用所在的 Turn。
        call: 归 Gateway 所有的待执行调用，契约已由调用方核对。
        token: 本 Turn 的取消令牌，交给 Gateway。

    Returns:
        Gateway 给出的有界 Tool Result。

    Raises:
        KernelError: `approval_mismatch`、`approval_missing`，或 Gateway 抛出的错误。
        TurnCancelled: 执行期间 Turn 被取消（由 Gateway 抛出）。
    """

    thread = await state.store.get_thread(thread_id)
    turn = get_turn(thread, turn_id)
    item = approval_for(turn, call)
    if item is None or not isinstance(item.content, TrustedActionApprovalRequestContent):
        raise KernelError("approval_mismatch", "Trusted Action执行缺少审批计划")
    if item.status != ItemStatus.COMPLETED or item.content.decision is None:
        raise KernelError("approval_missing", "Trusted Action执行缺少已持久决定")
    state.fault("runtime.before_tool")
    result = await state.gateway.execute(thread, turn, call, item.content, token)
    state.fault("runtime.after_tool")
    return result


async def recover_action(
    state: TrustedActionSessionState,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
) -> ToolResultContent | None:
    """终结时只观察或Reconcile；ready计划不会被此路径启动。

    Turn 终结时需要为一个归 Gateway 所有的未结算调用补结果（`runtime_recovery`）时调用。
    核对工具契约后交给
    `gateway.recover`，传入新建的`CancelToken`，因此 Turn 的取消不会中断核对。核对过程中出现
    任何`Exception`都不向上抛，而是转换为`unknown`结果（见`_unknown_recovery_result`）；
    `asyncio.CancelledError`不是`Exception`，照常向上传出。

    Args:
        state: 会话状态。
        thread: 当前 Thread。
        turn: 调用所在的 Turn。
        call: 需要补结果的调用。

    Returns:
        Gateway 给出的结果；Gateway 返回 None 时为 None（只读调用从未规划，由调用方按本轮错误
        收尾）；核对失败时为`unknown`结果。
    """

    item = approval_for(turn, call)
    content = item.content if item is not None else None
    approval = content if isinstance(content, TrustedActionApprovalRequestContent) else None
    try:
        state.validate_tool_contract(call)
        return await state.gateway.recover(thread, turn, call, approval, CancelToken())
    except Exception as error:
        return _unknown_recovery_result(call, approval, error)


def _unknown_recovery_result(
    call: ToolCallContent,
    approval: TrustedActionApprovalRequestContent | None,
    error: Exception,
) -> ToolResultContent:
    """把一次失败的恢复核对转换为`unknown`结果，不持久化第三方异常原文。

    Args:
        call: 需要补结果的调用。
        approval: 调用的 Trusted Action 审批内容；None 表示调用还没有审批（没有 Plan 身份）。
        error: 核对时捕获的异常；`KernelError`保留其公开错误码与消息，其他异常一律记为
            `trusted_action_recovery_failed`。

    Returns:
        `outcome`为`unknown`的结果。有审批时附带`action_id`、状态为`unknown`且来源为
        `recovery`的`TrustedActionEffect`，以及审批里的差异 Artifact 引用；没有审批时只有错误。
    """
    failure = (
        error.to_failure()
        if isinstance(error, KernelError)
        else AgentFailure(
            code="trusted_action_recovery_failed",
            message="Trusted Action核对失败；原始错误未持久化",
        )
    )
    if approval is None:
        return ToolResultContent(call_id=call.call_id, outcome="unknown", error=failure)
    return ToolResultContent(
        call_id=call.call_id,
        outcome="unknown",
        error=failure,
        action_id=approval.plan_id,
        trusted_action=TrustedActionEffect(
            plan_id=approval.plan_id,
            plan_fingerprint=approval.plan_fingerprint,
            state="unknown",
            origin="recovery",
        ),
        diff_artifact=approval.diff_artifact,
    )
