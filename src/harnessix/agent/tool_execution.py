"""工具执行：按持久调用顺序执行一个模型步骤留下的工具调用，把每个结果校验、检查后落账。

`ToolCallExecutor`承担`AgentRuntime`原先内联的这部分流程：可并行的只读前缀整批执行→计划更新
原子发布→`ask_user`落为持久提问并等待回答→Trusted Action与需审批的只读调用过审批关口（请求、
等待或消费已落盘的决定）→分派到工具端口执行→校验结果形状与大小、做公开检查、发布Artifact正文
并提交结果。结果未知或整组补丁运行未正常完成时停止模型循环。

本模块不负责：决定调用是否发布（模型采样）、审批的答复与过期（`AgentRuntime.reply_approval`）、
Trusted Action的准备与执行细节（`trusted_action_runtime`）、Turn终结时为未结算调用补结果
（`TurnFinisher`），也不选择向模型展示哪些工具（`ToolCatalog`）。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from dataclasses import replace
from uuid import UUID, uuid5

from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.planning import UPDATE_PLAN_TOOL, execute_plan_update
from harnessix.agent.ports import ModelToolCallAdmission
from harnessix.agent.runtime_configuration import ensure_approval_runtime
from harnessix.agent.runtime_recovery import consume_decided_approval
from harnessix.agent.session_baseline import MARKED_GIT_TOOLS, mark_pre_existing, recorded_baseline
from harnessix.agent.tool_result_protection import protect_tool_result, validate_tool_result
from harnessix.agent.trusted_action_runtime import (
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


def _require_settled(result: ToolResultContent) -> None:
    """已记录的结果允许模型循环继续时返回；结果未知或整组补丁运行未正常完成时停止。

    已归因的补丁效果仍保留在已提交的结果里，这里只决定不再继续调度。

    Raises:
        KernelError: `uncertain_effect`、`patch_timeout`或`patch_batch_failed`。
        TurnCancelled: 整组补丁运行因取消而停止。
    """
    if result.outcome == "unknown":
        raise KernelError("uncertain_effect", "工具结果未知，禁止继续模型循环")
    if result.patch_batch is not None and result.patch_batch.execution is not None:
        reason = result.patch_batch.execution.run.stop_reason
        if reason == "cancelled":
            raise TurnCancelled
        if reason != "completed":
            raise KernelError(
                "patch_timeout" if reason == "timeout" else "patch_batch_failed",
                "整组运行未正常完成；已归因效果仍保留",
            )


class ToolCallExecutor:
    """执行一个模型步骤留下的待执行工具调用，并把每个结果落账。

    生命周期：`AgentRuntime.__init__`创建一次，随Runtime存续。
    所有权：没有自己的状态；哪些调用待执行、审批走到哪一步、提问是否已回答，都只从Turn的
    持久Item判断，恢复与重入因此不会重复执行。工具端口、Trusted Action协调器与Artifact发布器
    由`KernelServices`提供，本对象只调用它们。
    并发：同一Turn的调用由驱动该Turn的单个Task执行；只读前缀里的调用在该Task派生的子Task中
    并行，结果仍按Provider顺序逐个提交。提交在内部取Thread锁，调用方不得已持有该Thread的锁。
    """

    def __init__(self, services: KernelServices) -> None:
        """记下共用依赖。"""
        self._services = services

    async def execute_calls(
        self,
        thread_id: UUID,
        turn_id: UUID,
        token: CancelToken,
    ) -> Turn | None:
        """按持久调用顺序执行Tool；只读前缀可并行，写入及未知效果保持串行。

        可并行的只读前缀（见`_parallel_read_prefix`）整批执行、按序记录后从头重算。其余调用逐个
        处理：计划更新由内核原子发布；`ask_user`落为提问并等待回答（`_ask_user`）；Trusted Action
        与需审批的只读调用先过审批关口——尚无审批时请求审批并等待，审批未决时继续等待，已决定时
        消费该决定；然后执行（或以拒绝、准入失败作为结果）并记录。

        Returns:
            Turn停在等待边界（提问、审批）时返回该Turn；所有调用都有结果时返回None。

        Raises:
            KernelError: `uncertain_effect`（结果未知，禁止继续模型循环）、审批或提问的持久状态
                与调用不一致、工具契约已变化、整组补丁运行未正常完成等。
            TurnCancelled: 执行期间Turn被取消，或整组补丁运行因取消而停止。
        """
        thread = await self._services.store.get_thread(thread_id)
        turn = get_turn(thread, turn_id)
        calls = pending_calls(turn)
        parallel_calls = self._parallel_read_prefix(calls)
        if len(parallel_calls) > 1:
            await self._execute_parallel_batch(
                thread_id, turn_id, parallel_calls, token, turn.budget.max_output_chars
            )
            return await self.execute_calls(thread_id, turn_id, token)
        for call in calls:
            token.checkpoint()
            if self._services.options.planning_enabled and call.tool == UPDATE_PLAN_TOOL:
                self._services.catalog.validate_contract(call)
                await execute_plan_update(self._services, thread_id, turn_id, call, token)
                thread = await self._services.store.get_thread(thread_id)
                turn = get_turn(thread, turn_id)
                continue
            rejected = False
            early_result: ToolResultContent | None = None
            if self._services.options.questions_enabled and call.tool == "ask_user":
                asked = await self._ask_user(thread_id, turn_id, turn, call)
                if isinstance(asked, Turn):
                    return asked
                early_result = asked
            existing = approval_for(turn, call)
            if existing is not None:
                ensure_approval_runtime(
                    existing.content,
                    trusted_action_enabled=self._services.trusted_actions is not None,
                )
            is_trusted_action = action_owned(self._services.trusted_actions, call)
            if is_trusted_action or (
                call.requires_approval and call.effect_class == EffectClass.READ_ONLY
            ):
                self._services.catalog.validate_contract(call)
                item = approval_for(turn, call)
                if item is None:
                    content: ApprovalContent | None = None
                    admission_failure = self._call_admission_failure(turn, call)
                    if admission_failure is not None:
                        early_result = admission_failure
                    elif is_trusted_action:
                        early_result, content = await prepare_trusted_action(
                            self._services.trusted_actions, thread, turn, call, token
                        )
                    else:
                        content = ApprovalRequestContent(
                            approval_id=new_id(),
                            call_id=call.call_id,
                            request_fingerprint=request_fingerprint(thread, turn, call),
                        )
                    if content is not None:
                        self._services.fault("runtime.before_approval_request")
                        thread = await self._services.commit(
                            thread_id,
                            turn_id,
                            [
                                ItemStarted(item_id=new_id(), content=content),
                                TurnStateChanged(status=TurnStatus.WAITING_APPROVAL),
                            ],
                        )
                        self._services.fault("runtime.after_approval_request")
                        return get_turn(thread, turn_id)
                elif item.status == ItemStatus.STARTED:
                    return turn
                else:
                    assert isinstance(item.content, ApprovalContent)
                    decision = item.content.decision
                    if decision is None or not approval_matches(thread, turn, call, item.content):
                        raise KernelError("approval_mismatch", "持久审批与当前调用不匹配")
                    rejected = (
                        not is_trusted_action and decision.outcome == ApprovalOutcome.REJECTED
                    )
                    thread, turn = await consume_decided_approval(
                        thread, turn, self._services.state, self._services.fault
                    )
            token.checkpoint()
            result = early_result or (
                ToolResultContent(
                    call_id=call.call_id,
                    outcome="failed",
                    error=AgentFailure(code="approval_rejected", message="用户拒绝了工具调用"),
                )
                if rejected
                else await self._execute(
                    thread_id, turn_id, call, token, turn.budget.max_output_chars
                )
            )
            result = with_rejection_reason(result, approval_for(turn, call))
            token.checkpoint()
            thread, settled_result = await self._record_tool_result(
                thread_id,
                turn_id,
                call,
                result,
                max_output_chars=turn.budget.max_output_chars,
            )
            turn = get_turn(thread, turn_id)
            _require_settled(settled_result)
        return None

    async def _ask_user(
        self, thread_id: UUID, turn_id: UUID, turn: Turn, call: ToolCallContent
    ) -> Turn | ToolResultContent:
        """把`ask_user`调用落为一个持久提问并让Turn等待回答；参数无效时返回失败结果。

        提问身份由调用派生：已落盘的提问不重复提交，Turn继续等待回答。提问、提问结束与
        `waiting_input`状态同一批提交，之后经过`runtime.after_question_request`故障注入点。

        Returns:
            Turn：提问已存在或刚提交，调用方原样返回它；ToolResultContent：参数无效时的失败
            结果，调用方照常记录。

        Raises:
            KernelError: `question_projection_mismatch`，提问的持久状态损坏；工具契约已变化；
                提交失败。
        """
        self._services.catalog.validate_contract(call)
        questions = [
            item
            for item in turn.items
            if isinstance(item.content, QuestionRequestContent)
            and item.content.call_id == call.call_id
        ]
        if questions:
            if len(questions) != 1 or questions[0].status != ItemStatus.COMPLETED:
                raise KernelError("question_projection_mismatch", "提问持久状态损坏")
            answers = [
                item
                for item in turn.items
                if isinstance(item.content, QuestionAnswerContent)
                and item.content.call_id == call.call_id
            ]
            if answers:
                raise KernelError("question_projection_mismatch", "回答缺少原子Tool Result")
            return turn
        try:
            parsed = AskUserInput.model_validate_json(
                json.dumps(
                    call.arguments,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                )
            )
        except (TypeError, ValueError):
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

    def _call_admission_failure(
        self, turn: Turn, call: ToolCallContent
    ) -> ToolResultContent | None:
        """视图拒绝的调用以可纠正的失败结果结束：不请求审批、不准备计划、不执行。

        只有宿主工具视图实现了`ModelToolCallAdmission`时才询问；否则一律放行。

        Returns:
            视图拒绝时的失败结果；放行时为None。

        Raises:
            KernelError: `model_tool_view_invalid`，视图返回的不是`AgentFailure`。
        """
        view = self._services.catalog.view
        if not isinstance(view, ModelToolCallAdmission):
            return None
        failure = view.admit_call(turn, call)
        if failure is None:
            return None
        if not isinstance(failure, AgentFailure):
            raise KernelError("model_tool_view_invalid", "模型工具视图的调用准入结果无效")
        return ToolResultContent(call_id=call.call_id, outcome="failed", error=failure)

    def _parallel_read_prefix(
        self, calls: Sequence[ToolCallContent]
    ) -> tuple[ToolCallContent, ...]:
        """选出可以并行执行的只读前缀：从第一个调用起，遇到第一个不满足条件的调用为止。

        条件：已注册；登记与调用都是只读；无需审批；工具声明支持并行；不属于Trusted Action。
        至多选`max_parallel_tools`个，选中的调用先核对契约。前缀只有一个调用时调用方按串行处理。

        Raises:
            KernelError: `tool_contract_changed`，选中的调用契约已变化。
        """
        selected: list[ToolCallContent] = []
        for call in calls:
            if len(selected) == self._services.options.max_parallel_tools:
                break
            definition = self._services.catalog.definitions.get(call.tool)
            if (
                definition is None
                or definition.effect_class is not EffectClass.READ_ONLY
                or call.effect_class is not EffectClass.READ_ONLY
                or call.requires_approval
                or not definition.supports_parallel_calls
                or action_owned(self._services.trusted_actions, call)
            ):
                break
            self._services.catalog.validate_contract(call)
            selected.append(call)
        return tuple(selected)

    async def _execute_parallel_batch(
        self,
        thread_id: UUID,
        turn_id: UUID,
        calls: Sequence[ToolCallContent],
        token: CancelToken,
        max_output_chars: int,
    ) -> None:
        """并行执行一批只读调用，再按Provider顺序逐个记录结果。

        Raises:
            KernelError: `uncertain_effect`，某个结果未知；或任一调用、记录失败。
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
            _thread, settled = await self._record_tool_result(
                thread_id,
                turn_id,
                call,
                result,
                max_output_chars=max_output_chars,
            )
            if settled.outcome == "unknown":
                raise KernelError("uncertain_effect", "工具结果未知，禁止继续模型循环")

    async def _execute_parallel_reads(
        self,
        thread_id: UUID,
        turn_id: UUID,
        calls: Sequence[ToolCallContent],
        token: CancelToken,
        max_output_chars: int,
    ) -> tuple[ToolResultContent | ArtifactToolResult, ...]:
        """在子Task中并行执行一批只读调用，按调用顺序返回结果；结果尚未落账。

        任一调用失败或被取消后，取消其余未完成的调用并等它们全部结束，再按调用顺序抛出第一个
        异常。调用方自身被取消时同样先取消并等齐全部子Task，不留下孤立的执行。
        """
        tasks = tuple(
            asyncio.create_task(self._execute(thread_id, turn_id, call, token, max_output_chars))
            for call in calls
        )
        try:
            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if any(task.cancelled() or task.exception() is not None for task in done):
                    break
            if pending:
                for task in pending:
                    task.cancel()
            completed = await asyncio.gather(*tasks, return_exceptions=True)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        results: list[ToolResultContent | ArtifactToolResult] = []
        for result in completed:
            if isinstance(result, BaseException):
                raise result
            results.append(result)
        return tuple(results)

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

        带Artifact正文的结果通过公开检查且未被替换时，由Artifact发布器在Thread锁内连同正文一起
        发布；检查把它换成了失败结果时，只记录那条失败结果，正文不保存。普通结果先校验形状与
        大小再检查。提交普通结果之后经过`runtime.after_tool_result`故障注入点。

        Raises:
            KernelError: `artifact_not_enabled`；结果不符合契约或超过输出上限；公开保护拒绝；
                提交失败。
        """
        protection = self._services.public_output_protection
        if isinstance(result, ArtifactToolResult):
            if self._services.artifacts is None:
                raise KernelError("artifact_not_enabled", "未配置 Artifact 发布器，正文未保存")
            checked = await protect_tool_result(protection, call, result.result)
            if checked is result.result:
                async with self._services.thread_lock(thread_id):
                    current = await self._services.store.get_thread(thread_id)
                    thread = await self._services.artifacts.publish(
                        thread_id,
                        turn_id,
                        call,
                        result,
                        expected_sequence=current.sequence,
                        max_output_chars=max_output_chars,
                    )
                return thread, result.result
        else:
            validated = validate_tool_result(result, call, max_output_chars)
            checked = await protect_tool_result(protection, call, validated)
        item_id = new_id()
        thread = await self._services.commit(
            thread_id,
            turn_id,
            [
                ItemStarted(item_id=item_id, content=checked),
                ItemFinished(item_id=item_id, content=checked, status=ItemStatus.COMPLETED),
            ],
        )
        self._services.fault("runtime.after_tool_result")
        return thread, checked

    async def _execute(
        self,
        thread_id: UUID,
        turn_id: UUID,
        call: ToolCallContent,
        token: CancelToken,
        max_output_chars: int,
    ) -> ToolResultContent | ArtifactToolResult:
        """在一个`tool`遥测区间内执行一个调用，并按契约校验它返回的结果；结果尚未落账。

        Artifact载荷必须来自本Runtime的发布器。启用会话基线时，标记过的Git工具结果会注明Turn
        开始前已有的改动。

        Raises:
            KernelError: `artifact_not_enabled`、`artifact_store_mismatch`；结果不符合契约或
                超过输出上限；执行失败（见`_execute_tool`）。
            TurnCancelled: 执行期间Turn被取消。
        """
        with self._services.telemetry.operation(
            "tool",
            thread_id=thread_id,
            turn_id=turn_id,
            call_id=call.call_id,
        ) as operation:
            result = await self._execute_tool(thread_id, turn_id, call, token)
            if isinstance(result, ArtifactToolResult):
                if self._services.artifacts is None:
                    raise KernelError("artifact_not_enabled", "未配置 Artifact 发布器，正文未保存")
                if result.publisher is not self._services.artifacts:
                    raise KernelError("artifact_store_mismatch", "Artifact 载荷没有匹配的发布器")
                checked = validate_tool_result(result.result, call, max_output_chars)
                operation.finish(checked.outcome, checked.error)
                return replace(result, result=checked)
            if self._services.session_baseline is not None and call.tool in MARKED_GIT_TOOLS:
                baseline = recorded_baseline(await self._services.store.get_thread(thread_id))
                result = mark_pre_existing(call.tool, result, baseline, max_chars=max_output_chars)
            result = validate_tool_result(result, call, max_output_chars)
            operation.finish(result.outcome, result.error)
            return result

    async def _execute_tool(
        self, thread_id: UUID, turn_id: UUID, call: ToolCallContent, token: CancelToken
    ) -> ToolResultContent | ArtifactToolResult:
        """把一个调用分派到对应的执行入口，返回入口给出的原始结果。

        未注册的工具得到无执行权的拒绝结果；Trusted Action交给其协调器；当前切片不开放的写工具
        得到`tool_not_enabled`失败结果；只读工具核对契约后经带执行范围的入口（或旧入口）执行。
        执行前后各经过`runtime.before_tool`、`runtime.after_tool`故障注入点。

        Raises:
            KernelError: `tool_contract_changed`；`artifact_scope_required`，旧入口返回了Artifact。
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
