"""把Router事实投影为Agent看到的审批请求与Tool Result，并控制输出正文何时可以公开。

执行身份可信不等于输出可公开。终态正文进入Tool Result之前要经过：有界预检（大小、深度、节点数
与时限）、与审计事件里的输出摘要一致、Secret保护，以及按Tool来源选定的公开合同。
任何一项不通过，效果事实（Route状态、计划身份）仍如实投影，只是不带正文，或以固定错误码拒绝。

本模块不推进Route：它只读Router，执行与对账由调用方先完成。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import datetime
from functools import partial
from time import monotonic
from typing import Literal, Protocol
from uuid import uuid5

from pydantic import JsonValue

from harnessix.artifacts.contracts import (
    ARTIFACT_OMITTED_KEY,
    ARTIFACT_PROTECTION_LIMIT,
    ARTIFACT_STORAGE_FULL,
)
from harnessix.domain.cancellation import CancelToken, TurnCancelled
from harnessix.domain.errors import AgentFailure, KernelError
from harnessix.domain.host_stall import retry_after_host_stall
from harnessix.domain.models import ApprovalDecision, ToolDescriptor, utc_now
from harnessix.execution.contracts import SecretVersionBinding, canonical_digest
from harnessix.thread.approvals import trusted_action_request_fingerprint
from harnessix.thread.models import (
    Thread,
    ToolCallContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    TrustedActionEffect,
    Turn,
)
from harnessix.thread.trusted_action_contracts import TrustedActionReview
from harnessix.trusted_actions.contracts import (
    STALE_PLAN_CODE,
    ActionAuditEvent,
    ActionExecutionOutcome,
    ActionRouteSnapshot,
)
from harnessix.trusted_actions.output_budget import (
    DEFAULT_OUTPUT_BUDGET,
    ActionOutputBudget,
    bounded_projection,
    projection_checkpointer,
)
from harnessix.trusted_actions.public_errors import (
    PUBLIC_OUTPUT_REJECTIONS,
    sanitize_gateway_exception,
)
from harnessix.trusted_actions.public_outcomes import (
    failure_family,
    normalize_failure_outcome,
    public_success_schema,
    validate_public_projection,
    validate_success_summary,
)
from harnessix.trusted_actions.router import TrustedActionRouter
from harnessix.trusted_actions.sandbox_denial import sandbox_denial_hint


class TrustedActionOutputProvider(Protocol):
    """从受信Owner重建终态正文并发布与审计摘要绑定的Artifact。"""

    async def output(
        self,
        route: ActionRouteSnapshot,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        *,
        expected_output_sha256: str,
        expected_artifact_sha256: str,
        cancel: CancelToken,
    ) -> JsonValue:
        """按审计摘要重建终态正文，发布Artifact，返回带Artifact引用的公开投影。

        返回值须是JSON对象：去掉`artifact`（或表示未存档的键）后的部分，其规范摘要等于
        `expected_output_sha256`；Artifact引用的摘要等于`expected_artifact_sha256`。
        对同一终态重复调用须得到同一结果：投影因宿主卡顿超时后会重做。

        Args:
            route: 已有终态的Route投影。
            thread: 调用所在的Thread。
            turn: 调用所在的Turn。
            call: 模型的Tool Call。
            expected_output_sha256: 审计事件记录的输出摘要。
            expected_artifact_sha256: 审计事件记录的输出存档摘要。
            cancel: 本轮的取消令牌。

        Returns:
            带Artifact引用（或未存档原因）的公开投影JSON对象。
        """
        ...


class SecretOutputProtection(Protocol):
    """宿主注入的公开保护能力；纯接口避免Trusted Actions依赖具体Secret Provider。"""

    def assert_safe(
        self,
        value: JsonValue,
        bindings: Sequence[SecretVersionBinding],
        *,
        checkpoint: Callable[[], None],
    ) -> None:
        """检查即将公开的值不含这些绑定对应的Secret；含有或无法完成检查时抛出异常。

        Args:
            value: 即将进入Tool Result的JSON值。
            bindings: 计划冻结的Secret版本绑定。
            checkpoint: 检查期间调用的取消与期限检查。
        """
        ...

    def close(self) -> None:
        """结束这份保护能力；由声明拥有它的网关在关闭时调用。"""
        ...


class GatewayOutputState(Protocol):
    """输出投影只依赖Router和按Tool冻结的输出Provider。"""

    @property
    def router(self) -> TrustedActionRouter:
        """用于读取审计事件的Router。"""
        ...

    @property
    def outputs(self) -> dict[str, TrustedActionOutputProvider]:
        """按Tool名称配置的输出Provider。"""
        ...

    @property
    def secret_scope(self) -> SecretOutputProtection | None:
        """公开输出前使用的Secret保护能力；未配置时为None。"""
        ...


def build_approval(
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    route: ActionRouteSnapshot,
    review: TrustedActionReview,
    *,
    presentation: Literal["tool", "patch_batch", "process"],
) -> TrustedActionApprovalRequestContent:
    """只投影同一Router计划与Review，不产生批准或执行副作用。

    审批请求的ID由计划ID确定性导出；请求指纹绑定调用、计划指纹、Execution指纹、策略、呈现方式与
    Diff摘要，其中任何一项变化后旧的审批内容都不再匹配。

    Args:
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型的Tool Call。
        route: 处于`pending_approval`的Route投影。
        review: Review Provider给出的内容；没有Provider时为空Review。
        presentation: 呈现方式：`tool`、`patch_batch`（必须带Diff Artifact）或`process`
            （不能带Diff Artifact）。

    Returns:
        `route_state`为`pending_approval`、尚无决定的审批请求内容。

    Raises:
        KernelError: `trusted_action_review_missing`，`patch_batch`呈现没有Diff Artifact；
            `trusted_action_review_invalid`，`process`呈现带了Diff Artifact。
    """

    diff = review.diff_artifact
    if presentation == "patch_batch" and diff is None:
        raise KernelError("trusted_action_review_missing", "Patch审批缺少Diff Artifact")
    if presentation == "process" and diff is not None:
        raise KernelError("trusted_action_review_invalid", "Process审批不能携带Diff Artifact")
    plan = route.plan
    fingerprint = trusted_action_request_fingerprint(
        thread,
        turn,
        call,
        plan_id=plan.execution.plan_id,
        plan_fingerprint=plan.fingerprint,
        execution_fingerprint=plan.execution.fingerprint,
        policy_id=plan.execution.policy.policy_id,
        policy_version=plan.execution.policy.version,
        presentation=presentation,
        diff_sha256=diff.sha256 if diff is not None else None,
    )
    return TrustedActionApprovalRequestContent(
        approval_id=uuid5(plan.execution.plan_id, "harnessix.agent-trusted-action-approval/v1"),
        call_id=call.call_id,
        presentation=presentation,
        plan_id=plan.execution.plan_id,
        plan_fingerprint=plan.fingerprint,
        execution_fingerprint=plan.execution.fingerprint,
        request_fingerprint=fingerprint,
        policy_id=plan.execution.policy.policy_id,
        policy_version=plan.execution.policy.version,
        route_state="pending_approval",
        diff_artifact=diff,
    )


def decision_time(
    approval: TrustedActionApprovalRequestContent, decision: ApprovalDecision
) -> datetime:
    """给出这次决定应记录的时间：Session已有相同决定时沿用它的时间，否则取当前时间。

    Args:
        approval: Session里的审批内容。
        decision: 本次提交的决定。

    Returns:
        带时区的UTC时间。

    Raises:
        KernelError: `approval_conflict`，Session已记录了不同的决定。
    """
    recorded = approval.decision
    if recorded is None:
        return utc_now()
    if (recorded.outcome, recorded.actor, recorded.reason) != (
        decision.outcome,
        decision.actor,
        decision.reason,
    ):
        raise KernelError("approval_conflict", "Session审批已经绑定其他决定")
    return recorded.decided_at


async def terminal_result(
    state: GatewayOutputState,
    route: ActionRouteSnapshot,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    outcome: ActionExecutionOutcome,
    cancel: CancelToken,
    *,
    origin: Literal["execution", "recovery"],
    approval: TrustedActionApprovalRequestContent | None = None,
    descriptor: ToolDescriptor | None = None,
    metadata_only_on_rejection: bool = False,
) -> ToolResultContent:
    """把一次执行、对账或重投影的结论变成Tool Result；正文只有通过全部公开检查才带上。

    - 失败且没有输出存档：只带固定错误码。
    - 该Tool没有输出Provider，或计划已被拒绝：成功的内联正文经有界预检、审计摘要、公开合同与
      Secret检查后带上。
    - 有输出Provider：先要求结论与最后一条审计事件的状态、输出摘要、存档摘要一致，再由Provider
      重建正文并发布Artifact，返回带引用的投影。

    Args:
        state: 提供Router、输出Provider与Secret保护能力。
        route: 当前Route投影。
        thread: 调用所在线程。
        turn: 调用所在轮次。
        call: 模型发出的Tool Call。
        outcome: 执行器的结论，或由审计事件重建的结论。
        cancel: 本轮的取消令牌。
        origin: 结论来自本次执行（`execution`）还是对账恢复（`recovery`）。
        approval: Session里的审批内容；有则把其中的Diff Artifact带进结果。
        descriptor: 当前Tool描述；`custom`来源的成功正文以它声明的公开输出Schema校验。
        metadata_only_on_rejection: 为True时，正文被公开保护拒绝不算失败，返回只有效果元数据的
            结果。用于收尾恢复：效果已经验真，拒绝公开正文不等于效果未知。

    Returns:
        Tool Result。各出口依次是：没有存档的失败只带错误码；无Provider或已拒绝时带检查过的
        内联正文；审计事件没有任何摘要时不带正文；计划绑定了Secret而结论只剩摘要时只带效果
        元数据；Provider投影成功时带公开投影，命令失败的说明换成给模型的英文说明。

    Raises:
        KernelError: `trusted_action_output_mismatch`结论与审计终态不一致，或正文不合公开合同；
            `trusted_action_output_timeout`、`trusted_action_output_limit`超出投影预算；
            Secret保护与Artifact发布的固定拒绝码；其余回调异常归一为
            `trusted_action_output_failed`。
    """

    # 先按公开失败策略归一结论；允许暂不带正文的成功结论（正文由Provider重建）。
    outcome = normalize_failure_outcome(route.plan, outcome, stage=None, allow_pending_output=True)
    provider = state.outputs.get(call.tool)
    # 本函数的每个出口都用同一Route、Tool Call、`origin`与`approval`生成Tool Result，只有结论不同。
    build_result_for = partial(build_result, route, call, origin=origin, approval=approval)
    is_failure_without_archive = outcome.kind != "succeeded" and outcome.artifact_sha256 is None
    if is_failure_without_archive:
        return build_result_for(outcome)
    if provider is None or route.state == "denied":
        return build_result_for(
            await _project_inline_outcome(state, route, outcome, cancel, descriptor)
        )
    # 有Provider：以最后一条审计事件为准核对结论，再由Provider重建正文。
    event = state.router.events(route.plan.execution.plan_id)[-1]
    if event.output_sha256 is None and event.artifact_sha256 is None:
        return build_result_for(outcome)
    output_sha256, artifact_sha256 = _validate_audit_digests(route, outcome, event)
    if outcome.output is None and route.plan.execution.secrets:
        # 历史Hash不能证明原Secret值；只恢复已验真的效果元数据，不授予工件或正文。
        return build_result_for(outcome.model_copy(update={"artifact_sha256": None}))
    try:
        # 投影按审计终态重建同一份输出，再次发布同一Artifact返回已有收据：
        # 卡顿超时可以重做（ADR 0177）。
        projected = await retry_after_host_stall(
            partial(
                _project_output,
                provider,
                route,
                thread,
                turn,
                call,
                outcome,
                cancel,
                output_sha256=output_sha256,
                artifact_sha256=artifact_sha256,
                descriptor=descriptor,
                secret_scope=getattr(state, "secret_scope", None),
            ),
            stalled=_is_projection_timeout,
            token=cancel,
        )
    except KernelError as error:
        if not metadata_only_on_rejection or error.code not in PUBLIC_OUTPUT_REJECTIONS:
            raise
        # 原Router终态和双Hash已在上方验真；拒绝正文不等于效果未知，也不能再次执行。
        return build_result_for(
            outcome.model_copy(update={"output": None, "artifact_sha256": None})
        )
    result = build_result_for(outcome.model_copy(update={"output": projected}))
    return _process_failure_feedback(route, result)


async def _project_inline_outcome(
    state: GatewayOutputState,
    route: ActionRouteSnapshot,
    outcome: ActionExecutionOutcome,
    cancel: CancelToken,
    descriptor: ToolDescriptor | None,
) -> ActionExecutionOutcome:
    """在该Tool没有输出Provider、或计划已被拒绝时，给出要投影的结论。

    只有带正文的成功结论需要检查：正文经`_inline_success`的有界预检、审计摘要核对、正式摘要
    校验与Secret检查后保留；失败结论与没有正文的成功结论原样返回。检查因宿主卡顿抛出
    `trusted_action_output_timeout`时，由`retry_after_host_stall`重做（ADR 0177）。

    Args:
        state: 提供Router与Secret保护能力。
        route: 当前Route投影。
        outcome: 归一后的结论。
        cancel: 本轮的取消令牌。
        descriptor: 当前Tool描述；`custom`来源的成功正文以它声明的Schema校验。

    Returns:
        通过检查、正文换成有界副本的结论；无需检查时为原结论。

    Raises:
        KernelError: 见`_inline_success`；重做仍超时时为`trusted_action_output_timeout`。
        TurnCancelled: 本轮被取消。
    """
    if outcome.kind != "succeeded" or outcome.output is None:
        return outcome
    return await retry_after_host_stall(
        partial(_inline_success, state, route, outcome, cancel, descriptor),
        stalled=_is_projection_timeout,
        token=cancel,
    )


def _validate_audit_digests(
    route: ActionRouteSnapshot, outcome: ActionExecutionOutcome, event: ActionAuditEvent
) -> tuple[str, str]:
    """核对结论与最后一条审计事件一致，返回审计记录的输出摘要与存档摘要。

    一致指：事件的目标状态就是当前Route状态，两个摘要都已记录，结论的存档摘要相同，
    结论带正文时正文的规范摘要也相同。

    Args:
        route: 当前Route投影。
        outcome: 归一后的结论。
        event: 该计划最后一条审计事件。

    Returns:
        (审计记录的输出摘要, 审计记录的存档摘要)。

    Raises:
        KernelError: `trusted_action_output_mismatch`，任何一项不一致。
    """
    if (
        event.to_state != route.state
        or event.output_sha256 is None
        or event.artifact_sha256 is None
        or outcome.artifact_sha256 != event.artifact_sha256
        or (outcome.output is not None and canonical_digest(outcome.output) != event.output_sha256)
    ):
        raise KernelError("trusted_action_output_mismatch", "Action输出与Router审计终态不匹配")
    return event.output_sha256, event.artifact_sha256


def _is_projection_timeout(error: Exception) -> bool:
    """判断异常是否是输出投影超时；`retry_after_host_stall`据此决定是否按宿主卡顿重做。

    Args:
        error: 投影抛出的异常。

    Returns:
        错误码为`trusted_action_output_timeout`的`KernelError`时为True。
    """
    return isinstance(error, KernelError) and error.code == "trusted_action_output_timeout"


# 超时终止的命令没有跑完：复合命令里排在后面的部分（恢复现场、清理）从未执行，
# 模型若按“整条命令已结束”继续，会在中间状态上工作。只陈述这一通用事实，不识别具体命令。
_PROCESS_TIMEOUT_FEEDBACK = (
    "The command reached the time limit and was terminated, so it did not finish. Any part of "
    "a compound command that had not started yet (for example after ';' or '&&') never ran. "
    "Check the state the command left behind before you continue."
)
# 带diagnostic_preview的Process输出版本；产品只写这一版（ADR 0200删除了v1～v3）。
_PREVIEW_VERSION = "trusted-process-output/v4"


def _process_failure_feedback(
    route: ActionRouteSnapshot, result: ToolResultContent
) -> ToolResultContent:
    """把命令的超时与非零退出换成给模型的英文说明；界面按错误码显示固定文案，不读这段文字。

    只消费刚通过Owner、审计Hash、Secret及DTO验证的投影；不复制日志正文。

    只处理Process族、结果为`failed`的情况：`process_timeout`换成`_PROCESS_TIMEOUT_FEEDBACK`；
    `process_nonzero_exit`换成`_nonzero_exit_feedback`的说明，沙箱拦截迹象明显时再追加
    `SANDBOX_DENIAL_HINT`。错误码、输出与效果证据不变。

    Args:
        route: 当前Route投影，用于判定来源族与Sandbox级别。
        result: 已生成的Tool Result。

    Returns:
        错误说明被替换后的结果副本；不适用时为原`result`。
    """
    error = result.error
    if failure_family(route.plan) != "process" or result.outcome != "failed" or error is None:
        return result
    message = (
        _PROCESS_TIMEOUT_FEEDBACK
        if error.code == "process_timeout"
        else _nonzero_exit_feedback(result.output)
        if error.code == "process_nonzero_exit"
        else None
    )
    if message is None:
        return result
    if error.code == "process_nonzero_exit":
        hint = sandbox_denial_hint(route.plan, result.output)
        message = message if hint is None else f"{message} {hint}"
    return result.model_copy(update={"error": error.model_copy(update={"message": message})})


def _nonzero_exit_feedback(output: JsonValue) -> str | None:
    """说明命令确实运行过，以及预览是否已是全部输出；输出不是v4（例如没有输出）时不给说明。

    三种说明：输出完整且两路预览都可显示、未截断时，告诉模型不必再读Artifact；完整输出因存储
    已满或保护检查做不完而没有保存时，说明原因并建议缩小输出重跑；其余情况建议按引用分页读取。

    Args:
        output: 已通过公开合同校验的Process输出投影。

    Returns:
        英文说明；输出不是带`diagnostic_preview`的v4时为None。
    """
    if not isinstance(output, dict) or output.get("version") != _PREVIEW_VERSION:
        return None
    preview = output["diagnostic_preview"]
    assert isinstance(preview, dict)
    # 两路预览都能显示且没有截断时，预览就是全部输出。
    visible = all(
        isinstance(stream, dict) and stream["text"] is not None and not stream["truncated"]
        for stream in (preview["stdout"], preview["stderr"])
    )
    unsaved = _NOT_SAVED_BECAUSE.get(str(output.get(ARTIFACT_OMITTED_KEY)))
    return "The command ran and exited with a non-zero status; this is not a launch failure. " + (
        "diagnostic_preview shows the complete stdout and stderr, so do not read the artifact "
        "for the same output."
        if output["complete"] and visible
        else "diagnostic_preview is incomplete or cannot be displayed, and the full output was "
        f"not saved because {unsaved}; rerun the command with narrower output if you need more "
        "of it."
        if unsaved is not None
        else "diagnostic_preview is incomplete or cannot be displayed; read the referenced "
        "artifact in bounded pages if you need more of the output."
    )


# 完整输出没有保存的原因（ADR 0163、0174），值已由公开投影合同限定。
_NOT_SAVED_BECAUSE = {
    ARTIFACT_STORAGE_FULL: "artifact storage is full",
    ARTIFACT_PROTECTION_LIMIT: "it was too large to check for protected values",
}


async def _inline_success(
    state: GatewayOutputState,
    route: ActionRouteSnapshot,
    outcome: ActionExecutionOutcome,
    cancel: CancelToken,
    descriptor: ToolDescriptor | None,
) -> ActionExecutionOutcome:
    """检查没有输出Provider的成功正文能否公开；不改写已确认的效果。

    流程（共用`DEFAULT_OUTPUT_BUDGET.timeout_seconds`秒的时限）：
    1. 有界预检并复制正文；
    2. 要求最后一条审计事件的目标状态等于Route状态，且正文摘要等于事件记录的输出摘要；
    3. 按来源族的公开合同校验成功摘要；
    4. Secret检查（计划绑定了Secret而没有保护能力时拒绝）。

    Args:
        state: 提供Router与Secret保护能力。
        route: 当前Route投影。
        outcome: 带正文的成功结论。
        cancel: 本轮的取消令牌。
        descriptor: 当前Tool描述。

    Returns:
        正文换成有界副本的结论。

    Raises:
        KernelError: 时限到达时为`trusted_action_output_timeout`；其余异常经
            `sanitize_gateway_exception(stage="output")`归一，例如
            `trusted_action_output_mismatch`、`trusted_action_secret_unavailable`。
        TurnCancelled: 本轮被取消。
    """

    budget = DEFAULT_OUTPUT_BUDGET
    # 处理期限（单调时钟秒），供同步步骤的检查点使用；`asyncio.timeout`约束异步等待。
    deadline = monotonic() + budget.timeout_seconds
    checkpoint = projection_checkpointer(cancel, deadline)
    try:
        async with asyncio.timeout(budget.timeout_seconds) as timer:
            await asyncio.sleep(0)
            projected = bounded_projection(
                outcome.output, budget=budget, cancel=cancel, deadline=deadline
            )
            event = state.router.events(route.plan.execution.plan_id)[-1]
            if event.to_state != route.state or canonical_digest(projected) != event.output_sha256:
                raise KernelError("trusted_action_output_mismatch", "Action输出与审计终态不匹配")
            validate_success_summary(
                route.plan,
                projected,
                descriptor=descriptor,
                checkpoint=checkpoint,
            )
            _check_secret_output(
                getattr(state, "secret_scope", None),
                route,
                projected,
                checkpoint,
            )
            checkpoint()
            await asyncio.sleep(0)
            checkpoint()
            return outcome.model_copy(update={"output": projected})
    except TurnCancelled:
        raise
    except TimeoutError as error:
        if timer.expired():
            raise KernelError("trusted_action_output_timeout", "Action输出投影超时") from None
        raise sanitize_gateway_exception(error, stage="output") from None
    except Exception as error:
        raise sanitize_gateway_exception(error, stage="output") from None


async def _project_output(
    provider: TrustedActionOutputProvider,
    route: ActionRouteSnapshot,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    outcome: ActionExecutionOutcome,
    cancel: CancelToken,
    *,
    output_sha256: str,
    artifact_sha256: str,
    descriptor: ToolDescriptor | None,
    secret_scope: SecretOutputProtection | None,
) -> JsonValue:
    """回调、序列化及正式合同共用投影时限；不改写已持久化的动作事实。

    步骤：
    1. `_validate_output_before_publication`在Owner发布Artifact之前检查结论自带的正文。
    2. Owner按审计摘要重建正文并发布Artifact。
    3. 对重建值做有界预检与Secret检查，再由`validate_public_projection`核对公开合同与两个摘要。

    全部步骤共用`DEFAULT_OUTPUT_BUDGET.timeout_seconds`秒的时限：超时抛出
    `trusted_action_output_timeout`；本轮取消（`TurnCancelled`）原样传出；其余异常经
    `sanitize_gateway_exception`归一为固定错误码。

    Args:
        provider: 该Tool的输出Provider。
        route: 当前Route投影。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型的Tool Call。
        outcome: 归一后的结论；恢复路径上可能不带正文。
        cancel: 本轮的取消令牌。
        output_sha256: 审计事件记录的输出摘要。
        artifact_sha256: 审计事件记录的存档摘要。
        descriptor: 当前Tool描述。
        secret_scope: Secret保护能力；None时计划绑定了Secret即拒绝。

    Returns:
        通过全部检查的公开投影（有界副本）。

    Raises:
        KernelError: 见上文。
        TurnCancelled: 本轮被取消。
    """

    budget = DEFAULT_OUTPUT_BUDGET
    deadline = monotonic() + budget.timeout_seconds
    checkpoint = projection_checkpointer(cancel, deadline)
    try:
        async with asyncio.timeout(budget.timeout_seconds) as timer:
            await asyncio.sleep(0)
            _validate_output_before_publication(
                route, outcome, descriptor, secret_scope, budget, cancel, deadline, checkpoint
            )
            raw = await cancel.run(
                provider.output(
                    route,
                    thread,
                    turn,
                    call,
                    expected_output_sha256=output_sha256,
                    expected_artifact_sha256=artifact_sha256,
                    cancel=cancel,
                )
            )
            projected = bounded_projection(raw, budget=budget, cancel=cancel, deadline=deadline)
            _check_secret_output(secret_scope, route, projected, checkpoint)
            validate_public_projection(
                route.plan,
                outcome,
                projected,
                expected_output_sha256=output_sha256,
                expected_artifact_sha256=artifact_sha256,
                descriptor=descriptor,
                checkpoint=checkpoint,
            )
            checkpoint()
            return projected
    except TurnCancelled:
        raise
    except TimeoutError as error:
        if timer.expired():
            raise KernelError("trusted_action_output_timeout", "Action输出投影超时") from None
        raise sanitize_gateway_exception(error, stage="output") from None
    except Exception as error:
        raise sanitize_gateway_exception(error, stage="output") from None


def _validate_output_before_publication(
    route: ActionRouteSnapshot,
    outcome: ActionExecutionOutcome,
    descriptor: ToolDescriptor | None,
    secret_scope: SecretOutputProtection | None,
    budget: ActionOutputBudget,
    cancel: CancelToken,
    deadline: float,
    checkpoint: Callable[[], None],
) -> None:
    """在Owner发布Artifact之前，检查结论自带的正文能否公开。

    任一检查不通过即抛出`KernelError`，调用方不再调用Owner，因此不会发布Artifact。

    Args:
        route: 当前Route投影。
        outcome: 归一后的结论。
        descriptor: 当前Tool描述。
        secret_scope: Secret保护能力；None表示没有。
        budget: 输出预算。
        cancel: 本轮的取消令牌。
        deadline: 处理期限，`time.monotonic()`时钟上的秒数。
        checkpoint: 取消与期限检查。

    Raises:
        KernelError: `trusted_action_secret_unavailable`，计划绑定了Secret而结论只剩Hash；
            公开合同缺失、预算超限、Secret检查或正式摘要校验的固定拒绝码。
    """
    if outcome.output is None and route.plan.execution.secrets:
        # 只有Hash的旧正文无法证明原Secret值；在Owner发布前拒绝恢复正文。
        raise KernelError("trusted_action_secret_unavailable", "Action输出缺少匹配的Secret保护能力")
    if outcome.kind == "succeeded":
        # 即使恢复没有原正文，也不允许无公开合同的Owner先发布工件。
        public_success_schema(route.plan, descriptor)
    if outcome.output is None:
        # 结论不带正文（恢复路径）时这里没有可检查的正文；`_project_output`在Owner重建正文
        # 之后检查重建值。
        return
    # 结论自带正文：先做有界预检与Secret检查，成功结论再校验正式摘要。
    preview = bounded_projection(outcome.output, budget=budget, cancel=cancel, deadline=deadline)
    _check_secret_output(secret_scope, route, preview, checkpoint)
    if outcome.kind == "succeeded":
        validate_success_summary(route.plan, preview, descriptor=descriptor, checkpoint=checkpoint)
    checkpoint()


def _check_secret_output(
    scope: SecretOutputProtection | None,
    route: ActionRouteSnapshot,
    value: JsonValue,
    checkpoint: Callable[[], None],
) -> None:
    """检查即将公开的值不含计划绑定的Secret；计划绑定了Secret而没有保护能力时拒绝。

    配置了保护能力时由它扫描（检查对象的键和值）；没有配置且计划不绑定Secret时直接通过。

    Args:
        scope: Secret保护能力；None表示没有配置。
        route: 当前Route投影，提供计划冻结的Secret版本绑定。
        value: 即将公开的JSON值。
        checkpoint: 取消与期限检查，检查前后各调用一次。

    Raises:
        KernelError: `trusted_action_secret_unavailable`，绑定了Secret却没有保护能力；保护能力
            发现泄漏或无法完成检查时抛出的错误。
    """
    checkpoint()
    if scope is not None:
        scope.assert_safe(value, route.plan.execution.secrets, checkpoint=checkpoint)
    elif route.plan.execution.secrets:
        raise KernelError("trusted_action_secret_unavailable", "Action输出缺少匹配的Secret保护能力")
    checkpoint()


# 只登记含义固定的失败码，说明是固定文字；其余失败沿用通用说明，不拼接任何执行正文。
# 第一项由内核自身产生。`skill_*`各项是Skill来源在执行阶段公开的失败码
# （`public_outcomes._SKILL_EXECUTE`的一部分），说明是写给模型的英文，结构为“发现了什么；
# 下一步怎么做”（ADR 0129的写法，与Skill清单的英文导言一致）。没有这些说明时模型只能看到通用
# 说明，被问到失败原因时会把它原样写进给用户的回答。用户界面不显示这些英文，按错误码另有中文
# 原因（`product_ui/tool_summary._ERRORS`）。
# 说明会留在对话历史里，重新启动后继续这段对话的模型也会读到，而它看不出Harnessix已经重启过。
# 所以说明只讲“重启之前”的情况，不写“不要重试”这类无条件的禁止：2026-12-06的Windows复测里，
# 用户重启后明确要求重新读取，模型仍按旧说明拒绝调用。
_FAILURE_MESSAGES = {
    STALE_PLAN_CODE: (
        "批准后、执行前工作区发生了变化，本次操作没有执行，没有产生任何改动；"
        "请按当前内容重新发起这次操作（需要再次审批）"
    ),
    "skill_not_found": (
        "No installed skill has this name. Use a name exactly as it appears in the installed "
        "skills list. A skill added after Harnessix started appears in that list only after "
        "Harnessix is restarted."
    ),
    "skill_name_conflict": (
        "More than one installed skill has this name; they are listed with a user/ or workspace/ "
        "prefix. If the user has not said which one to use, ask the user to choose and wait for "
        "the answer, then call again with the chosen name (for example user/<name> or "
        "workspace/<name>)."
    ),
    "skill_content_changed": (
        "The skill file was modified on disk after Harnessix started, so its new content cannot "
        "be loaded until Harnessix is restarted; calling again before a restart gives the same "
        "result. Tell the user to restart Harnessix. After a restart, skill.load returns the new "
        "content."
    ),
    "skill_resource_not_found": (
        "This skill has no such resource file, or the file is not offered to the agent. Use a "
        "path from the resources list returned by skill.load."
    ),
    "skill_resource_path_denied": (
        "This path cannot be read as a skill resource: credential-like files and paths outside "
        "the skill directory are never offered. Use a path from the resources list returned by "
        "skill.load."
    ),
    "skill_resource_limit": (
        "The resource file is larger than 64 KiB, or the skill has more than 64 resource files, "
        "so it cannot be read with skill.read_resource."
    ),
    "skill_resource_invalid_utf8": (
        "The resource file is not UTF-8 text, so it cannot be read with skill.read_resource."
    ),
}


def build_result(
    route: ActionRouteSnapshot,
    call: ToolCallContent,
    outcome: ActionExecutionOutcome,
    *,
    origin: Literal["execution", "recovery"],
    approval: TrustedActionApprovalRequestContent | None = None,
) -> ToolResultContent:
    """生成不泄漏审计正文的稳定Agent结果投影。

    非成功结论只带错误码与固定文案。`manual_intervention`在Tool Result里呈现为`unknown`，
    原状态保留在`trusted_action.state`里。

    Args:
        route: 当前Route投影，提供计划ID与指纹。
        call: 模型的Tool Call。
        outcome: 要投影的结论；其`output`原样进入结果，调用方负责先完成公开检查。
        origin: 结果来源：`execution`或`recovery`。
        approval: 审批内容；有则带上其中的Diff Artifact引用。

    Returns:
        Tool Result：`outcome`取结论种类（`manual_intervention`为`unknown`）；非成功时
        `error`的错误码取结论的错误码（缺省`trusted_action_failed`），文案取
        `_FAILURE_MESSAGES`或通用文案。
    """

    state = outcome.kind
    error = None
    if state != "succeeded":
        code = outcome.error_code or "trusted_action_failed"
        error = AgentFailure(
            code=code,
            message=_FAILURE_MESSAGES.get(code, "Trusted Action未成功；详细事实请查询审计记录"),
        )
    effect = TrustedActionEffect(
        plan_id=route.plan.execution.plan_id,
        plan_fingerprint=route.plan.fingerprint,
        state=state,
        origin=origin,
        artifact_sha256=outcome.artifact_sha256,
    )
    return ToolResultContent(
        call_id=call.call_id,
        outcome="unknown" if state == "manual_intervention" else state,
        output=outcome.output,
        error=error,
        action_id=effect.plan_id,
        trusted_action=effect,
        diff_artifact=approval.diff_artifact if approval is not None else None,
    )
