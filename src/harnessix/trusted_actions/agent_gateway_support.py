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
from harnessix.trusted_actions.legacy_projection import project_legacy_terminal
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
        其中登记过的确定性拒绝（内置补丁与回滚的前置条件不符、Review存档存不下等）会关闭这份
        计划，并作为失败的Tool Result返回给模型。
        """
        ...


@dataclass(frozen=True, slots=True)
class AgentActionGatewayState:
    """Gateway构造后不再变化的Router绑定与呈现配置。"""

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
    """返回网关的Tool描述副本，按名称排序。"""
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
    - 规划或Review阶段出现登记过的确定性拒绝：返回失败的Tool Result；已建立的待审批计划先以
      系统身份拒绝，不留下可再批准的计划。

    规划期间的检查点同时消费宿主上下文的检查与本轮的取消。同一调用重复进入得到同一份计划，
    不会产生第二个效果。

    Raises:
        KernelError: 未被转成Tool Result的规划、Review或输出错误；Route正在执行或对账中时是
            `trusted_action_not_terminal`。
        TurnCancelled: 本轮被取消。
    """

    cancel.checkpoint()
    binding = _validate_call(state, call)
    invocation = _build_invocation(state, thread, turn, call, binding)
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
        if context.checkpoint is not None:
            context.checkpoint()
        cancel.checkpoint()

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
    _validate_route(route, thread, turn, call, binding)
    if route.state == "pending_approval":
        return await _request_approval(state, route, thread, turn, call, binding, cancel)
    if route.state == "ready":
        return await _execute_ready(state, route, thread, turn, call, cancel, origin="execution")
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

    Raises:
        KernelError: 未被转成Tool Result的Review错误。
        TurnCancelled: 本轮被取消。
    """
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
    """先提交Router批准检查点，再返回使用同一时间戳的Session投影。"""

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
    """用Router已有检查点补齐崩溃前未写入的Session决定。"""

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
    """核对Session决定并只经Router执行；UNKNOWN只能执行Reconcile。"""

    _validate_approval(state, thread, turn, call, approval)
    decision = approval.decision
    if decision is None:
        raise KernelError("approval_missing", "Trusted Action执行缺少审批决定")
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
    """观察或核对旧计划；pending/ready不在终结路径中启动副作用。"""

    try:
        binding = _validate_call(state, call)
    except KernelError as error:
        if error.code != "trusted_tool_contract_changed":
            raise
        # 新描述不能重用旧批准；已确认效果只补无正文元数据。
        legacy = project_legacy_terminal(state, thread, turn, call, approval, cancel)
        if legacy is not None:
            return legacy
        raise
    plan_id = trusted_action_invocation_id(thread.thread_id, turn.turn_id, call)
    try:
        route = state.router.status(plan_id)
    except KernelError as error:
        if error.code == "action_route_not_found":
            return unplanned_result(call)
        raise
    terminal_before_recovery = route.state in {"denied", "succeeded", "failed"}
    _validate_route(route, thread, turn, call, binding)
    if approval is not None:
        _validate_approval(state, thread, turn, call, approval)
        route = _restore_session_decision(state, route, approval)
    unstarted = close_unstarted_route(state.router, route, turn, call)
    if unstarted is not None:
        return unstarted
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
    """要求调用属于网关目录，且其版本、指纹、效果类别与审批要求和当前Tool描述相同；返回绑定。"""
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
    """保留原内部调用门面，稳定身份算法只由独立构造器实现。"""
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
    """把Router记录的决定写进Session的审批内容：沿用Router的时间戳，请求指纹保持Session的。"""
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
    """要求Router里的计划就是由这次调用导出的那一份：计划ID、绑定与Tool身份都相符。"""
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
    """Session已有决定而Route仍待审批时，把该决定补交给Router；其余情况原样返回Route。"""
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
    """经Router执行一份就绪的计划，并把结论投影为Tool Result。"""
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
    """经Router对账一份效果未知的计划，并把对账结论投影为`recovery`来源的Tool Result。"""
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
