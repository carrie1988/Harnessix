"""Router网关的实现函数：把Agent的一次Tool Call依次映射为规划、审批、执行与收尾恢复。

`RouterBackedAgentActionGateway`的每个方法对应这里的一个函数，配置都在不可变的
`AgentActionGatewayState`里。每个入口动作之前先核对：调用仍符合网关目录里的Tool合同；
Session里的审批内容与调用匹配；Router里的计划就是由这次调用导出的那一份。

审批的权威在Router：`decide_action`先让Router写下批准检查点，Session随后保存同一时间戳的投影。
Session落后于Router时由`sync_action_decision`补齐；Router落后于Session时在执行或恢复前补交。

本模块不负责：输出正文能否公开（`agent_gateway_output.py`），尚未执行的拒绝如何关闭Route
（`preparation_rejection.py`）。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Literal, Protocol, cast
from uuid import UUID

from harnessix.domain.cancellation import CancelToken, TurnCancelled, parent_cancel_checkpointer
from harnessix.domain.errors import KernelError
from harnessix.domain.models import (
    ApprovalDecision,
    ApprovalOutcome,
    ApprovalRecord,
    EffectClass,
    ToolDescriptor,
)
from harnessix.execution.contracts import canonical_digest
from harnessix.thread.approvals import (
    approval_matches,
    tool_fingerprint,
    trusted_action_invocation_id,
)
from harnessix.thread.models import (
    Thread,
    ToolCallContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
)
from harnessix.thread.trusted_action_contracts import TrustedActionReview
from harnessix.trusted_actions.agent_gateway_invocation import build_agent_action_invocation
from harnessix.trusted_actions.agent_gateway_output import (
    SecretOutputProtection,
    TrustedActionOutputProvider,
    build_approval,
    terminal_result,
)
from harnessix.trusted_actions.agent_gateway_output import (
    decision_time as _decision_time,
)
from harnessix.trusted_actions.agent_preplanning import plan_agent_action
from harnessix.trusted_actions.contracts import (
    ActionExecutionOutcome,
    ActionRouteSnapshot,
    CodingActionInvocation,
    TrustedToolBinding,
)
from harnessix.trusted_actions.preparation_rejection import (
    close_unstarted_route,
    preparation_rejection_result,
    unplanned_result,
    workspace_patch_planning_rejection,
    workspace_patch_preparation_rejection,
)
from harnessix.trusted_actions.public_errors import sanitize_gateway_exception
from harnessix.trusted_actions.router import ActionPlanningContext, TrustedActionRouter

# 审批请求的呈现方式：tool是普通Tool；patch_batch必须带Diff Artifact；process是命令，不带Diff。
type TrustedActionPresentation = Literal["tool", "patch_batch", "process"]
# 由宿主提供：为一次调用给出规划上下文。
type PlanningContextFactory = Callable[[Thread, Turn, ToolCallContent], ActionPlanningContext]


class TrustedActionReviewProvider(Protocol):
    """在请求人工批准前发布同一计划的有界Review Artifact。"""

    async def review(
        self,
        route: ActionRouteSnapshot,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        cancel: CancelToken,
    ) -> TrustedActionReview:
        """为一份待审批的计划生成并发布Review，返回审批请求要引用的内容。

        在计划已冻结、尚未请求人工批准时调用，此时没有任何效果发生。抛出的异常经固定码表归一；
        其中登记过的确定性拒绝（内置补丁与回滚的前置条件不符、Review存档存不下）会关闭这份
        计划，并作为失败的Tool Result返回给模型。

        Args:
            route: 处于`pending_approval`的Route投影。
            thread: 调用所在的Thread。
            turn: 调用所在的Turn。
            call: 模型的Tool Call。
            cancel: 本轮的取消令牌。

        Returns:
            审批请求要引用的Review内容（例如Diff Artifact引用）。
        """
        ...


@dataclass(frozen=True, slots=True)
class AgentActionGatewayState:
    """Gateway构造后不再变化的Router绑定与呈现配置；由`build_gateway_state`创建，各入口函数只读。

    Attributes:
        router: 已注册本来源全部Tool的Router；网关不拥有它。
        definitions: 模型可见的Tool描述副本，按Tool名称索引。
        bindings: Router里本来源各Tool的绑定，按Tool名称索引；与`definitions`的键集合相同。
        context: 为一次调用给出规划上下文的工厂。
        presentations: 各Tool的审批呈现方式，未配置的Tool为`tool`。
        reviews: 请求人工批准前生成Review的Provider，按Tool名称；没有配置的Tool不生成Review。
        outputs: 终态时重建正文并发布输出Artifact的Provider，按Tool名称；只用于`process`呈现。
        secret_scope: 公开输出前检查Secret泄漏的保护能力；None表示没有配置。
    """

    router: TrustedActionRouter
    definitions: dict[str, ToolDescriptor]
    bindings: dict[str, TrustedToolBinding]
    context: PlanningContextFactory
    presentations: dict[str, TrustedActionPresentation]
    reviews: dict[str, TrustedActionReviewProvider]
    outputs: dict[str, TrustedActionOutputProvider]
    secret_scope: SecretOutputProtection | None = None


def build_gateway_state(
    router: TrustedActionRouter,
    definitions: tuple[ToolDescriptor, ...],
    context: PlanningContextFactory,
    *,
    source: str,
    source_id: str,
    presentations: Mapping[str, TrustedActionPresentation] | None,
    reviews: TrustedActionReviewProvider | Mapping[str, TrustedActionReviewProvider] | None,
    outputs: Mapping[str, TrustedActionOutputProvider] | None,
    secret_scope: SecretOutputProtection | None = None,
) -> AgentActionGatewayState:
    """核对网关配置自洽且与Router注册的绑定一致，返回不可变的网关状态。

    流程：
    1. 深拷贝Tool描述，要求名称不重复；
    2. 呈现与输出配置只能指向目录里的Tool，输出Provider只能配给`process`呈现的Tool；
    3. 展开Review配置，只能指向目录里的Tool；
    4. 要求目录与Router里该来源的绑定一一对应且逐字段相符（`_validate_bindings`）。

    Args:
        router: 已注册这些Tool的Router。
        definitions: 模型可见的Tool描述。
        context: 规划上下文工厂。
        source: Tool来源种类。
        source_id: 来源ID。
        presentations: 各Tool的审批呈现方式；None或缺项表示`tool`。
        reviews: Review Provider：按Tool名称的映射，或网关只有一个Tool时直接给一个；None表示不生成。
        outputs: 输出Provider，按Tool名称；None表示没有。
        secret_scope: Secret泄漏保护能力；None表示没有。

    Returns:
        不可变的网关状态。

    Raises:
        KernelError: `trusted_action_gateway_invalid`Tool名称重复，呈现、输出或Review指向未知
            Tool，输出Provider配给了非`process`呈现的Tool，或多个Tool共用一个未按名称绑定的
            Review；`trusted_action_gateway_mismatch`Tool描述与Router里该来源的绑定不一致。
    """
    copied = tuple(item.model_copy(deep=True) for item in definitions)
    tool_names = {item.name for item in copied}
    if len(tool_names) != len(copied):
        raise KernelError("trusted_action_gateway_invalid", "Gateway Tool名称重复")
    requested = dict(presentations or {})
    _require_known_tools(requested, tool_names, "Gateway呈现包含未知Tool")
    output_providers = dict(outputs or {})
    _require_known_tools(output_providers, tool_names, "Gateway输出包含未知Tool")
    if any(requested.get(name, "tool") != "process" for name in output_providers):
        raise KernelError("trusted_action_gateway_invalid", "Gateway输出只适用于Process呈现")
    review_providers = _build_review_providers(reviews, copied)
    _require_known_tools(review_providers, tool_names, "Gateway Review包含未知Tool")
    catalog = {item.name: item for item in copied}
    bindings = _validate_bindings(router, catalog, source, source_id)
    return AgentActionGatewayState(
        router=router,
        definitions=catalog,
        bindings=bindings,
        context=context,
        presentations={item.name: requested.get(item.name, "tool") for item in copied},
        reviews=review_providers,
        outputs=output_providers,
        secret_scope=secret_scope,
    )


def _require_known_tools(
    configured: Mapping[str, object], tool_names: set[str], message: str
) -> None:
    """配置里出现网关目录之外的Tool名称时拒绝。

    Args:
        configured: 按Tool名称索引的配置。
        tool_names: 网关目录里的全部Tool名称。
        message: 拒绝时使用的错误消息。

    Raises:
        KernelError: `trusted_action_gateway_invalid`，消息是调用方给的`message`。
    """
    if set(configured) - tool_names:
        raise KernelError("trusted_action_gateway_invalid", message)


def _build_review_providers(
    reviews: TrustedActionReviewProvider | Mapping[str, TrustedActionReviewProvider] | None,
    definitions: tuple[ToolDescriptor, ...],
) -> dict[str, TrustedActionReviewProvider]:
    """把Review配置展开为“Tool名称→Provider”的映射。

    未配置（`None`）时返回空映射；给的是映射时复制一份；给的是单个Provider时，只有网关恰好
    有1个Tool才把它配给这个Tool。

    Args:
        reviews: Review配置。
        definitions: 网关目录里的Tool描述。

    Returns:
        Tool名称到Provider的映射；未配置时为空字典。

    Raises:
        KernelError: `trusted_action_gateway_invalid`，多个Tool共用一个未按名称绑定的Review。
    """
    if reviews is None:
        return {}
    if isinstance(reviews, Mapping):
        return dict(reviews)
    if len(definitions) != 1:
        raise KernelError(
            "trusted_action_gateway_invalid",
            "多Tool Gateway必须显式按Tool绑定Review",
        )
    # 保留既有单Tool调用方兼容性，避免把Review静默扩散给其他Action。
    return {item.name: reviews for item in definitions}


def gateway_definitions(state: AgentActionGatewayState) -> tuple[ToolDescriptor, ...]:
    """返回网关的Tool描述副本，按名称排序。

    Args:
        state: 网关状态。

    Returns:
        Tool描述的深拷贝，调用方修改它们不影响网关。
    """
    return tuple(
        state.definitions[name].model_copy(deep=True) for name in sorted(state.definitions)
    )


async def prepare_action(
    state: AgentActionGatewayState,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    cancel: CancelToken,
) -> TrustedActionApprovalRequestContent | ToolResultContent:
    """`prepare`的实现：规划这次调用，并走到第一个需要等待的点。

    - 策略要求审批：生成Review（若配置），返回审批请求，不执行。
    - 策略放行：立即执行，返回终态Tool Result。
    - 策略拒绝，或Route已有终态：返回该状态的投影。
    - Route停在`running`或`reconciling`（放行的调用执行中进程退出，重开后续跑）：先收敛为
      `unknown`再对账，结果来源为`recovery`，不重新执行。
    - 规划或Review阶段出现登记过的确定性拒绝：返回失败的Tool Result；已建立的待审批计划先以
      系统身份拒绝，不留下可再批准的计划。

    规划期间的检查点同时消费宿主上下文的检查与本轮的取消。同一调用重复进入得到同一份计划，
    不会产生第二个效果。

    流程：
    1. 检查取消；核对调用符合网关目录里的Tool合同（失败抛出`trusted_action_not_registered`或
       `trusted_tool_contract_changed`）；由Thread、Turn与调用导出稳定的调用请求；
    2. 取得规划上下文；工厂抛出的异常按`context`阶段归一，登记过的拒绝变为失败的Tool Result，
       其余抛出；
    3. 规划（`plan_agent_action`）；内置Patch规划期的可修正拒绝变为失败的Tool Result（不建Route），
       其余异常原样抛出；
    4. 核对Route就是这次调用的计划，再按状态分支：`pending_approval`请求审批，`ready`立即执行，
       `running`与`reconciling`收敛为`unknown`后对账，其余状态投影为Tool Result。

    Args:
        state: 网关状态。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型的Tool Call。
        cancel: 本轮的取消令牌。

    Returns:
        需要审批时为审批请求内容；其余情况为终态Tool Result。

    Raises:
        KernelError: 未被转成Tool Result的规划、Review、对账或输出错误。
        TurnCancelled: 本轮被取消。
    """

    # 1. 核对调用并导出稳定的调用请求（计划ID与幂等键不取自模型）。
    cancel.checkpoint()
    binding = _validate_call(state, call)
    invocation = _build_invocation(state, thread, turn, call, binding)
    # 2. 取得规划上下文；工厂异常只以固定码表公开。
    try:
        router, context = state.router, state.context(thread, turn, call)
    except TurnCancelled:
        raise
    except Exception as error:
        rejection = sanitize_gateway_exception(error, stage="context")
        result = preparation_rejection_result(state.router, binding, call, rejection)
        if result is not None:
            return result
        raise rejection from None

    def check() -> None:
        """依次运行宿主上下文的检查点与本轮的取消检查。

        Raises:
            TurnCancelled: 本轮已请求取消。
            BaseException: 宿主检查点抛出的异常，原样传播。
        """
        if context.checkpoint is not None:
            context.checkpoint()
        cancel.checkpoint()

    # 3. 规划；内置Patch的可修正规划期拒绝直接作为失败结果返回给模型。
    try:
        route = await plan_agent_action(
            router,
            invocation,
            replace(context, checkpoint=parent_cancel_checkpointer(check)),
            thread,
            turn,
            call,
            cancel,
        )
    except Exception as error:
        result = workspace_patch_planning_rejection(binding, call, error)
        if result is not None:
            return result
        raise
    # 4. 按Route状态走到第一个需要等待的点。
    _validate_route(route, thread, turn, call, binding)
    if route.state == "pending_approval":
        return await _request_approval(state, route, thread, turn, call, binding, cancel)
    if route.state == "ready":
        return await _execute_ready(state, route, thread, turn, call, cancel, origin="execution")
    # 不需审批的调用执行到一半进程退出，重开续跑时同一调用会再次走到这里：与审批后的执行、收尾
    # 恢复相同，先把遗留的执行态收敛为unknown，之后只对账，不重新执行。
    if route.state in {"running", "reconciling"}:
        route = state.router.recover_interrupted_plan(route.plan.execution.plan_id)
        if route.state == "unknown":
            return await _reconcile_unknown_route(
                state, route.plan.execution.plan_id, thread, turn, call, cancel, approval=None
            )
    return await _project_status(state, route, thread, turn, call, cancel, origin="execution")


async def _request_approval(
    state: AgentActionGatewayState,
    route: ActionRouteSnapshot,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    binding: TrustedToolBinding,
    cancel: CancelToken,
) -> TrustedActionApprovalRequestContent | ToolResultContent:
    """为待审批的计划生成Review（若该Tool配置了Provider），返回审批请求。

    Review阶段出现登记过的确定性拒绝时，计划先以`system.validation`身份被拒绝（不能再被批准），
    再返回失败的Tool Result；未登记的错误经`sanitize_gateway_exception`归一为固定错误码后抛出。

    Args:
        state: 网关状态。
        route: 处于`pending_approval`的Route投影。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型的Tool Call。
        binding: 该Tool的绑定。
        cancel: 本轮的取消令牌；Review在`cancel.run`下运行。

    Returns:
        审批请求内容；Review阶段确定性拒绝时为失败的Tool Result。

    Raises:
        KernelError: 未被转成Tool Result的Review错误。
        TurnCancelled: 本轮被取消。
    """
    # 没有配置Provider的Tool使用空Review。
    review = TrustedActionReview()
    provider = state.reviews.get(call.tool)
    if provider is not None:
        try:
            review = await cancel.run(provider.review(route, thread, turn, call, cancel))
        except TurnCancelled:
            raise
        except Exception as error:
            router = state.router
            result = workspace_patch_preparation_rejection(
                router, binding, call, error, route, provider
            )
            if result is not None:
                return result
            rejection = sanitize_gateway_exception(error, stage="review")
            result = preparation_rejection_result(router, binding, call, rejection, route)
            if result is not None:
                return result
            raise rejection from None
    return build_approval(
        thread, turn, call, route, review, presentation=state.presentations[call.tool]
    )


def decide_action(
    state: AgentActionGatewayState,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    approval: TrustedActionApprovalRequestContent,
    decision: ApprovalDecision,
) -> TrustedActionApprovalRequestContent:
    """先提交Router批准检查点，再返回使用同一时间戳的Session投影。

    流程：
    1. 核对审批内容与调用、与Router计划逐项相符；
    2. 经JSON往返重新校验决定；决定时间沿用Session已记录的同一决定的时间，否则取当前时间；
    3. `router.decide`写批准检查点并迁移Route（`pending_approval`→`ready`或`denied`）；
    4. 读回检查点，把Router记录的决定写进审批内容返回；Session随后保存它。
    第3步之后、Session保存之前崩溃时，`sync_action_decision`或执行前的补交会补齐Session。

    Args:
        state: 网关状态。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型的Tool Call。
        approval: Session里保存的审批请求内容。
        decision: 用户或系统给出的决定。

    Returns:
        带Router决定（含时间戳）与当前Route状态的审批内容副本。

    Raises:
        KernelError: `approval_mismatch`审批与调用或计划不符；`approval_conflict`已记录不同的
            决定；`approval_checkpoint_missing`Router写入后读不到检查点；其余见
            `TrustedActionRouter.decide`。
    """

    _validate_approval(state, thread, turn, call, approval)
    checked = ApprovalDecision.model_validate_json(decision.model_dump_json())
    decided_at = _decision_time(approval, checked)
    route = state.router.decide(approval.plan_id, checked, decided_at=decided_at)
    checkpoint = state.router.approval(approval.plan_id)
    if checkpoint is None:
        raise KernelError("approval_checkpoint_missing", "Router审批检查点缺失")
    return _decision_projection(approval, route, checkpoint.decision)


def sync_action_decision(
    state: AgentActionGatewayState,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    approval: TrustedActionApprovalRequestContent,
) -> TrustedActionApprovalRequestContent | None:
    """用Router已有检查点补齐崩溃前未写入的Session决定。

    Router已有检查点时，以检查点里的决定与时间再调用一次`router.decide`（相同决定是幂等的，
    Route两步之间中断时顺带补完迁移），再把决定投影进审批内容。

    Args:
        state: 网关状态。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型的Tool Call。
        approval: Session里保存的审批请求内容。

    Returns:
        Router已有决定时为带该决定的审批内容副本；Router还没有决定时为None。

    Raises:
        KernelError: `approval_mismatch`审批与调用或计划不符；其余见`TrustedActionRouter.decide`。
    """

    _validate_approval(state, thread, turn, call, approval)
    checkpoint = state.router.approval(approval.plan_id)
    if checkpoint is None:
        return None
    decision = ApprovalDecision(
        outcome=checkpoint.decision.outcome,
        actor=checkpoint.decision.actor,
        reason=checkpoint.decision.reason,
    )
    route = state.router.decide(
        approval.plan_id,
        decision,
        decided_at=checkpoint.decision.decided_at,
    )
    return _decision_projection(approval, route, checkpoint.decision)


async def execute_action(
    state: AgentActionGatewayState,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    approval: TrustedActionApprovalRequestContent,
    cancel: CancelToken,
) -> ToolResultContent:
    """核对Session决定并只经Router执行；UNKNOWN只能执行Reconcile。

    流程：
    1. 核对审批内容；Session里没有决定时以`approval_missing`拒绝；
    2. 把Session的决定补交给Router（相同决定幂等；Router落后于Session时补完迁移）；
    3. 按决定与Route状态分支：
       - 拒绝：投影被拒的失败结果；
       - `ready`：经Router执行一次并投影终态；
       - `running`/`reconciling`（上次执行被中断）：先收敛为`unknown`；
       - `unknown`：只对账，不重新执行，结果来源为`recovery`；
       - 其余已有终态：只补投影，`origin`为`execution`。

    Args:
        state: 网关状态。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型的Tool Call。
        approval: Session里已保存决定的审批请求内容。
        cancel: 本轮的取消令牌。

    Returns:
        终态Tool Result。

    Raises:
        KernelError: `approval_missing`、`approval_mismatch`、`approval_conflict`；执行、对账或
            投影阶段未被转成结果的错误。
        TurnCancelled: 本轮被取消；Router已提交的结论保留（写Tool为`unknown`）。
    """

    _validate_approval(state, thread, turn, call, approval)
    decision = approval.decision
    if decision is None:
        raise KernelError("approval_missing", "Trusted Action执行缺少审批决定")
    # Session是决定的投影；Router落后时在这里补交，同一决定重复提交不产生新事件。
    route = state.router.decide(
        approval.plan_id,
        ApprovalDecision(
            outcome=decision.outcome,
            actor=decision.actor,
            reason=decision.reason,
        ),
        decided_at=decision.decided_at,
    )
    if decision.outcome is ApprovalOutcome.REJECTED:
        return await _project_status(
            state,
            route,
            thread,
            turn,
            call,
            cancel,
            origin="execution",
            approval=approval,
        )
    if route.state == "ready":
        return await _execute_ready(
            state, route, thread, turn, call, cancel, origin="execution", approval=approval
        )
    if route.state in {"running", "reconciling"}:
        route = state.router.recover_interrupted_plan(approval.plan_id)
    if route.state == "unknown":
        return await _reconcile_unknown_route(
            state, approval.plan_id, thread, turn, call, cancel, approval=approval
        )
    return await _project_status(
        state,
        route,
        thread,
        turn,
        call,
        cancel,
        # Router终态重投影仍来自原执行；只有上方UNKNOWN对账属于recovery。
        origin=("execution" if route.state in {"denied", "succeeded", "failed"} else "recovery"),
        approval=approval,
    )


async def recover_action(
    state: AgentActionGatewayState,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    approval: TrustedActionApprovalRequestContent | None,
    cancel: CancelToken,
) -> ToolResultContent | None:
    """观察或核对旧计划；pending/ready不在终结路径中启动副作用。

    本轮收尾或Thread重开时，为一次尚无结果的调用给出定论。流程：
    1. 核对调用符合当前目录；合同已变化时以`trusted_tool_contract_changed`拒绝，不读取Route；
    2. 读取Route；没有Route时写调用记为未执行（`cancelled`/`action_not_started`），只读调用返回
       None；
    3. 核对Route；Session已有决定而Route仍待审批时把决定补交给Router；
    4. 尚未开始的Route（`pending_approval`以`system.cancel`拒绝，`ready`以`ready→failed`结束）记为
       `cancelled`，不执行；
    5. `running`/`reconciling`先收敛为`unknown`；`unknown`只对账，结果来源为`recovery`；
    6. 其余已有终态只补投影：恢复前已是终态的`origin`为`execution`，否则为`recovery`；
       输出保护拒绝时只保留元数据（`metadata_only_on_rejection`）。

    Args:
        state: 网关状态。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn；它的状态与剩余时限决定未开始调用的拒绝原因。
        call: 模型的Tool Call。
        approval: Session里的审批请求内容；None表示没有审批项。
        cancel: 本轮的取消令牌。

    Returns:
        调用的定论Tool Result；只读调用从未规划时为None，由调用方按本轮错误收尾。

    Raises:
        KernelError: 调用的Tool合同已与当前目录不同时为`trusted_tool_contract_changed`；审批或
            计划核对失败（`approval_mismatch`、`trusted_action_plan_mismatch`）；对账或投影阶段的错误。
        TurnCancelled: 本轮被取消。
    """

    # 1. 核对调用；合同已变时新描述不能重用旧计划与旧批准，原样拒绝。
    binding = _validate_call(state, call)
    # 2. 没有Route即从未规划。
    plan_id = trusted_action_invocation_id(thread.thread_id, turn.turn_id, call)
    try:
        route = state.router.status(plan_id)
    except KernelError as error:
        if error.code == "action_route_not_found":
            return unplanned_result(call)
        raise
    # 恢复之前Route是否已有确定终态；决定投影结果的来源（执行还是恢复）。
    terminal_before_recovery = route.state in {"denied", "succeeded", "failed"}
    # 3. 核对计划，并让Router追上Session已保存的决定。
    _validate_route(route, thread, turn, call, binding)
    if approval is not None:
        _validate_approval(state, thread, turn, call, approval)
        route = _restore_session_decision(state, route, approval)
    # 4. 尚未开始的调用关闭Route并记为未执行。
    unstarted = close_unstarted_route(state.router, route, turn, call)
    if unstarted is not None:
        return unstarted
    # 5. 执行中断的先收敛为unknown，unknown只对账。
    if route.state in {"running", "reconciling"}:
        route = state.router.recover_interrupted_plan(plan_id)
    if route.state == "unknown":
        return await _reconcile_unknown_route(
            state, plan_id, thread, turn, call, cancel, approval=approval
        )
    return await _project_status(
        state,
        route,
        thread,
        turn,
        call,
        cancel,
        # Router已在原执行中形成确定终态时这里只补Session投影；只有对账所得终态
        # 才属于recovery效果，继续受Turn成功守卫约束。
        origin="execution" if terminal_before_recovery else "recovery",
        metadata_only_on_rejection=True,
        approval=approval,
    )


def _validate_bindings(
    router: TrustedActionRouter,
    definitions: dict[str, ToolDescriptor],
    source: str,
    source_id: str,
) -> dict[str, TrustedToolBinding]:
    """要求网关目录与Router里该来源的绑定一一对应，且每项Tool描述与绑定逐字段相符。

    描述里的`requires_idempotency`、`requires_approval`与`supports_reconciliation`必须等于由绑定的
    效果类别、风险等级与恢复方式推出的值，模型看到的合同与Router执行的合同因此不会出现分歧。

    Args:
        router: Router。
        definitions: 网关目录，按Tool名称索引。
        source: 来源种类。
        source_id: 来源ID。

    Returns:
        Router里该来源的绑定，按Tool名称索引。

    Raises:
        KernelError: `trusted_action_gateway_mismatch`，名称集合不同或任一描述与绑定不符。
    """
    bindings = {item.tool: item for item in router.bindings(source=source, source_id=source_id)}
    if set(bindings) != set(definitions):
        raise KernelError("trusted_action_gateway_mismatch", "Gateway目录与Router绑定不一致")
    for name, descriptor in definitions.items():
        if not _is_descriptor_consistent(descriptor, bindings[name]):
            raise KernelError("trusted_action_gateway_mismatch", "Gateway描述与Router合同不一致")
    return bindings


def _is_descriptor_consistent(descriptor: ToolDescriptor, binding: TrustedToolBinding) -> bool:
    """判断Tool描述与Router绑定是否逐字段相符。

    比较的字段：Tool版本与指纹、输入Schema摘要、效果类别、风险等级，以及由绑定推出的
    `requires_idempotency`、`requires_approval`与`supports_reconciliation`。

    Args:
        descriptor: 模型可见的Tool描述。
        binding: Router里同名Tool的绑定。

    Returns:
        全部字段相符时为True。
    """
    # 非幂等写与破坏性操作必须带幂等键；只读且低风险以外的操作都要审批。
    expected_idempotency = binding.effect_class in {
        EffectClass.NON_IDEMPOTENT_WRITE,
        EffectClass.DESTRUCTIVE,
    }
    expected_approval = (
        binding.effect_class is not EffectClass.READ_ONLY or binding.risk_level.value != "low"
    )
    expected_reconciliation = binding.recovery_mode != "none"
    return (
        binding.tool_version == descriptor.version
        and binding.tool_fingerprint == tool_fingerprint(descriptor)
        and binding.input_schema_sha256 == canonical_digest(descriptor.input_schema)
        and binding.effect_class is descriptor.effect_class
        and binding.risk_level is descriptor.risk_level
        and descriptor.requires_idempotency == expected_idempotency
        and descriptor.requires_approval == expected_approval
        and descriptor.supports_reconciliation == expected_reconciliation
    )


def _validate_call(state: AgentActionGatewayState, call: ToolCallContent) -> TrustedToolBinding:
    """要求调用属于网关目录，且其版本、指纹、效果类别与审批要求和当前Tool描述相同；返回绑定。

    Args:
        state: 网关状态。
        call: 模型的Tool Call（Session持久化时记录了当时的Tool版本、指纹与审批要求）。

    Returns:
        该Tool在Router里的绑定。

    Raises:
        KernelError: `trusted_action_not_registered`Tool不在目录里；`trusted_tool_contract_changed`
            调用记录的Tool合同与当前描述不同（例如进程重启后Tool描述已变）。
    """
    definition = state.definitions.get(call.tool)
    binding = state.bindings.get(call.tool)
    if definition is None or binding is None:
        raise KernelError("trusted_action_not_registered", "调用不属于Gateway目录")
    if (
        call.tool_version != definition.version
        or call.tool_fingerprint != tool_fingerprint(definition)
        or call.effect_class is not definition.effect_class
        or call.requires_approval != definition.requires_approval
    ):
        raise KernelError("trusted_tool_contract_changed", "调用与Gateway Tool合同不一致")
    return binding


def _build_invocation(
    state: AgentActionGatewayState,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    binding: TrustedToolBinding,
) -> CodingActionInvocation:
    """构造这次调用的Router调用请求；是否需要幂等键取自网关目录里的Tool描述。

    计划ID与幂等键的导出算法见`build_agent_action_invocation`。

    Args:
        state: 网关状态。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型的Tool Call。
        binding: 该Tool的绑定。

    Returns:
        计划ID由持久身份确定性导出的调用请求。
    """
    return build_agent_action_invocation(
        thread,
        turn,
        call,
        binding,
        requires_idempotency=state.definitions[call.tool].requires_idempotency,
    )


def _decision_projection(
    approval: TrustedActionApprovalRequestContent,
    route: ActionRouteSnapshot,
    router_record: ApprovalRecord,
) -> TrustedActionApprovalRequestContent:
    """把Router记录的决定写进Session的审批内容：沿用Router的时间戳，请求指纹保持Session的。

    Args:
        approval: Session里的审批请求内容。
        route: 决定生效后的Route投影，其状态写入`route_state`。
        router_record: Router批准检查点里的决定记录。

    Returns:
        更新了`decision`与`route_state`的审批内容副本。
    """
    projected = ApprovalRecord(
        outcome=router_record.outcome,
        actor=router_record.actor,
        reason=router_record.reason,
        request_fingerprint=approval.request_fingerprint,
        decided_at=router_record.decided_at,
    )
    return approval.model_copy(update={"decision": projected, "route_state": route.state})


def _validate_approval(
    state: AgentActionGatewayState,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    approval: TrustedActionApprovalRequestContent,
) -> ActionRouteSnapshot:
    """要求Session的审批内容与调用匹配，并与Router里的计划逐项相同；返回当前Route。

    核对的是计划指纹、Execution指纹、策略ID与版本以及呈现方式：Session里的审批只有在仍指向
    Router的那一份计划时才被承认。

    Args:
        state: 网关状态。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型的Tool Call。
        approval: Session里的审批请求内容。

    Returns:
        通过核对的当前Route投影。

    Raises:
        KernelError: 调用不符合目录（见`_validate_call`）；`approval_mismatch`审批与调用或
            计划不符；`trusted_action_plan_mismatch`计划不是由这次调用导出的；
            `action_route_not_found`计划不存在。
    """
    binding = _validate_call(state, call)
    if not approval_matches(thread, turn, call, approval):
        raise KernelError("approval_mismatch", "Trusted Action审批与调用不匹配")
    route = state.router.status(approval.plan_id)
    _validate_route(route, thread, turn, call, binding)
    plan = route.plan
    if (
        approval.plan_fingerprint != plan.fingerprint
        or approval.execution_fingerprint != plan.execution.fingerprint
        or approval.policy_id != plan.execution.policy.policy_id
        or approval.policy_version != plan.execution.policy.version
        or approval.presentation != state.presentations[call.tool]
    ):
        raise KernelError("approval_mismatch", "Trusted Action审批与Router计划不匹配")
    return route


def _validate_route(
    route: ActionRouteSnapshot,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    binding: TrustedToolBinding,
) -> None:
    """要求Router里的计划就是由这次调用导出的那一份：计划ID、绑定与Tool身份都相符。

    Args:
        route: Router里的Route投影。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型的Tool Call。
        binding: 网关当前的绑定。

    Raises:
        KernelError: `trusted_action_plan_mismatch`，任一项不符。
    """
    plan = route.plan
    if (
        plan.execution.plan_id != trusted_action_invocation_id(thread.thread_id, turn.turn_id, call)
        or plan.binding != binding
        or plan.invocation.tool != call.tool
        or plan.invocation.tool_version != call.tool_version
        or plan.invocation.tool_fingerprint != call.tool_fingerprint
    ):
        raise KernelError("trusted_action_plan_mismatch", "Router计划与Agent调用不匹配")


def _restore_session_decision(
    state: AgentActionGatewayState,
    route: ActionRouteSnapshot,
    approval: TrustedActionApprovalRequestContent,
) -> ActionRouteSnapshot:
    """Session已有决定而Route仍待审批时，把该决定补交给Router；其余情况原样返回Route。

    Args:
        state: 网关状态。
        route: 当前Route投影。
        approval: 已通过核对的Session审批内容。

    Returns:
        补交后的Route投影（`ready`或`denied`）；无需补交时为原`route`。

    Raises:
        KernelError: `approval_conflict`Router已记录不同的决定；其余见`TrustedActionRouter.decide`。
    """
    decision = approval.decision
    if decision is None or route.state != "pending_approval":
        return route
    return state.router.decide(
        approval.plan_id,
        ApprovalDecision(
            outcome=decision.outcome,
            actor=decision.actor,
            reason=decision.reason,
        ),
        decided_at=decision.decided_at,
    )


async def _execute_ready(
    state: AgentActionGatewayState,
    route: ActionRouteSnapshot,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    cancel: CancelToken,
    *,
    origin: Literal["execution", "recovery"],
    approval: TrustedActionApprovalRequestContent | None = None,
) -> ToolResultContent:
    """经Router执行一份就绪的计划，并把结论投影为Tool Result。

    执行在`cancel.run`下运行：本轮被取消时Router的执行Task被取消，Router先提交结论（只读Tool为
    `failed`，写Tool为`unknown`）再结束，随后本函数抛出`TurnCancelled`。

    Args:
        state: 网关状态。
        route: 处于`ready`的Route投影。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型的Tool Call。
        cancel: 本轮的取消令牌。
        origin: 结果来源：`execution`首次执行，`recovery`恢复路径。
        approval: 该调用的审批内容；策略放行、没有审批项时为None。

    Returns:
        终态Tool Result。

    Raises:
        KernelError: 执行前复核失败或输出投影失败。
        TurnCancelled: 本轮被取消。
    """
    cancel.checkpoint()
    outcome = await cancel.run(state.router.execute(route.plan.execution.plan_id))
    route = state.router.status(route.plan.execution.plan_id)
    return await terminal_result(
        state,
        route,
        thread,
        turn,
        call,
        outcome,
        cancel,
        origin=origin,
        approval=approval,
        descriptor=state.definitions.get(call.tool),
    )


async def _reconcile_unknown_route(
    state: AgentActionGatewayState,
    plan_id: UUID,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    cancel: CancelToken,
    *,
    approval: TrustedActionApprovalRequestContent | None,
) -> ToolResultContent:
    """经Router对账一份效果未知的计划，并把对账结论投影为`recovery`来源的Tool Result。

    只调用执行器的`reconcile`，不重新执行；对账仍不能确定时Route留在`unknown`。

    Args:
        state: 网关状态。
        plan_id: 处于`unknown`的计划ID。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型的Tool Call。
        cancel: 本轮的取消令牌；对账在`cancel.run`下运行。
        approval: 该调用的审批内容；没有审批项时为None。

    Returns:
        对账结论的Tool Result。

    Raises:
        KernelError: 对账或投影失败，见`TrustedActionRouter.reconcile`。
        TurnCancelled: 本轮被取消；Route回到`unknown`。
    """
    cancel.checkpoint()
    outcome = await cancel.run(state.router.reconcile(plan_id))
    route = state.router.status(plan_id)
    return await terminal_result(
        state,
        route,
        thread,
        turn,
        call,
        outcome,
        cancel,
        origin="recovery",
        approval=approval,
        descriptor=state.definitions.get(call.tool),
    )


async def _project_status(
    state: AgentActionGatewayState,
    route: ActionRouteSnapshot,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    cancel: CancelToken,
    *,
    origin: Literal["execution", "recovery"],
    approval: TrustedActionApprovalRequestContent | None = None,
    metadata_only_on_rejection: bool = False,
) -> ToolResultContent:
    """把Route已有的终态或未知状态重新投影为Tool Result，不调用执行器。

    结论由最后一条审计事件重建，只有错误码与存档摘要、没有正文；正文能否恢复由`terminal_result`
    按输出Provider与审计摘要决定。被策略或审批拒绝的计划投影为失败。

    Args:
        state: 网关状态。
        route: Route投影，状态须是`denied`、`succeeded`、`failed`、`unknown`或
            `manual_intervention`。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型的Tool Call。
        cancel: 本轮的取消令牌。
        origin: 结果来源：`execution`或`recovery`。
        approval: 该调用的审批内容；没有审批项时为None。
        metadata_only_on_rejection: 为True时，输出保护拒绝公开正文只保留结果元数据（收尾路径使用）。

    Returns:
        重新投影的Tool Result；没有错误码的非成功终态使用错误码`action_failed`。

    Raises:
        KernelError: `trusted_action_not_terminal`Route处于`pending_approval`、`ready`、`running`或
            `reconciling`；投影阶段的错误见`terminal_result`。
    """
    if route.state not in {"denied", "succeeded", "failed", "unknown", "manual_intervention"}:
        raise KernelError("trusted_action_not_terminal", "Trusted Action尚未形成可投影终态")
    event = state.router.events(route.plan.execution.plan_id)[-1]
    outcome_kind = cast(
        Literal["succeeded", "failed", "unknown", "manual_intervention"],
        "failed" if route.state == "denied" else route.state,
    )
    outcome = ActionExecutionOutcome(
        kind=outcome_kind,
        artifact_sha256=event.artifact_sha256,
        external_action_id=route.plan.external_action_id,
        error_code=(event.error_code or "action_failed") if route.state != "succeeded" else None,
    )
    return await terminal_result(
        state,
        route,
        thread,
        turn,
        call,
        outcome,
        cancel,
        origin=origin,
        approval=approval,
        descriptor=state.definitions.get(call.tool),
        metadata_only_on_rejection=metadata_only_on_rejection,
    )
