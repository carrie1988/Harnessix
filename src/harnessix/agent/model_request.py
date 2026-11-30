"""模型请求的组装：为一个模型步骤准备Context，核对费用与预算，组装正式请求并提交`calling_model`。

`ModelRequestBuilder`承担`AgentRuntime._drive`原先内联的这部分流程：调用Context Planner并提交检查
记录；核对已有模型尝试的费用；计算输入 Token 上界；计算本次请求允许的输出上限；提交`calling_model`后
组装正式请求。

本模块不负责：准备模型历史与压缩（`CompactionCoordinator`）、选择本步工具（`ToolCatalog`）、发出请求
与消费Provider流（`ModelSampler`），也不决定预算耗尽之后Turn如何结束（调用方终结Turn）。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from harnessix.agent.compaction_calibration import calibrated_limit
from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.model_input_budget import (
    model_input_token_upper_bound,
    request_input_token_upper_bound,
)
from harnessix.agent.ports import ModelToolSelection
from harnessix.agent.provider_stop import unknown_usage_stop
from harnessix.agent.turn_budget_compaction import (
    UnknownUsagePolicy,
    require_reserved_unknown_usage,
)
from harnessix.context.contracts import ContextBuildInput, ContextPrepared, PreparedContext
from harnessix.context.engine import ContextPreparationError
from harnessix.context.sources import ContextSourceError
from harnessix.context.tool_result_view import history_document
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ToolDescriptor
from harnessix.models.contracts import ModelInputTokenEstimator, ModelRequest
from harnessix.thread.models import Item, Thread, Turn, TurnStatus
from harnessix.thread.reducer import get_turn


def _model_input_token_upper_bound(
    history: Sequence[Item],
    tools: Sequence[ToolDescriptor],
    instructions: str | None,
    *,
    turn: Turn | None = None,
    model_step: int | None = None,
) -> int:
    """计算一个模型请求的输入 Token 上界：参数原样交给`model_input_token_upper_bound`。

    传入`turn`与`model_step`时，按该Turn已持久化的事实做增量计算。测试用同一个函数计算
    期望值，因此上界的口径只有这一处。

    Args:
        history: 本步冻结的模型历史。
        tools: 本步向模型展示的工具契约。
        instructions: Context Planner给出的指令；None表示没有指令。
        turn: 当前Turn的持久投影；None表示只做全额估算。
        model_step: 本步的模型步骤序号；None表示只做全额估算。

    Returns:
        输入 Token 上界（混合单位：UTF-8 字节数，或锚点尝试的真实输入 Token 数加新增部分的
        UTF-8 字节数），口径见`agent.model_input_budget`的模块文档字符串。
    """

    return model_input_token_upper_bound(
        history,
        tools,
        instructions,
        turn=turn,
        model_step=model_step,
    )


@dataclass(frozen=True, slots=True)
class ModelStepInputs:
    """一个模型步骤在准备阶段确定、组装模型请求时使用的输入。"""

    # 本步的模型步骤序号（从 1 开始，等于已用步数加 1）。
    model_step: int
    # 本步冻结的模型历史。
    history: tuple[Item, ...]
    # 本步向模型展示的工具与选择约束。
    tool_selection: ModelToolSelection


def _allowed_output_tokens(turn: Turn, output_limit: int, input_token_upper_bound: int) -> int:
    """计算本次请求允许的输出上限（正式请求的`remaining_tokens`）。

    公式：允许输出 = min(`output_limit`,
    `Budget.max_tokens` − Turn已记账用量 − 输入 Token 上界)。
    结果不大于 0 时，剩余预算连输入上界与最小输出都放不下，本次请求不发起。

    Args:
        turn: 提交`calling_model`之前的Turn快照，提供`budget.max_tokens`与已记账用量
            （Provider报告的Token数）。
        output_limit: 本步请求的输出上限，来源见`ModelRequestBuilder.build_step_request`。
            配置了Context Planner时是它的`reserved_output_tokens`，单位是Provider的Token；未配置
            时是`Budget.max_output_chars`的数值（Unicode字符数的上限），原样当作输出Token上限使用。
        input_token_upper_bound: 本次请求的输入 Token 上界，混合单位，可直接与Provider报告的
            Token数相加减，口径见`request_input_token_upper_bound`。

    Returns:
        允许的输出上限，大于0；作为正式请求的`remaining_tokens`。

    Raises:
        KernelError: `budget_exceeded`，结果不大于 0。
    """
    allowed_output_tokens = min(
        output_limit,
        turn.budget.max_tokens - turn.usage.total_tokens - input_token_upper_bound,
    )
    if allowed_output_tokens <= 0:
        raise KernelError(
            "budget_exceeded",
            "模型请求的保守输入与最小输出超过剩余Token预算",
        )
    return allowed_output_tokens


def _formal_request(
    candidate: ModelRequest,
    step_inputs: ModelStepInputs,
    turn: Turn,
    input_token_upper_bound: int,
    allowed_output_tokens: int,
) -> ModelRequest:
    """在候选请求的基础上组装正式请求。

    与候选请求的区别：步骤序号取提交`calling_model`之后的Turn；候选请求预付了输入上界时，正式请求
    换成`input_token_upper_bound`；输出上限换成`_allowed_output_tokens`的结果。其余字段与候选请求
    相同。

    Args:
        candidate: 估算输入时使用的候选请求。
        step_inputs: 本步冻结的模型历史与工具选择。
        turn: 提交`calling_model`之后的Turn快照；`model_steps`就是本步序号。
        input_token_upper_bound: 按候选请求得到的输入 Token 上界
            （`request_input_token_upper_bound`的结果）。
        allowed_output_tokens: `_allowed_output_tokens`算出的输出上限。

    Returns:
        交给`ModelSampler.sample`的正式请求。
    """
    tool_selection = step_inputs.tool_selection
    return ModelRequest(
        thread_id=candidate.thread_id,
        turn_id=candidate.turn_id,
        step=turn.model_steps,
        history=step_inputs.history,
        tools=tool_selection.tools,
        instructions=candidate.instructions,
        budget=turn.budget,
        consumed_usage=candidate.consumed_usage,
        input_tokens_upper_bound=(
            input_token_upper_bound if candidate.input_tokens_upper_bound is not None else None
        ),
        remaining_calls=candidate.remaining_calls,
        remaining_tokens=allowed_output_tokens,
        tool_choice=tool_selection.choice,
        forced_tool=tool_selection.forced_tool,
        tool_notice=tool_selection.notice,
        notes_in_history=candidate.notes_in_history,
    )


def _require_known_or_reserved_usage(unknown_usage: UnknownUsagePolicy, turn: Turn) -> None:
    """核对已有模型尝试的费用允许发起下一次付费请求。

    未知用量策略`unknown_usage`允许继续时，只要求未知用量的预留没有耗尽Token预算
    （`require_reserved_unknown_usage`）；不允许继续时，只要有一次已结束的尝试没有完整报回用量，
    就停止。

    Args:
        unknown_usage: Runtime的未知用量策略（`RuntimeOptions.unknown_usage`）。
        turn: 当前Turn的持久投影。

    Raises:
        KernelError: 预留已耗尽预算，或存在用量未完整报回的已结束尝试（见
            `unknown_usage_stop`）。
    """
    if unknown_usage.continues(turn):
        require_reserved_unknown_usage(turn)
    elif any(
        attempt.status != "running" and attempt.usage.completeness != "complete"
        for attempt in turn.accounted_attempts
    ):
        raise unknown_usage_stop(turn, "已有模型尝试未完整上报用量，禁止发起下一付费请求")


async def _prepare_context(
    services: KernelServices,
    thread: Thread,
    turn: Turn,
    step_inputs: ModelStepInputs,
    token: CancelToken,
) -> tuple[Thread, PreparedContext] | None:
    """在一个`context`遥测区间内为本步规划Context，并提交其检查记录；未配置Planner时返回None。

    Planner收到本步模型历史的文档、本步工具契约的紧凑JSON，以及按真实窗口校准的输入上限
    （`calibrated_limit`）。检查记录（`ContextPrepared`）提交后经过
    `runtime.after_context_prepared`故障注入点。

    流程：
    1. 两种Planner都未配置时返回None，不开遥测区间；
    2. 检查取消后组装`ContextBuildInput`，调用异步Planner（优先）或同步Planner；Planner抛出的
       `ContextPreparationError`与`ContextSourceError`换成同错误码的`KernelError`，不写任何事实；
    3. 再次检查取消，提交`ContextPrepared`检查记录；提交失败时异常原样抛出；
    4. 经过故障注入点，上报Context遥测，以`ok`结束遥测区间。

    Args:
        services: 内核共用依赖，提供Planner、提交方法、遥测与故障注入点。
        thread: 准备阶段末尾的Thread快照。
        turn: `thread`中的当前Turn。
        step_inputs: 本步的步骤序号、冻结的模型历史与工具选择。
        token: 本Turn的取消令牌。

    Returns:
        提交后的Thread与Planner的结果；未配置Context Planner时为None。

    Raises:
        KernelError: Planner拒绝（错误码沿用`ContextPreparationError`的错误码）、Context来源失败
            （沿用`ContextSourceError`的错误码与可重试标记），或提交失败。
        TurnCancelled: 规划期间Turn被取消。
    """
    if services.context is None and services.async_context is None:
        return None
    thread_id, turn_id = thread.thread_id, turn.turn_id
    with services.telemetry.operation(
        "context",
        thread_id=thread_id,
        turn_id=turn_id,
        step=turn.model_steps + 1,
    ) as operation:
        token.checkpoint()
        try:
            context_request = ContextBuildInput(
                thread_id=thread_id,
                turn_id=turn_id,
                model_step=step_inputs.model_step,
                workspace=thread.workspace,
                input_limit_tokens=calibrated_limit(services.options.compaction_window, thread),
                history_documents=tuple(history_document(item) for item in step_inputs.history),
                tool_documents=tuple(
                    json.dumps(
                        definition.model_dump(mode="json"),
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    for definition in step_inputs.tool_selection.tools
                ),
            )
            if services.async_context is not None:
                prepared = await services.async_context.prepare(context_request, token)
            else:
                assert services.context is not None
                prepared = services.context.prepare(context_request)
        except ContextPreparationError as error:
            raise KernelError(error.code, error.message) from None
        except ContextSourceError as error:
            raise KernelError(error.code, error.message, retryable=error.retryable) from None
        token.checkpoint()
        thread = await services.commit(
            thread_id,
            turn_id,
            [ContextPrepared(inspection=prepared.inspection)],
        )
        services.fault("runtime.after_context_prepared")
        services.telemetry.context(prepared.inspection)
        operation.finish("ok")
        return thread, prepared


class ModelRequestBuilder:
    """为Turn循环的一个模型步骤准备Context并组装正式模型请求。

    生命周期：`AgentRuntime.__init__`创建一个实例，实例随Runtime存续。
    所有权：本类没有状态；输入全部来自调用方给出的Thread、Turn与`ModelStepInputs`。
    并发：同一Turn的步骤由驱动该Turn的单个Task顺序调用；提交经`KernelServices`在内部取Thread锁，
    调用方不得已持有该Thread的锁。
    """

    def __init__(self, services: KernelServices) -> None:
        """记下共用依赖。

        Args:
            services: 本Runtime实例的内核共用依赖，由`AgentRuntime.__init__`创建。
        """
        self._services = services

    async def build_step_request(
        self,
        thread: Thread,
        turn: Turn,
        step_inputs: ModelStepInputs,
        token: CancelToken,
    ) -> tuple[ModelRequest, int]:
        """准备本步的Context（配置了Context Planner时），再组装正式模型请求并提交`calling_model`。

        本步请求的输出上限（`output_limit`）：
        - 配置了Context Planner时取它给出的`reserved_output_tokens`（Provider的Token，产品里等于
          Profile链的`max_output_tokens`）。`Budget.max_output_chars`是Unicode字符数，只限制流里的
          正文与工具参数（`model_output_too_large`），不再压低这个上限。
        - 未配置时内核没有以Token计的输出上限来源（端点的`max_output_tokens`只在Provider内部），
          沿用`Budget.max_output_chars`的数值。这个值同时是每次模型尝试的保守预留
          （`model_sampling`）；改成剩余的全部Token预算的话，同一步里的任何重试都会因预留超出预算
          而被拒绝。
        该值随后决定请求的`remaining_tokens`，详见`_model_request`。

        Args:
            thread: 准备阶段末尾的Thread快照（模型历史已提交）。
            turn: `thread`中的当前Turn，状态是`preparing_context`。
            step_inputs: 本步的步骤序号、冻结的模型历史与工具选择。
            token: 本Turn的取消令牌。

        Returns:
            正式请求，以及它的输入 Token 上界（口径见`agent.model_input_budget`）。

        Raises:
            KernelError: Context准备失败，或请求的预算核对失败（见`_prepare_context`、
                `_model_request`）。
            TurnCancelled: 准备期间Turn被取消。
        """
        instructions: str | None = None
        # 本步请求的输出上限。名字不写单位，因为单位取决于是否配置了Context Planner：未配置时是
        # `Budget.max_output_chars`的数值（Unicode字符数的上限），原样当作输出Token上限使用，原因见
        # 上面的文档字符串；配置了时在下面换成Planner预留的输出Token数。
        output_limit = turn.budget.max_output_chars
        context = await _prepare_context(self._services, thread, turn, step_inputs, token)
        if context is not None:
            thread, prepared = context
            instructions = prepared.instructions
            # 有Planner时只用它预留的输出Token，字符上限不参与。
            output_limit = prepared.inspection.limits.reserved_output_tokens
            turn = get_turn(thread, turn.turn_id)
        return await self._model_request(
            thread.thread_id, turn, step_inputs, instructions, output_limit
        )

    async def _model_request(
        self,
        thread_id: UUID,
        turn: Turn,
        step_inputs: ModelStepInputs,
        instructions: str | None,
        output_limit: int,
    ) -> tuple[ModelRequest, int]:
        """核对费用与预算后组装本步的正式模型请求，并提交`calling_model`状态。

        步骤：
        1. 核对已有尝试的费用（`_require_known_or_reserved_usage`）。
        2. 计算输入 Token 上界。先组装候选请求：Provider支持输入估算
           （`ModelInputTokenEstimator`）时，候选请求为预算说明预付最长合法的数字
           （`input_tokens_upper_bound = Budget.max_tokens`），再按候选请求重新计算
           （`request_input_token_upper_bound`）。
        3. 计算本次请求允许的输出上限（`_allowed_output_tokens`）。
        4. 提交`calling_model`，再组装正式请求（`_formal_request`）：输入上界换成第 2 步的结果，
           输出上限换成第 3 步的结果。

        Args:
            thread_id: Turn所在的Thread。
            turn: 准备阶段末尾的Turn快照。
            step_inputs: 本步的步骤序号、冻结的模型历史与工具选择。
            instructions: Context Planner给出的指令；未配置Planner时为None。
            output_limit: 本步请求的输出上限，来源与单位见`build_step_request`：配置了Context
                Planner时是Provider的Token数，未配置时是`Budget.max_output_chars`的数值。

        Returns:
            正式请求，以及它的输入 Token 上界（口径见`agent.model_input_budget`）。

        Raises:
            KernelError: 第 1 步费用不明且不允许按预留继续；第 3 步`budget_exceeded`；状态提交失败。
        """
        turn_id = turn.turn_id
        tool_selection = step_inputs.tool_selection
        # 第 1 步：已有尝试费用不明且策略不允许继续时，在这里停止，不提交任何事实。
        _require_known_or_reserved_usage(self._services.options.unknown_usage, turn)
        # 第 2 步：先用内核算出的上界；Provider有估算端口时，再按候选请求换成Provider给出的上界。
        input_token_upper_bound = _model_input_token_upper_bound(
            step_inputs.history,
            tool_selection.tools,
            instructions,
            turn=turn,
            model_step=step_inputs.model_step,
        )
        input_budget_aware = isinstance(self._services.provider, ModelInputTokenEstimator)
        candidate = ModelRequest(
            thread_id=thread_id,
            turn_id=turn_id,
            step=step_inputs.model_step,
            history=step_inputs.history,
            tools=tool_selection.tools,
            instructions=instructions,
            budget=turn.budget,
            consumed_usage=(turn.usage if input_budget_aware else None),
            # 先为预算说明预付最长合法数字；正式请求换成较短的实际上界。
            input_tokens_upper_bound=(turn.budget.max_tokens if input_budget_aware else None),
            remaining_calls=(
                self._services.options.unknown_usage.request_slots(turn)
                if input_budget_aware and self._services.compaction is not None
                else None
            ),
            remaining_tokens=output_limit,
            tool_choice=tool_selection.choice,
            forced_tool=tool_selection.forced_tool,
            tool_notice=tool_selection.notice,
            notes_in_history=self._services.options.history_notes,
        )
        input_token_upper_bound = request_input_token_upper_bound(
            self._services.provider, candidate, turn, input_token_upper_bound
        )
        # 第 3 步：输出上限放不下时抛出`budget_exceeded`，此时Turn仍停在`preparing_context`。
        allowed_output_tokens = _allowed_output_tokens(turn, output_limit, input_token_upper_bound)
        # 第 4 步：先提交`calling_model`（步数在此加 1），再按提交后的Turn组装正式请求。
        thread = await self._services.transition_turn(thread_id, turn_id, TurnStatus.CALLING_MODEL)
        turn = get_turn(thread, turn_id)
        request = _formal_request(
            candidate, step_inputs, turn, input_token_upper_bound, allowed_output_tokens
        )
        return request, input_token_upper_bound
