"""工具执行：按持久调用顺序执行一个模型步骤留下的工具调用，把每个结果校验、检查后落账。

`ToolCallExecutor`承担`AgentRuntime`原先内联的这部分流程：可并行的只读前缀整批执行；计划更新由内核
原子发布；`ask_user`调用落为持久提问并等待回答；Trusted Action与需审批的只读调用先过审批关口（请求
审批、等待决定或消费已落盘的决定）；其余调用分派到工具入口执行；结果校验形状与大小、做公开输出
检查、发布Artifact正文后提交。结果未知或整组补丁运行没有正常完成时，模型循环停止。

本模块不负责：决定调用是否发布（`ModelSampler`）、审批的答复与过期（`AgentRuntime.reply_approval`）、
Trusted Action的准备与执行细节（`trusted_action_runtime`模块）、Turn终结时为未结算调用补结果
（`TurnFinisher`），也不选择向模型展示哪些工具（`ToolCatalog`）。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from uuid import UUID, uuid5

from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.planning import UPDATE_PLAN_TOOL, execute_plan_update
from harnessix.agent.ports import ModelToolCallAdmission, ModelToolView
from harnessix.agent.runtime_configuration import ensure_approval_runtime
from harnessix.agent.runtime_recovery import consume_decided_approval
from harnessix.agent.session_baseline import MARKED_GIT_TOOLS, mark_pre_existing, recorded_baseline
from harnessix.agent.tool_catalog import ToolCatalog
from harnessix.agent.tool_result_protection import protect_tool_result, validate_tool_result
from harnessix.agent.trusted_action_runtime import (
    TrustedActionSessionRuntime,
    action_owned,
    execute_trusted_action,
    prepare_trusted_action,
)
from harnessix.artifacts.contracts import ArtifactToolResult
from harnessix.domain.cancellation import CancelToken, TurnCancelled
from harnessix.domain.errors import KernelError
from harnessix.domain.ids import new_id
from harnessix.domain.models import ApprovalOutcome, EffectClass
from harnessix.thread.approvals import (
    approval_for,
    approval_matches,
    request_fingerprint,
    with_rejection_reason,
)
from harnessix.thread.execution_scope import ToolExecutionScope
from harnessix.thread.models import (
    AgentFailure,
    ApprovalContent,
    ApprovalRequestContent,
    AskUserInput,
    Item,
    ItemFinished,
    ItemStarted,
    ItemStatus,
    QuestionAnswerContent,
    QuestionRequestContent,
    Thread,
    ToolCallContent,
    ToolResultContent,
    Turn,
    TurnStateChanged,
    TurnStatus,
)
from harnessix.thread.reducer import get_turn, pending_calls
from harnessix.thread.tool_rejections import rejection_result


@dataclass(frozen=True, slots=True)
class _ApprovalGatePassed:
    """审批关口放行一个调用时交回给调用方的状态。

    由`ToolCallExecutor._apply_approval_gate`及其步骤创建，`execute_calls`读取后即丢弃。

    Attributes:
        thread: 关口处理之后的最新 Thread 投影（消费审批决定时会提交状态迁移）。
        turn: 关口处理之后的最新 Turn 投影。
        result_without_execution: 不为 None 时，调用方直接记录这条结果而不执行调用（视图拒绝、
            Trusted Action 准备直接给出结果、`ask_user`参数无效）；None 表示按正常路径执行。
        is_user_rejected: 为 True 时，用户拒绝了这次普通调用，调用方记录`approval_rejected`失败
            结果；Trusted Action 的拒绝由其协调器在执行时处理，这里总是 False。
    """

    thread: Thread
    turn: Turn
    result_without_execution: ToolResultContent | None
    is_user_rejected: bool


def _approval_rejected_result(call: ToolCallContent) -> ToolResultContent:
    """构造用户拒绝调用时记录的失败结果（`approval_rejected`）；拒绝原因由`with_rejection_reason`另行附上。

    Args:
        call: 被用户拒绝的调用。

    Returns:
        同一`call_id`、`outcome`为`failed`、错误码`approval_rejected`的结果。
    """
    return ToolResultContent(
        call_id=call.call_id,
        outcome="failed",
        error=AgentFailure(code="approval_rejected", message="用户拒绝了工具调用"),
    )


def _require_continuable_result(result: ToolResultContent) -> None:
    """核对一条已记录的结果允许模型循环继续；不允许时抛错，停止调度后续调用。

    已经归因的补丁效果仍保留在已提交的结果里，本函数只决定不再继续调度。

    Args:
        result: 刚刚记录到 Session 的结果（可能已被公开保护替换）。

    Raises:
        KernelError: `uncertain_effect`，结果为`unknown`；`patch_timeout`，整组补丁运行超时停止；
            `patch_batch_failed`，整组补丁运行以`cancelled`、`completed`、`timeout`之外的原因停止。
        TurnCancelled: 整组补丁运行因取消而停止。
    """
    if result.outcome == "unknown":
        raise KernelError("uncertain_effect", "工具结果未知，禁止继续模型循环")
    if result.patch_batch is not None and result.patch_batch.execution is not None:
        stop_reason = result.patch_batch.execution.run.stop_reason
        if stop_reason == "cancelled":
            raise TurnCancelled
        if stop_reason != "completed":
            raise KernelError(
                "patch_timeout" if stop_reason == "timeout" else "patch_batch_failed",
                "整组运行未正常完成；已归因效果仍保留",
            )


def _has_published_question(turn: Turn, call: ToolCallContent) -> bool:
    """判断`call`的提问是否已经落盘；已落盘时同时核对提问的持久状态完整。

    提问状态完整的条件：同一调用恰有一个提问Item，它已完成，且还没有回答。回答与对应的Tool
    Result在`reply_question`里同一批提交，因此只有回答而没有Tool Result说明持久状态已损坏。

    Args:
        turn: 调用所在的 Turn 投影。
        call: `ask_user`调用。

    Returns:
        已有状态完整的提问时为True；还没有提问时为False。

    Raises:
        KernelError: `question_projection_mismatch`，同一调用有多个提问、提问未完成，或已有回答。
    """
    questions = [
        item
        for item in turn.items
        if isinstance(item.content, QuestionRequestContent) and item.content.call_id == call.call_id
    ]
    if not questions:
        return False
    if len(questions) != 1 or questions[0].status != ItemStatus.COMPLETED:
        raise KernelError("question_projection_mismatch", "提问持久状态损坏")
    answers = [
        item
        for item in turn.items
        if isinstance(item.content, QuestionAnswerContent) and item.content.call_id == call.call_id
    ]
    if answers:
        raise KernelError("question_projection_mismatch", "回答缺少原子Tool Result")
    return True


def _parse_question_arguments(call: ToolCallContent) -> AskUserInput | None:
    """按`AskUserInput`契约解析`ask_user`调用的参数；参数无法序列化或不符合契约时返回None。

    参数先以紧凑JSON（不转义非ASCII字符，拒绝`NaN`与无穷大）序列化，再按契约解析。

    Args:
        call: `ask_user`调用。

    Returns:
        解析得到的提问参数；参数无法序列化或不符合契约时为 None。
    """
    try:
        return AskUserInput.model_validate_json(
            json.dumps(
                call.arguments,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            )
        )
    except (TypeError, ValueError):
        return None


def _check_call_admission(
    view: ModelToolView | None, turn: Turn, call: ToolCallContent
) -> ToolResultContent | None:
    """询问宿主工具视图是否准入该调用；视图拒绝时返回可纠正的失败结果。

    视图拒绝的调用以失败结果结束：不请求审批、不准备Trusted Action、不执行。只有宿主工具视图
    实现了`ModelToolCallAdmission`时才询问，否则一律准入。

    Args:
        view: 宿主注入的模型工具视图；None 或未实现准入能力时一律准入。
        turn: 调用所在的 Turn 投影，交给视图判断。
        call: 第一次到达审批关口的调用。

    Returns:
        视图拒绝时的失败结果（错误取自视图）；准入时为None。

    Raises:
        KernelError: `model_tool_view_invalid`，视图返回的拒绝不是`AgentFailure`。
    """
    if not isinstance(view, ModelToolCallAdmission):
        return None
    failure = view.admit_call(turn, call)
    if failure is None:
        return None
    if not isinstance(failure, AgentFailure):
        raise KernelError("model_tool_view_invalid", "模型工具视图的调用准入结果无效")
    return ToolResultContent(call_id=call.call_id, outcome="failed", error=failure)


def _select_parallel_read_prefix(
    calls: Sequence[ToolCallContent],
    catalog: ToolCatalog,
    trusted_actions: TrustedActionSessionRuntime | None,
    max_parallel_tools: int,
) -> tuple[ToolCallContent, ...]:
    """从第一个待执行调用起选出可以并行执行的只读前缀，遇到第一个不满足条件的调用即停止。

    条件：工具已注册；登记的效果与调用的效果都是`READ_ONLY`；调用不需要审批；工具声明
    `supports_parallel_calls`；调用不属于Trusted Action。前缀至多包含`max_parallel_tools`个
    调用，每个选中的调用先核对工具契约。前缀只有 1 个调用时，调用方按串行处理它。

    Args:
        calls: Turn 的待执行调用，按持久顺序排列。
        catalog: 工具目录，提供登记的契约与契约核对。
        trusted_actions: Trusted Action 协调器；None 表示没有配置。归它所有的调用是串行屏障。
        max_parallel_tools: 一批并行的调用数上限（`RuntimeOptions.max_parallel_tools`，1 到 16）。

    Returns:
        可并行的只读前缀，可能为空；顺序与`calls`相同。

    Raises:
        KernelError: `tool_contract_changed`，选中的调用登记时的契约已与当前注册不同。
    """
    selected: list[ToolCallContent] = []
    for call in calls:
        if len(selected) == max_parallel_tools:
            break
        definition = catalog.definitions.get(call.tool)
        if (
            definition is None
            or definition.effect_class is not EffectClass.READ_ONLY
            or call.effect_class is not EffectClass.READ_ONLY
            or call.requires_approval
            or not definition.supports_parallel_calls
            or action_owned(trusted_actions, call)
        ):
            break
        catalog.validate_contract(call)
        selected.append(call)
    return tuple(selected)


def _unwrap_parallel_outcomes(
    outcomes: Sequence[ToolResultContent | ArtifactToolResult | BaseException],
) -> tuple[ToolResultContent | ArtifactToolResult, ...]:
    """按调用顺序取出并行只读调用的结果；遇到第一个异常（包括取消）就把它原样抛出。

    Args:
        outcomes: `asyncio.gather(..., return_exceptions=True)`的结果，与调用一一对应。

    Returns:
        全部调用都成功时，按调用顺序排列的结果。

    Raises:
        BaseException: 按调用顺序第一个是异常的元素，原样抛出；被本模块主动取消的兄弟子 Task
            对应`asyncio.CancelledError`。
    """
    results: list[ToolResultContent | ArtifactToolResult] = []
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
        results.append(outcome)
    return tuple(results)


class ToolCallExecutor:
    """执行一个模型步骤留下的待执行工具调用，并把每个结果落账。

    生命周期：`AgentRuntime.__init__`创建一个实例，实例随Runtime存续。
    所有权：本类没有自己的状态。哪些调用待执行、审批进行到哪一步、提问是否已有回答，全部从Turn的
    持久Item判断，因此恢复与重入不会重复执行同一个调用。工具入口、Trusted Action协调器与Artifact
    发布器由`KernelServices`提供，本类只调用它们。
    并发：同一Turn的调用由驱动该Turn的单个Task执行；只读前缀里的调用在该Task派生的子Task中并行
    执行，结果仍按Provider给出的顺序逐个提交。提交方法在内部取Thread锁，调用方在调用本类任何方法时
    不得已持有该Thread的锁。
    """

    def __init__(self, services: KernelServices) -> None:
        """记下共用依赖。

        Args:
            services: 本 Runtime 的共用端口与提交方法；本类通过它读取 Session、调用工具入口、
                提交事件与核对工具契约。
        """
        self._services = services

    async def execute_calls(
        self,
        thread_id: UUID,
        turn_id: UUID,
        token: CancelToken,
    ) -> Turn | None:
        """按持久调用顺序执行Tool；只读前缀可并行，写入及未知效果保持串行。

        步骤：
        1. 读取Turn的待执行调用。可并行的只读前缀（见`_select_parallel_read_prefix`）多于 1 个
           调用时，整批并行执行并按顺序记录结果（`_execute_and_record_parallel_reads`），然后从
           第 1 步重新开始。
        2. 否则逐个处理待执行调用：
           a. 开启计划能力且调用`update_plan`时，由内核原子发布计划，继续下一个调用。
           b. 开启提问能力且调用`ask_user`时，落为持久提问（`_publish_question`）；提问已存在或
              刚提交时返回该Turn（停在`waiting_input`），参数无效时以失败结果代替执行。
           c. 过审批关口（`_apply_approval_gate`）；需要等待审批时返回该Turn
              （停在`waiting_approval`）。
           d. 执行调用（或以关口给出的结果、用户拒绝的失败结果代替执行），附上拒绝原因，记录结果。
           e. 核对结果允许继续（`_require_continuable_result`）。
        3. 所有调用都有结果时返回None，由`AgentRuntime._drive`进入下一模型步骤。

        每个调用开始、执行前和记录前都检查取消令牌。任一步抛错时，已经提交的结果保留，剩余
        调用由Turn终结时按终态补结果（`TurnFinisher.finish`）。

        Args:
            thread_id: 调用所在的 Thread。
            turn_id: 正在执行工具的 Turn；调用方不得持有该 Thread 的锁。
            token: 本 Turn 的取消令牌；启动恢复时由调用方新建。

        Returns:
            Turn停在等待边界（提问或审批）时返回该Turn；所有调用都有结果时返回None。

        Raises:
            KernelError: `uncertain_effect`（结果未知，禁止继续模型循环）、审批或提问的持久状态
                与调用不一致、工具契约已变化、整组补丁运行没有正常完成等。
            TurnCancelled: 执行期间Turn被取消，或整组补丁运行因取消而停止。
        """
        # 第 1 步：每次进入都从 Session 重读待执行调用，恢复与重入因此不会重复执行已有结果的调用。
        thread = await self._services.store.get_thread(thread_id)
        turn = get_turn(thread, turn_id)
        calls = pending_calls(turn)
        parallel_calls = _select_parallel_read_prefix(
            calls,
            self._services.catalog,
            self._services.trusted_actions,
            self._services.options.max_parallel_tools,
        )
        if len(parallel_calls) > 1:
            await self._execute_and_record_parallel_reads(
                thread_id, turn_id, parallel_calls, token, turn.budget.max_output_chars
            )
            return await self.execute_calls(thread_id, turn_id, token)
        # 第 2 步：逐个串行处理；写入、需审批与 Trusted Action 调用都是串行屏障。
        for call in calls:
            token.checkpoint()
            if self._services.options.planning_enabled and call.tool == UPDATE_PLAN_TOOL:
                self._services.catalog.validate_contract(call)
                await execute_plan_update(self._services, thread_id, turn_id, call, token)
                thread = await self._services.store.get_thread(thread_id)
                turn = get_turn(thread, turn_id)
                continue
            # 代替执行的结果：目前只有`ask_user`参数无效时在这里给出；None 表示照常执行。
            result_without_execution: ToolResultContent | None = None
            if self._services.options.questions_enabled and call.tool == "ask_user":
                question_outcome = await self._publish_question(thread_id, turn_id, turn, call)
                if isinstance(question_outcome, Turn):
                    return question_outcome
                result_without_execution = question_outcome
            gate = await self._apply_approval_gate(
                thread, turn, call, token, result_without_execution
            )
            if isinstance(gate, Turn):
                return gate
            thread, turn = gate.thread, gate.turn
            # 第 2d 步：取消检查之后才执行；结果附上用户写下的拒绝原因再记录。
            token.checkpoint()
            result = gate.result_without_execution or (
                _approval_rejected_result(call)
                if gate.is_user_rejected
                else await self._execute_and_validate(
                    thread_id, turn_id, call, token, turn.budget.max_output_chars
                )
            )
            result = with_rejection_reason(result, approval_for(turn, call))
            token.checkpoint()
            thread, recorded_result = await self._record_tool_result(
                thread_id,
                turn_id,
                call,
                result,
                max_output_chars=turn.budget.max_output_chars,
            )
            turn = get_turn(thread, turn_id)
            # 第 2e 步：结果未知或整组补丁运行未正常完成时停止调度后续调用。
            _require_continuable_result(recorded_result)
        return None

    async def _apply_approval_gate(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        token: CancelToken,
        result_without_execution: ToolResultContent | None,
    ) -> Turn | _ApprovalGatePassed:
        """让一个调用通过审批关口：请求审批并等待、继续等待，或消费已落盘的决定后放行。

        调用已有审批Item时，先核对当前Runtime能处理这种审批（`ensure_approval_runtime`）。只有
        Trusted Action与`requires_approval`为True的只读调用需要过关口，其余调用原样放行。需要过关口
        的调用先核对工具契约，然后按审批Item的状态处理：

        1. 没有审批Item：若宿主工具视图拒绝该调用（`_check_call_admission`），以视图给出的失败
           结果代替执行并放行；否则Trusted Action交给其协调器准备（`prepare_trusted_action`），
           协调器直接给出结果时以该结果代替执行并放行，给出审批请求时提交审批请求；普通调用
           提交一个新的审批请求。提交审批请求时，审批请求Item与`waiting_approval`状态同一批提交，
           前后经过`runtime.before_approval_request`与`runtime.after_approval_request`故障注入点，
           然后返回该Turn。
        2. 审批Item仍是`started`（尚未决定）：返回该Turn，继续等待。
        3. 审批已决定：决定与当前调用不匹配时抛出`approval_mismatch`；否则消费该决定
           （`consume_decided_approval`，Turn从`waiting_approval`迁回`executing_tools`）后放行。
           普通调用被用户拒绝时标记`is_user_rejected`；Trusted Action的拒绝由其协调器在执行时处理。

        Args:
            thread: 调用方手里最新的Thread投影。
            turn: 调用方手里最新的Turn投影。
            call: 当前要处理的调用。
            token: 本Turn的取消令牌。
            result_without_execution: 调用方已经确定、用来代替执行的结果（例如`ask_user`参数
                无效时的失败结果）；没有时为None。

        Returns:
            Turn停在等待审批时返回该Turn；放行时返回`_ApprovalGatePassed`。

        Raises:
            KernelError: 审批种类当前不可处理、工具契约已变化、`approval_mismatch`、
                `approval_projection_mismatch`（已决定的审批不处于可消费的状态）或提交失败。
        """
        # 已有审批 Item 时先确认本 Runtime 能处理这种审批（例如 Trusted Action 审批需要协调器）。
        existing_approval = approval_for(turn, call)
        if existing_approval is not None:
            ensure_approval_runtime(
                existing_approval.content,
                trusted_action_enabled=self._services.trusted_actions is not None,
            )
        # 只有 Trusted Action 与声明需要审批的只读调用过关口；其余调用原样放行。
        is_trusted_action = action_owned(self._services.trusted_actions, call)
        needs_approval_gate = is_trusted_action or (
            call.requires_approval and call.effect_class == EffectClass.READ_ONLY
        )
        if not needs_approval_gate:
            return _ApprovalGatePassed(thread, turn, result_without_execution, False)
        self._services.catalog.validate_contract(call)
        approval_item = approval_for(turn, call)
        if approval_item is None:
            return await self._open_approval(thread, turn, call, token, result_without_execution)
        if approval_item.status == ItemStatus.STARTED:
            return turn
        return await self._consume_approval_decision(
            thread, turn, call, approval_item, result_without_execution
        )

    async def _open_approval(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        token: CancelToken,
        result_without_execution: ToolResultContent | None,
    ) -> Turn | _ApprovalGatePassed:
        """处理第一次到达审批关口的调用：以替代结果放行，或者提交审批请求并让Turn等待。

        1. 宿主工具视图拒绝该调用（`_check_call_admission`）时，以视图给出的失败结果代替执行，
           放行。
        2. 调用属于Trusted Action时，交给其协调器准备（`prepare_trusted_action`）：协调器直接给出
           结果时以该结果代替执行并放行；给出审批请求时提交它。
        3. 其余调用提交一个新的审批请求（`ApprovalRequestContent`，指纹见`request_fingerprint`）。

        Args:
            thread: 调用方手里最新的 Thread 投影。
            turn: 调用方手里最新的 Turn 投影。
            call: 第一次到达审批关口的调用，契约已核对。
            token: 本 Turn 的取消令牌，交给 Trusted Action 协调器。
            result_without_execution: 调用方已经确定的替代结果；视图拒绝或协调器直接给出结果时
                被覆盖。

        Returns:
            提交了审批请求时返回停在`waiting_approval`的Turn；否则返回`_ApprovalGatePassed`。

        Raises:
            KernelError: `trusted_action_not_enabled`、Trusted Action准备失败，或提交失败。
        """
        approval_request: ApprovalContent | None = None
        admission_failure = _check_call_admission(self._services.catalog.view, turn, call)
        if admission_failure is not None:
            result_without_execution = admission_failure
        elif action_owned(self._services.trusted_actions, call):
            result_without_execution, approval_request = await prepare_trusted_action(
                self._services.trusted_actions, thread, turn, call, token
            )
        else:
            approval_request = ApprovalRequestContent(
                approval_id=new_id(),
                call_id=call.call_id,
                request_fingerprint=request_fingerprint(thread, turn, call),
            )
        if approval_request is not None:
            return await self._commit_approval_request(thread, turn, approval_request)
        return _ApprovalGatePassed(thread, turn, result_without_execution, False)

    async def _commit_approval_request(
        self, thread: Thread, turn: Turn, approval_request: ApprovalContent
    ) -> Turn:
        """提交审批请求Item与`waiting_approval`状态（同一批事件），返回停在等待边界的Turn。

        提交前后各经过`runtime.before_approval_request`与`runtime.after_approval_request`故障注入点。

        Args:
            thread: 调用方手里最新的 Thread 投影，只取其 ID。
            turn: 调用所在的 Turn，只取其 ID。
            approval_request: 普通审批请求或 Trusted Action 审批请求内容。

        Returns:
            提交之后停在`waiting_approval`的 Turn。

        Raises:
            KernelError: 公开保护拒绝或提交失败；此时不写入任何事件，Turn状态不变。
        """
        thread_id, turn_id = thread.thread_id, turn.turn_id
        self._services.fault("runtime.before_approval_request")
        thread = await self._services.commit(
            thread_id,
            turn_id,
            [
                ItemStarted(item_id=new_id(), content=approval_request),
                TurnStateChanged(status=TurnStatus.WAITING_APPROVAL),
            ],
        )
        self._services.fault("runtime.after_approval_request")
        return get_turn(thread, turn_id)

    async def _consume_approval_decision(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval_item: Item,
        result_without_execution: ToolResultContent | None,
    ) -> _ApprovalGatePassed:
        """消费一个已落盘的审批决定并放行调用。

        决定必须仍与当前调用匹配（`approval_matches`）。消费决定时Turn从`waiting_approval`迁回
        `executing_tools`（`consume_decided_approval`）；Turn已经处于`executing_tools`时（崩溃恢复
        之后）不再迁移。普通调用被用户拒绝时标记`is_user_rejected`；Trusted Action的拒绝由其协调器
        在执行时处理，这里不标记。

        Args:
            thread: 调用方手里最新的 Thread 投影。
            turn: 调用方手里最新的 Turn 投影。
            call: 当前要处理的调用。
            approval_item: 调用对应的审批 Item，状态已不是`started`。
            result_without_execution: 调用方已经确定的替代结果，原样放入返回值。

        Returns:
            放行状态；`thread`与`turn`是消费决定之后的投影。

        Raises:
            KernelError: `approval_mismatch`，没有决定或决定与当前调用不匹配；
                `approval_projection_mismatch`，Turn既不在等待审批也不在执行工具；或提交失败。
        """
        assert isinstance(approval_item.content, ApprovalContent)
        decision = approval_item.content.decision
        if decision is None or not approval_matches(thread, turn, call, approval_item.content):
            raise KernelError("approval_mismatch", "持久审批与当前调用不匹配")
        is_trusted_action = action_owned(self._services.trusted_actions, call)
        is_user_rejected = not is_trusted_action and decision.outcome == ApprovalOutcome.REJECTED
        thread, turn = await consume_decided_approval(
            thread, turn, self._services.transition_turn, self._services.fault
        )
        return _ApprovalGatePassed(thread, turn, result_without_execution, is_user_rejected)

    async def _publish_question(
        self, thread_id: UUID, turn_id: UUID, turn: Turn, call: ToolCallContent
    ) -> Turn | ToolResultContent:
        """把`ask_user`调用落为一个持久提问并让Turn等待回答；参数无效时返回失败结果。

        提问ID由调用ID派生（`uuid5`），重入时不会重复提交：已落盘的提问只被核对，Turn继续等待
        回答。新提问的提问Item（开始与结束）与`waiting_input`状态同一批提交，之后经过
        `runtime.after_question_request`故障注入点。

        Args:
            thread_id: 调用所在的 Thread。
            turn_id: 调用所在的 Turn。
            turn: 调用方手里最新的 Turn 投影，用于判断提问是否已落盘。
            call: `ask_user`调用。

        Returns:
            Turn：提问已存在或刚提交，调用方原样返回它；ToolResultContent：参数不符合
            `AskUserInput`时的`tool_invalid_arguments`失败结果，调用方照常记录它。

        Raises:
            KernelError: `question_projection_mismatch`，同一调用有多个提问、提问未完成，或已有
                回答却没有对应的Tool Result；工具契约已变化；提交失败。
        """
        self._services.catalog.validate_contract(call)
        if _has_published_question(turn, call):
            return turn
        parsed = _parse_question_arguments(call)
        if parsed is None:
            return ToolResultContent(
                call_id=call.call_id,
                outcome="failed",
                error=AgentFailure(
                    code="tool_invalid_arguments",
                    message="ask_user参数无效",
                ),
            )
        question_id = uuid5(call.call_id, "harnessix.question/v1")
        question_content = QuestionRequestContent(
            question_id=question_id,
            call_id=call.call_id,
            question=parsed.question,
            options=parsed.options,
        )
        item_id = uuid5(question_id, "harnessix.question-request/v1")
        thread = await self._services.commit(
            thread_id,
            turn_id,
            [
                ItemStarted(item_id=item_id, content=question_content),
                ItemFinished(
                    item_id=item_id,
                    content=question_content,
                    status=ItemStatus.COMPLETED,
                ),
                TurnStateChanged(status=TurnStatus.WAITING_INPUT),
            ],
        )
        self._services.fault("runtime.after_question_request")
        return get_turn(thread, turn_id)

    async def _execute_and_record_parallel_reads(
        self,
        thread_id: UUID,
        turn_id: UUID,
        calls: Sequence[ToolCallContent],
        token: CancelToken,
        max_output_chars: int,
    ) -> None:
        """并行执行一批只读调用，再按Provider给出的顺序逐个记录结果。

        记录每个结果前检查取消令牌；某个结果为`unknown`时立即停止，后面的结果不再记录，由Turn
        终结时补结果。

        Args:
            thread_id: 调用所在的 Thread。
            turn_id: 调用所在的 Turn。
            calls: 可并行的只读前缀，至少 2 个调用，按持久顺序排列。
            token: 本 Turn 的取消令牌。
            max_output_chars: 单个工具结果的上限（`turn.budget.max_output_chars`），单位是
                Unicode 字符数。

        Raises:
            KernelError: `uncertain_effect`，某个结果为`unknown`；任一调用执行失败或记录失败。
            TurnCancelled: 执行或记录期间Turn被取消。
        """
        results = await self._execute_parallel_reads(
            thread_id,
            turn_id,
            calls,
            token,
            max_output_chars,
        )
        for call, result in zip(calls, results, strict=True):
            token.checkpoint()
            _thread, recorded_result = await self._record_tool_result(
                thread_id,
                turn_id,
                call,
                result,
                max_output_chars=max_output_chars,
            )
            if recorded_result.outcome == "unknown":
                raise KernelError("uncertain_effect", "工具结果未知，禁止继续模型循环")

    async def _execute_parallel_reads(
        self,
        thread_id: UUID,
        turn_id: UUID,
        calls: Sequence[ToolCallContent],
        token: CancelToken,
        max_output_chars: int,
    ) -> tuple[ToolResultContent | ArtifactToolResult, ...]:
        """在子Task中并行执行一批只读调用，按调用顺序返回结果；本方法不记录结果。

        取消与失败：当任一子Task失败或被取消时，本方法取消其余尚未完成的子Task，等全部子Task
        结束后，按调用顺序抛出第一个异常。当调用方所在的Task被取消时，本方法同样先取消并等齐全部
        子Task，再把取消继续抛出，因此不会留下仍在执行的孤立子Task。

        Args:
            thread_id: 调用所在的 Thread。
            turn_id: 调用所在的 Turn。
            calls: 可并行的只读调用，按持久顺序排列。
            token: 本 Turn 的取消令牌，每个子 Task 共用。
            max_output_chars: 单个工具结果的上限，单位是 Unicode 字符数。

        Returns:
            与`calls`一一对应的已校验结果。

        Raises:
            BaseException: 按调用顺序第一个失败子 Task 的异常（见`_unwrap_parallel_outcomes`），
                或调用方 Task 被取消时的`asyncio.CancelledError`。
        """
        tasks = tuple(
            asyncio.create_task(
                self._execute_and_validate(thread_id, turn_id, call, token, max_output_chars)
            )
            for call in calls
        )
        try:
            # 等到全部完成，或第一次出现失败或被取消的子 Task 为止。
            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if any(task.cancelled() or task.exception() is not None for task in done):
                    break
            # 有兄弟失败时取消其余子 Task，并等齐全部子 Task，不让孤立执行跨越下一模型步骤。
            if pending:
                for task in pending:
                    task.cancel()
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        except BaseException:
            # 调用方 Task 被取消（或等待本身出错）时，同样取消并等齐全部子 Task 后再抛出。
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return _unwrap_parallel_outcomes(outcomes)

    async def _record_tool_result(
        self,
        thread_id: UUID,
        turn_id: UUID,
        call: ToolCallContent,
        result: ToolResultContent | ArtifactToolResult,
        *,
        max_output_chars: int,
    ) -> tuple[Thread, ToolResultContent]:
        """校验并公开检查一个工具结果，然后落账；返回提交后的Thread与实际记录的结果。

        带Artifact正文的结果：先做公开输出检查；检查原样通过时，由Artifact发布器在Thread锁内把
        正文与结果一起发布，期望序号取锁内重读的Thread；检查把结果换成了失败结果时（只读调用的
        检查超出资源上限），只记录那条失败结果，正文不保存。普通结果：先按契约校验形状与大小，
        再做公开输出检查。记录普通结果（包括被替换的失败结果）之后，经过`runtime.after_tool_result`
        故障注入点。

        Args:
            thread_id: 调用所在的 Thread；调用方不得持有该 Thread 的锁。
            turn_id: 调用所在的 Turn。
            call: 结果对应的调用。
            result: 已执行并校验过的结果；`ArtifactToolResult`表示结果带有要发布的 Artifact 正文。
            max_output_chars: 单个工具结果的上限，单位是 Unicode 字符数。

        Returns:
            提交之后的 Thread，以及实际记录的结果（公开保护可能把它换成失败结果）。

        Raises:
            KernelError: `artifact_not_enabled`，没有配置Artifact发布器；结果不符合契约或超过
                `max_output_chars`；公开输出保护拒绝；提交失败。
        """
        protection = self._services.public_output_protection
        if isinstance(result, ArtifactToolResult):
            if self._services.artifacts is None:
                raise KernelError("artifact_not_enabled", "未配置 Artifact 发布器，正文未保存")
            protected_result = await protect_tool_result(protection, call, result.result)
            if protected_result is result.result:
                # 在 Thread 锁内重读序号并发布：读序号与 CAS 追加之间不会插入其他提交。
                async with self._services.thread_lock(thread_id):
                    current_thread = await self._services.store.get_thread(thread_id)
                    thread = await self._services.artifacts.publish(
                        thread_id,
                        turn_id,
                        call,
                        result,
                        expected_sequence=current_thread.sequence,
                        max_output_chars=max_output_chars,
                    )
                return thread, result.result
        else:
            validated_result = validate_tool_result(result, call, max_output_chars)
            protected_result = await protect_tool_result(protection, call, validated_result)
        # 普通结果，或 Artifact 结果被公开保护换成的失败结果：作为一个已完成 Item 提交。
        item_id = new_id()
        thread = await self._services.commit(
            thread_id,
            turn_id,
            [
                ItemStarted(item_id=item_id, content=protected_result),
                ItemFinished(
                    item_id=item_id, content=protected_result, status=ItemStatus.COMPLETED
                ),
            ],
        )
        self._services.fault("runtime.after_tool_result")
        return thread, protected_result

    async def _execute_and_validate(
        self,
        thread_id: UUID,
        turn_id: UUID,
        call: ToolCallContent,
        token: CancelToken,
        max_output_chars: int,
    ) -> ToolResultContent | ArtifactToolResult:
        """在一个`tool`遥测区间内执行一个调用，并按契约校验它返回的结果；本方法不记录结果。

        Artifact载荷必须来自本Runtime的Artifact发布器。启用会话基线时，`MARKED_GIT_TOOLS`里的
        Git工具结果会注明哪些改动在Turn开始前就已存在（`mark_pre_existing`）。

        Args:
            thread_id: 调用所在的 Thread。
            turn_id: 调用所在的 Turn。
            call: 要执行的调用。
            token: 本 Turn 的取消令牌。
            max_output_chars: 单个工具结果的上限，单位是 Unicode 字符数。

        Returns:
            已校验的结果；带 Artifact 正文时是替换了内部结果的`ArtifactToolResult`副本。

        Raises:
            KernelError: `artifact_not_enabled`；`artifact_store_mismatch`，Artifact载荷的发布器
                不是本Runtime的发布器；结果不符合契约或超过`max_output_chars`；执行失败
                （见`_execute_tool`）。
            TurnCancelled: 执行期间Turn被取消。
        """
        with self._services.telemetry.operation(
            "tool",
            thread_id=thread_id,
            turn_id=turn_id,
            call_id=call.call_id,
        ) as operation:
            result = await self._execute_tool(thread_id, turn_id, call, token)
            # 带 Artifact 正文的结果：发布器必须是本 Runtime 的，只校验内部结果。
            if isinstance(result, ArtifactToolResult):
                if self._services.artifacts is None:
                    raise KernelError("artifact_not_enabled", "未配置 Artifact 发布器，正文未保存")
                if result.publisher is not self._services.artifacts:
                    raise KernelError("artifact_store_mismatch", "Artifact 载荷没有匹配的发布器")
                validated_result = validate_tool_result(result.result, call, max_output_chars)
                operation.finish(validated_result.outcome, validated_result.error)
                return replace(result, result=validated_result)
            # 普通结果：启用会话基线时为 Git 工具结果标注 Turn 开始前已有的改动，再校验。
            if self._services.session_baseline is not None and call.tool in MARKED_GIT_TOOLS:
                baseline = recorded_baseline(await self._services.store.get_thread(thread_id))
                result = mark_pre_existing(call.tool, result, baseline, max_chars=max_output_chars)
            result = validate_tool_result(result, call, max_output_chars)
            operation.finish(result.outcome, result.error)
            return result

    async def _execute_tool(
        self, thread_id: UUID, turn_id: UUID, call: ToolCallContent, token: CancelToken
    ) -> ToolResultContent | ArtifactToolResult:
        """把一个调用分派到对应的执行入口，返回执行入口给出的原始结果。

        分派规则：工具未注册时返回无执行权的拒绝结果（`unknown_tool`）；调用属于Trusted Action时
        核对契约后交给其协调器；工具登记的效果不是`READ_ONLY`时返回`tool_not_enabled`失败结果
        （当前内核切片不开放通用写工具）；只读工具核对契约后，经带执行范围的入口
        （`ScopedToolRuntime.execute_scoped`）或旧入口（`ToolRuntime.execute`）执行。执行入口收到的
        是调用的深拷贝。只读工具执行前后各经过`runtime.before_tool`与`runtime.after_tool`故障注入点。

        Args:
            thread_id: 调用所在的 Thread。
            turn_id: 调用所在的 Turn。
            call: 要执行的调用；执行入口收到的是它的深拷贝。
            token: 本 Turn 的取消令牌；只读工具经`token.run`执行，取消时执行入口的任务被取消
                并等待结束后才抛出`TurnCancelled`。

        Returns:
            执行入口给出的原始结果，或未注册、未开放写工具时的拒绝或失败结果。

        Raises:
            KernelError: `tool_contract_changed`；`artifact_scope_required`，旧入口返回了Artifact
                载荷；执行入口抛出的错误原样抛出。
            TurnCancelled: 执行期间Turn被取消。
        """
        definition = self._services.catalog.definitions.get(call.tool)
        if definition is None:
            return rejection_result(call.call_id)
        if action_owned(self._services.trusted_actions, call):
            self._services.catalog.validate_contract(call)
            return await execute_trusted_action(
                self._services.trusted_actions, thread_id, turn_id, call, token
            )
        if definition.effect_class != EffectClass.READ_ONLY:
            return ToolResultContent(
                call_id=call.call_id,
                outcome="failed",
                error=AgentFailure(code="tool_not_enabled", message="当前 Kernel 切片未开放写工具"),
            )
        # 只读工具：核对契约，带执行范围的入口先按持久调用建立执行范围。
        self._services.catalog.validate_contract(call)
        scope = (
            ToolExecutionScope.for_pending_call(
                await self._services.store.get_thread(thread_id), turn_id, call
            )
            if self._services.scoped_tools is not None
            else None
        )
        token.checkpoint()
        self._services.fault("runtime.before_tool")
        if self._services.scoped_tools is not None:
            assert scope is not None
            result = await token.run(
                self._services.scoped_tools.execute_scoped(call.model_copy(deep=True), scope, token)
            )
        else:
            result = await token.run(
                self._services.legacy_tools.execute(call.model_copy(deep=True), token)
            )
            if isinstance(result, ArtifactToolResult):
                raise KernelError("artifact_scope_required", "Artifact 只能由 Scoped 入口返回")
        self._services.fault("runtime.after_tool")
        return result
