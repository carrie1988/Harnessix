"""Turn循环：推进一个Turn的Context、模型与工具步骤，直到它停在等待边界或进入终态。

`TurnDriver.drive`是循环本身。`ModelStepOpener`承担每个模型步骤开始之前的三件事：进入
`preparing_context`并核对预算，准备并冻结模型历史，Provider报告Context Overflow之后重入。各步骤的
具体工作交给步骤协作者（`StepCollaborators`）：宿主说明、压缩、请求组装、采样、关闭步骤、工具执行与
终结。

循环不处理错误：任何一步抛出的异常都由调用方`BoundedTurnRun.run`落为终态。

本模块不负责：时间预算、取消与各种结局的落账（`turn_bounded_run`），Turn的接纳与执行登记
（`turn_admission`、`turn_running`）。
"""

from __future__ import annotations

from uuid import UUID

from harnessix.agent.compaction_runner import CompactionCoordinator
from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.model_request import ModelStepInputs
from harnessix.agent.session_baseline import (
    baseline_loss_notice,
)
from harnessix.agent.step_collaborators import StepCollaborators
from harnessix.agent.truncation_recovery import RecoverableReply
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.models.contracts import (
    ModelRequest,
)
from harnessix.thread.models import (
    Item,
    Thread,
    Turn,
    TurnStatus,
)
from harnessix.thread.reducer import get_turn, pending_calls


class ModelStepOpener:
    """让Turn进入一个新的模型步骤：进入`preparing_context`，核对预算，准备模型历史。

    生命周期：`assemble_runtime`创建一个实例，随Runtime存续。
    所有权：本类没有状态。
    并发：只由驱动该Turn的Task调用；本类不直接取Thread锁，状态迁移经
    `KernelServices.transition_turn`提交。
    """

    def __init__(self, services: KernelServices, compaction: CompactionCoordinator) -> None:
        """记下共用依赖与压缩协调者。

        Args:
            services: Runtime的共用依赖；本类用到其中的Session、遥测、压缩配置与未知用量策略。
            compaction: 压缩协调者；准备模型历史，必要时先压缩。
        """
        self._services = services
        self._compaction = compaction

    async def begin(self, thread_id: UUID, turn: Turn) -> Turn:
        """让Turn进入`preparing_context`，并核对还能开始一个新的模型步骤；返回最新的Turn。

        Turn已经处于`preparing_context`时不再提交状态迁移。随后核对：已用步数小于
        `Budget.max_steps`，且已记账Token（Provider报告的Token数）小于`Budget.max_tokens`；启用了
        自动压缩时，再按未知用量策略核对还能发起付费请求（`request_slots`）。

        状态迁移先于预算核对提交：预算耗尽时Turn停在`preparing_context`，由`BoundedTurnRun.run`以
        `failed`终结。

        Args:
            thread_id: Turn所在的Thread。
            turn: 本轮开始时读取的Turn。

        Returns:
            处于`preparing_context`的最新Turn。

        Raises:
            KernelError: `budget_exceeded`，步数或Token预算已经耗尽；付费请求额度耗尽；状态提交
                失败。
        """
        if turn.status != TurnStatus.PREPARING_CONTEXT:
            thread = await self._services.transition_turn(
                thread_id, turn.turn_id, TurnStatus.PREPARING_CONTEXT
            )
            turn = get_turn(thread, turn.turn_id)
        if (
            turn.model_steps >= turn.budget.max_steps
            or turn.usage.total_tokens >= turn.budget.max_tokens
        ):
            raise KernelError("budget_exceeded", "模型步骤或 Token 预算耗尽")
        if self._services.compaction is not None:
            self._services.options.unknown_usage.request_slots(turn)
        return turn

    async def prepare_history(
        self,
        thread_id: UUID,
        turn_id: UUID,
        model_step: int,
        token: CancelToken,
        reactive_compaction_required: bool,
    ) -> tuple[Thread, tuple[Item, ...], bool]:
        """在一个`history`遥测区间内准备并提交第`model_step`步的模型历史，必要时先压缩。

        准备与压缩由`CompactionCoordinator.prepare_model_history`完成；本方法另外上报模型历史的
        检查记录。`reactive_compaction_required`为True时（上一轮Provider报告了Context Overflow），
        协调者先做一次被动压缩。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 正在准备模型步骤的Turn，处于`preparing_context`。
            model_step: 即将发起的模型步骤号，从 1 开始。
            token: 本次执行的取消令牌。
            reactive_compaction_required: 本步是否必须先做被动压缩。

        Returns:
            提交后的Thread、本步冻结的模型历史，以及下一轮是否仍需被动压缩。

        Raises:
            KernelError: 历史准备、压缩或Artifact核对失败。
            TurnCancelled: 准备期间Turn被取消。
        """
        with self._services.telemetry.operation(
            "history",
            thread_id=thread_id,
            turn_id=turn_id,
            step=model_step,
        ) as operation:
            prepared_step = await self._compaction.prepare_model_history(
                thread_id,
                turn_id,
                model_step,
                token,
                reactive_compaction_required=reactive_compaction_required,
            )
            prepared_history = prepared_step.prepared
            self._services.telemetry.model_history(prepared_history.inspection)
            operation.finish("ok")
            return (
                prepared_step.thread,
                prepared_history.history,
                prepared_step.reactive_compaction_required,
            )

    async def reenter_after_overflow(self, thread_id: UUID, turn_id: UUID) -> None:
        """Provider报告Context Overflow之后让Turn回到`preparing_context`，下一轮先做被动压缩。

        只有还剩模型步数与Token预算时才重入；状态迁移的原因记为`context_overflow`。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 本步采样以`provider_context_overflow`失败的Turn。

        Raises:
            KernelError: `budget_exceeded`，已没有剩余模型步数或Token预算；或状态提交失败。
        """
        failed = get_turn(await self._services.store.get_thread(thread_id), turn_id)
        if (
            failed.model_steps >= failed.budget.max_steps
            or failed.usage.total_tokens >= failed.budget.max_tokens
        ):
            raise KernelError(
                "budget_exceeded",
                "Context Overflow后没有剩余模型步骤或Token预算",
            ) from None
        await self._services.transition_turn(
            thread_id,
            turn_id,
            TurnStatus.PREPARING_CONTEXT,
            reason="context_overflow",
        )


class TurnDriver:
    """调度单个Turn的循环：模型步骤与工具步骤交替进行，直到Turn等待外部输入或进入终态。

    生命周期：`assemble_runtime`创建一个实例，随Runtime存续。
    所有权：本类没有状态；循环的进度全部在Session的持久事实里，每一轮开始时重读。
    并发：`drive`由执行该Turn的Task调用，不持有Thread锁；各步骤协作者在提交时自行取锁。
    """

    def __init__(
        self, services: KernelServices, steps: StepCollaborators, opener: ModelStepOpener
    ) -> None:
        """记下共用依赖、循环用到的步骤协作者与模型步骤的开启者。

        Args:
            services: Runtime的共用依赖；本类用到其中的Session、工具目录、压缩配置与状态迁移。
            steps: Turn步骤协作者；循环用到宿主说明、请求组装、采样、步骤关闭、工具执行与终结。
            opener: 模型步骤的开启者：进入`preparing_context`、准备模型历史、Overflow之后重入。
        """
        self._services = services
        self._notices = steps.notices
        self._request_builder = steps.request_builder
        self._sampler = steps.sampler
        self._step_closer = steps.step_closer
        self._tool_executor = steps.tool_executor
        self._finisher = steps.finisher
        self._step = opener

    async def drive(self, thread_id: UUID, turn_id: UUID, token: CancelToken) -> Turn:
        """推进单个Turn的Context、模型与Tool循环，直到等待外部输入或进入终态。

        每一轮循环的步骤（Turn停在`waiting_approval`时跳过第 1 至 6 步，直接执行第 7 步）：
        1. 进入`preparing_context`并核对步数、Token预算与付费请求额度（`ModelStepOpener.begin`）。
        2. 补记到期的宿主请求说明（`HostNoticePublisher.append_request_notes`）。
        3. 准备并冻结本步的模型历史，必要时先压缩（`ModelStepOpener.prepare_history`）。
        4. 选出本步向模型展示的工具，准备Context并组装正式请求、提交`calling_model`
           （`ModelRequestBuilder.build_step_request`）。
        5. 采样（`ModelSampler.sample`）。Provider报告`provider_context_overflow`且启用了自动压缩
           时，Turn回到`preparing_context`（`ModelStepOpener.reenter_after_overflow`），下一轮先做被动压缩。
        6. 本步没有工具调用时关闭这一步（`_close_tool_less_step`）：Turn完成则返回，否则进入下一轮；
           有工具调用时提交`executing_tools`。
        7. 执行待执行调用（`ToolCallExecutor.execute_calls`）；Turn停在提问或审批的等待边界时返回该
           Turn，否则补记工具步骤说明后进入下一轮。

        每一步之前与关键提交之前检查取消令牌。任一步抛出的错误都不在这里处理，而由调用方
        （`BoundedTurnRun.run`）终结Turn。

        预算检查：采样之后Provider报告的Turn累计用量（Provider报告的Token数）超过
        `Budget.max_tokens`时以`budget_exceeded`失败；用量恰好等于上限时，没有工具调用的一步仍可
        正常关闭，有工具调用时不再调度工具，同样以`budget_exceeded`失败。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要推进的Turn：新接纳的Turn，或已通过续跑核对（`require_resumable_turn`）
                的Turn。
            token: 本次执行的取消令牌。

        Returns:
            停在等待边界（提问、审批）的Turn，或已经终结的Turn。

        Raises:
            KernelError: `budget_exceeded`（步数或Token预算耗尽、未知用量策略拒绝继续，或Overflow
                之后没有剩余预算）；`provider_context_overflow`（没有启用自动压缩时）；以及各
                协作者抛出的错误：Context准备、压缩、Artifact核对、Provider输出不合契约、工具
                执行与结果核对失败。
            TurnCancelled: 循环期间Turn被取消。
        """
        # 上一轮Provider报告了Context Overflow、本轮必须先做被动压缩时为True。
        reactive_compaction_required = False
        while True:
            token.checkpoint()
            thread = await self._services.store.get_thread(thread_id)
            turn = get_turn(thread, turn_id)
            # 停在`waiting_approval`时跳过采样，直接回到工具执行，由执行器消费审批决定。
            if turn.status != TurnStatus.WAITING_APPROVAL:
                # 第 1、2 步：进入`preparing_context`并核对预算，补记到期的请求说明。
                turn = await self._step.begin(thread_id, turn)
                # 本轮的模型步骤号，从 1 开始：已完成的模型步骤数加 1。
                model_step = turn.model_steps + 1
                await self._notices.append_request_notes(thread, turn)
                # 第 3 步：冻结本步的模型历史；之后Session再变化（例如Steering）也不影响本步请求。
                thread, history, reactive_compaction_required = await self._step.prepare_history(
                    thread_id, turn_id, model_step, token, reactive_compaction_required
                )
                turn = get_turn(thread, turn_id)
                token.checkpoint()
                # 第 4 步：选出工具并组装请求；返回时Turn已经提交`calling_model`。
                step_inputs = ModelStepInputs(
                    model_step=model_step,
                    history=history,
                    tool_selection=self._services.catalog.model_tools_for_turn(thread, turn),
                )
                # `input_token_upper_bound`是正式请求的输入 Token 上界，口径见
                # `agent.model_input_budget`：Provider实现了估算端口时是Provider给出的上界，
                # 否则是内核算出的上界（请求文本的UTF-8字节数，或锚点尝试的真实输入Token数加
                # 新增部分的字节数）。
                request, input_token_upper_bound = await self._request_builder.build_step_request(
                    thread, turn, step_inputs, token
                )
                # 第 5 步：采样；只有Context Overflow且启用了自动压缩时才重入，其余错误直接上抛。
                try:
                    recovery = await self._sampler.sample(
                        request,
                        token,
                        input_token_upper_bound,
                        exclusive_tool_groups=step_inputs.tool_selection.exclusive_tool_groups,
                    )
                except KernelError as error:
                    if (
                        error.code != "provider_context_overflow"
                        or self._services.compaction is None
                    ):
                        raise
                    await self._step.reenter_after_overflow(thread_id, turn_id)
                    reactive_compaction_required = True
                    continue
                # 第 6 步：重读采样落账后的Turn，先核对用量，再按有无待执行调用分流。
                turn = get_turn(await self._services.store.get_thread(thread_id), turn_id)
                calls = pending_calls(turn)
                if turn.usage.total_tokens > turn.budget.max_tokens:
                    raise KernelError("budget_exceeded", "Provider 报告的 Token 用量超过预算")
                if not calls:
                    finished = await self._close_tool_less_step(
                        thread_id, turn_id, request, recovery, token
                    )
                    if finished is None:
                        continue
                    return finished
                if turn.usage.total_tokens >= turn.budget.max_tokens:
                    raise KernelError("budget_exceeded", "Token 预算耗尽，停止调度工具")
                token.checkpoint()
                await self._services.transition_turn(thread_id, turn_id, TurnStatus.EXECUTING_TOOLS)
            # 第 7 步：执行待执行调用；停在提问或审批时返回，全部有结果时补记步骤说明后进入下一轮。
            waiting = await self._tool_executor.execute_calls(thread_id, turn_id, token)
            if waiting is not None:
                return waiting
            await self._notices.append_step_notice(thread_id, turn_id)

    async def _close_tool_less_step(
        self,
        thread_id: UUID,
        turn_id: UUID,
        request: ModelRequest,
        recovery: RecoverableReply | None,
        token: CancelToken,
    ) -> Turn | None:
        """关闭没有工具调用的一步：Turn完成时返回终结后的Turn，需要重入下一步时返回None。

        回复正常可用（`recovery`为None）时，先做会话基线的丢失复核（`baseline_loss_notice`）：发现
        改动丢失时补发的宿主说明使本步重入。随后由`ModelStepCloser.close_model_step`决定Turn进入
        `finalizing`还是回到`preparing_context`；进入`finalizing`时以`completed`终结Turn。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 本步没有待执行工具调用的Turn。
            request: 本步的正式模型请求，用来区分请求之后才到达的用户消息（Steering）。
            recovery: 采样判定的可恢复回复情况；回复正常可用时为None。
            token: 本次执行的取消令牌。

        Returns:
            Turn完成时为以`completed`请求终结后的Turn，实际终态由`TurnFinisher.finish`按持久
            事实修正；Turn回到`preparing_context`、需要进入下一轮时为None。

        Raises:
            KernelError: 基线复核、关闭步骤或终结失败。
            TurnCancelled: 复核期间Turn被取消。
        """
        token.checkpoint()
        if recovery is None:
            await self._notices.publish_session_baseline_notice(
                baseline_loss_notice, thread_id, turn_id, token
            )
        next_status = await self._step_closer.close_model_step(request, recovery=recovery)
        if next_status == TurnStatus.PREPARING_CONTEXT:
            return None
        return await self._finisher.finish(thread_id, turn_id, TurnStatus.COMPLETED, None)
