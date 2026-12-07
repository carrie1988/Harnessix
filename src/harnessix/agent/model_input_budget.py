"""Turn Token 预算准入使用的模型请求“输入 Token 上界”。

输入 Token 上界（变量名写作`*_input_token_upper_bound`）是一个保守上界：它不小于Provider将为这次
请求报告的真实输入Token数，所以可以直接与`Budget.max_tokens`、Provider报告的用量相加减和比较，在发出
请求之前判断剩余的Turn预算放不放得下。它是混合单位的量，不是对真实Token数的估计：

- 文本部分按UTF-8字节数计（估算器`utf8-bytes/v1`，每个字节计 1）。一个Provider Token至少对应一个
  UTF-8字节，所以同一段文本的字节数不小于它的Token数；
- 锚点部分是上一次完整成功的请求由Provider报告的真实输入Token数；
- 增量部分另加固定余量`INCREMENTAL_REQUEST_OVERHEAD_TOKEN_UPPER_BOUND`。

按字节计的部分通常比真实Token数大数倍，所以Turn预算快用完时，请求会比按真实Token计算更早被拒
（`budget_exceeded`）。产品保留这一严格上界语义：只要上界成立、Provider也遵守请求的输出上限，发出的
请求就不会因为输入被估小而让累计用量超出`Budget.max_tokens`。

两条路径：
- 内核自己的估算（`model_input_token_upper_bound`）：没有可用锚点时就是请求文本的UTF-8字节数；历史只
  追加时，以上一次完整成功尝试Provider报告的输入Token数为锚点，只给新增部分加UTF-8字节数与固定余量。
- Provider提供输入估算端口（`ModelInputTokenEstimator`）时（`request_input_token_upper_bound`）：
  用Provider按出站格式给出的上界；同一模型且前缀未变时，以锚点加Provider给出的增量上界收紧。
锚点只在持久的模型历史检查记录证明“上一请求的历史是本次历史的前缀”时使用，否则回退到全额估算。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from harnessix.context.contracts import ContextInspectionRecord
from harnessix.context.engine import estimate_tokens
from harnessix.context.tool_result_contracts import ModelHistoryInspectionRecord
from harnessix.context.tool_result_view import history_document
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ToolDescriptor
from harnessix.domain.usage import ModelAttempt
from harnessix.models.contracts import (
    ModelInputTokenEstimator,
    ModelProvider,
    ModelRequest,
)
from harnessix.thread.models import Item, Turn

# 上一轮 Provider 用量已包含旧请求封装；为新增消息边界保留固定余量，
# 避免预算安全依赖某个 Provider 的私有 Tokenizer。
# 单位是输入 Token 上界（见模块文档字符串）：增量估算把它加在锚点的真实Token数上，
# `models/openai_chat.py`的输入估算端口把它加在出站JSON的UTF-8字节数上，两处都是 512。
INCREMENTAL_REQUEST_OVERHEAD_TOKEN_UPPER_BOUND = 512


def model_input_token_upper_bound(
    history: Sequence[Item],
    tools: Sequence[ToolDescriptor],
    instructions: str | None,
    *,
    turn: Turn | None = None,
    model_step: int | None = None,
) -> int:
    """计算下一请求的输入 Token 上界；安全时以持久 Provider 用量为锚点收紧。

    首次请求及历史改写使用请求文本的 UTF-8 字节数。对于仅追加历史的后续请求，以上一轮
    Provider 上报的实际输入为更紧的持久锚点，只累加新历史；旧事件没有工具
    目录指纹，因此当前工具目录始终全额计入。未变化的运行指令由持久 Context
    指纹证明，不保存其正文副本。

    流程：
    1. 全额估算：每个历史Item的规范JSON、每个工具契约的紧凑JSON与指令正文，按UTF-8字节数相加
       （`full_input_utf8_bytes`）；
    2. 没有给出`turn`或`model_step`时直接返回全额估算（压缩摘要请求走这条路径）；
    3. 取本步之前最后一次完整成功、用量完整的主模型尝试作锚点；以下任一条不成立时返回全额估算：
       锚点存在且报告了输入Token数；锚点步骤与本步都有模型历史检查记录；本步检查记录的Item数与
       摘要与`history`一致；锚点步骤记录的Item数不超过`history`，且`history`的同长前缀摘要与它一致
       （证明历史只追加）；
    4. 增量估算 = 锚点的真实输入Token数 + 新增历史Item的UTF-8字节数 + 全部工具契约的UTF-8字节数
       + 指令的UTF-8字节数（只有指令无法证明未变时才计入）
       + `INCREMENTAL_REQUEST_OVERHEAD_TOKEN_UPPER_BOUND`。

    Args:
        history: 本次请求的模型历史，按顺序排列。
        tools: 本次请求向模型展示的工具契约。
        instructions: 本次请求的指令正文；None表示没有指令。
        turn: 当前Turn的持久投影；None表示不使用锚点，只做全额估算。
        model_step: 本次请求的模型步骤序号；None表示不使用锚点，只做全额估算。

    Returns:
        输入 Token 上界（混合单位，见模块文档字符串），可直接与`Budget.max_tokens`比较：全额估算时
        就是请求文本的UTF-8字节数；增量估算时是锚点尝试Provider报告的真实输入Token数，加上新增部分
        的UTF-8字节数与固定余量。
    """

    history_documents = tuple(history_document(item) for item in history)
    tool_documents = tuple(tool_document(tool) for tool in tools)
    full_input_utf8_bytes = sum(estimate_tokens(document) for document in history_documents)
    full_input_utf8_bytes += sum(estimate_tokens(document) for document in tool_documents)
    full_input_utf8_bytes += estimate_tokens(instructions or "")
    if turn is None or model_step is None:
        return full_input_utf8_bytes

    anchor = _previous_completed_attempt(turn, model_step)
    previous_history = _history_inspection(turn, anchor.step) if anchor is not None else None
    current_history = _history_inspection(turn, model_step)
    if (
        anchor is None
        or anchor.usage.input_tokens is None
        or previous_history is None
        or current_history is None
        or current_history.history_items != len(history_documents)
        or _history_digest(history_documents) != current_history.view_history_sha256
        or previous_history.history_items > len(history_documents)
        or _history_digest(history_documents[: previous_history.history_items])
        != previous_history.view_history_sha256
    ):
        return full_input_utf8_bytes

    new_history_utf8_bytes = sum(
        estimate_tokens(document)
        for document in history_documents[previous_history.history_items :]
    )
    instruction_utf8_bytes = 0
    previous_context = _context_inspection(turn, anchor.step)
    current_context = _context_inspection(turn, model_step)
    if not _instructions_unchanged(previous_context, current_context, instructions):
        instruction_utf8_bytes = estimate_tokens(instructions or "")

    return (
        anchor.usage.input_tokens
        + new_history_utf8_bytes
        + sum(estimate_tokens(document) for document in tool_documents)
        + instruction_utf8_bytes
        + INCREMENTAL_REQUEST_OVERHEAD_TOKEN_UPPER_BOUND
    )


def request_input_token_upper_bound(
    provider: ModelProvider, request: ModelRequest, turn: Turn, kernel_input_token_upper_bound: int
) -> int:
    """旧 Provider 原样回退；新端口按出站输入估算，持久锚点必须同模型且前缀不变。

    流程：
    1. Provider没有实现`ModelInputTokenEstimator`时返回`kernel_input_token_upper_bound`；
    2. 读取并校验Provider的估算身份（Provider种类, 模型），再请Provider估算整个请求的输入上界；
    3. 取本步之前最后一次完整成功、用量完整的尝试作锚点，要求它的Provider与请求模型等于估算身份、
       实际模型等于请求模型；锚点不存在，或本步与锚点步骤的模型历史检查记录不能证明锚点历史是
       本次历史的前缀时，返回第 2 步的整体上界；
    4. 否则返回整体上界与“锚点输入Token数 + Provider给出的前缀之外部分的上界”中较小的一个。

    Args:
        provider: 本次请求使用的主模型Provider。
        request: 候选模型请求（`ModelRequestBuilder._model_request`组装，`step`是本步序号）。
        turn: 当前Turn的持久投影，提供锚点尝试与模型历史检查记录。
        kernel_input_token_upper_bound: 内核自己算出的输入 Token 上界
            （`model_input_token_upper_bound`的结果，混合单位，见模块文档字符串），Provider没有
            估算端口时原样返回。

    Returns:
        输入 Token 上界。Provider有估算端口时，口径是Provider估算端口给出的上界
        （`OpenAIChatProvider`按出站JSON的UTF-8字节数加固定余量计；锚点部分是Provider报告的真实
        输入Token数）；否则就是`kernel_input_token_upper_bound`。

    Raises:
        KernelError: `invalid_provider_output`，Provider的估算身份无效，或估算抛出异常、返回的
            不是正整数。
    """
    if not isinstance(provider, ModelInputTokenEstimator):
        return kernel_input_token_upper_bound
    identity = _provider_identity(provider)

    def provider_input_token_upper_bound(*, prefix_items: int = 0) -> int:
        """请Provider给出本次请求的输入 Token 上界；`prefix_items`大于0时只计前缀之外的部分。

        Args:
            prefix_items: 已证明重复发送、不再计入的历史Item数；0表示估算整个请求。

        Returns:
            Provider给出的正整数上界。

        Raises:
            KernelError: `invalid_provider_output`，Provider估算失败或结果无效。
        """
        return _provider_bound(
            lambda: provider.estimate_input_tokens(request, prefix_items=prefix_items)
        )

    whole_request_input_token_upper_bound = provider_input_token_upper_bound()
    anchor = _anchored_attempt(turn, request.step, identity)
    previous = _history_inspection(turn, anchor.step) if anchor is not None else None
    documents = tuple(history_document(item) for item in request.history)
    if (
        anchor is None
        or previous is None
        or not _view_matches(_history_inspection(turn, request.step), documents)
        or previous.history_items > len(documents)
        or not _view_matches(previous, documents[: previous.history_items])
    ):
        return whole_request_input_token_upper_bound
    # 由 Provider 证明新增封装上界，不在 Runtime 中相减任意第三方的两个估算值。
    return min(
        whole_request_input_token_upper_bound,
        anchor.input_tokens + provider_input_token_upper_bound(prefix_items=previous.history_items),
    )


@dataclass(frozen=True, slots=True)
class _InputAnchor:
    """用作输入估算锚点的一次已完成尝试：它所在的步骤，以及Provider报告的输入Token数。

    只由`_anchored_attempt`创建，供`request_input_token_upper_bound`使用；不可变。
    """

    # 锚点尝试所属的模型步骤序号，用于找到该步骤的模型历史检查记录。
    step: int
    # 锚点尝试Provider报告的输入Token数（用量完整）。
    input_tokens: int


def _provider_identity(provider: ModelInputTokenEstimator) -> tuple[str, str]:
    """读取并校验Provider的输入估算身份。

    Args:
        provider: 实现了输入估算端口的Provider。

    Returns:
        （Provider种类, 模型）二元组，两项都是非空字符串。

    Raises:
        KernelError: `invalid_provider_output`，读取身份时抛出异常，或身份不是两个非空字符串组成的
            元组。
    """
    try:
        identity = provider.input_token_identity
        if (
            type(identity) is not tuple
            or len(identity) != 2
            or any(type(part) is not str or not part for part in identity)
        ):
            raise ValueError("输入估算身份无效")
    except Exception:
        raise KernelError("invalid_provider_output", "Provider 输入预算身份无效") from None
    return identity


def _provider_bound(estimate: Callable[[], int]) -> int:
    """调用Provider的输入估算并校验结果；Provider的任何异常都换成稳定的内核错误。

    Args:
        estimate: 不带参数、调用一次`ModelInputTokenEstimator.estimate_input_tokens`的函数。

    Returns:
        估算结果，保证是正整数。

    Raises:
        KernelError: `invalid_provider_output`，估算抛出异常，或返回的不是正整数（`bool`也被拒绝）。
    """
    try:
        value = estimate()
        if type(value) is not int or value <= 0:
            raise ValueError("输入估算必须是正整数")
        return value
    except Exception:
        raise KernelError("invalid_provider_output", "Provider 输入预算估算失败") from None


def _anchored_attempt(
    turn: Turn, model_step: int, identity: tuple[str, str]
) -> _InputAnchor | None:
    """找出可作输入锚点的尝试：上一完整成功请求，且请求与实际模型都与当前估算身份一致。

    Args:
        turn: 当前Turn的持久投影。
        model_step: 本次请求的模型步骤序号；只考虑更早步骤的尝试。
        identity: Provider的估算身份（Provider种类, 模型）。

    Returns:
        锚点的步骤与输入Token数；本步之前没有完整成功且用量完整的尝试、它没有报告输入Token数、
        它的（Provider, 请求模型）与`identity`不同，或实际模型与请求模型不同时返回None。
    """
    anchor = _previous_completed_attempt(turn, model_step)
    if (
        anchor is None
        or anchor.usage.input_tokens is None
        or identity != (anchor.provider, anchor.requested_model)
        or anchor.actual_model != anchor.requested_model
    ):
        return None
    return _InputAnchor(anchor.step, anchor.usage.input_tokens)


def _view_matches(
    inspection: ModelHistoryInspectionRecord | None, documents: Sequence[str]
) -> bool:
    """判断一条模型历史检查记录是否证明了这组历史文档：Item数与摘要都相同。

    Args:
        inspection: 某个步骤持久化的模型历史检查记录；None表示该步骤没有记录。
        documents: 待核对的历史Item规范JSON文档，按顺序排列。

    Returns:
        记录存在、`history_items`等于文档数且`view_history_sha256`等于文档摘要时为True，否则False。
    """
    return (
        inspection is not None
        and inspection.history_items == len(documents)
        and _history_digest(documents) == inspection.view_history_sha256
    )


def tool_document(tool: ToolDescriptor) -> str:
    """把一个工具契约写成紧凑、键有序的JSON文本，用于估算它在请求里占的大小。

    Context规划、输入上界与按需加载的字节上限（ADR 0209）都按这一种写法计量。

    Args:
        tool: 工具契约。

    Returns:
        不转义非ASCII字符、键排序、无多余空白的JSON文本。
    """
    return json.dumps(
        tool.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _history_digest(documents: Sequence[str]) -> str:
    """计算一组历史文档作为JSON数组的SHA-256摘要，与检查记录的`view_history_sha256`同一算法。

    规范JSON数组就是各元素的规范JSON以逗号相连、两端加方括号（见
    `context/tool_result_view._array_digest`）。

    Args:
        documents: 历史Item的规范JSON文档（`history_document`的结果），按顺序排列。

    Returns:
        64位小写十六进制摘要。
    """
    return hashlib.sha256(("[" + ",".join(documents) + "]").encode()).hexdigest()


def _previous_completed_attempt(turn: Turn, model_step: int) -> ModelAttempt | None:
    """找出本步之前最后一次完整成功、且用量完整报回的主模型尝试。

    Args:
        turn: 当前Turn的持久投影。
        model_step: 本次请求的模型步骤序号；只考虑步骤号更小的尝试。

    Returns:
        按记录顺序最后一个符合条件的尝试；没有时返回None。
    """
    candidates = tuple(
        attempt
        for attempt in turn.model_attempts
        if attempt.step < model_step
        and attempt.status == "completed"
        and attempt.usage.completeness == "complete"
    )
    return candidates[-1] if candidates else None


def _history_inspection(turn: Turn, model_step: int) -> ModelHistoryInspectionRecord | None:
    """取某个模型步骤最近一次持久化的模型历史检查记录。

    同一步骤有多条记录时取最后一条。

    Args:
        turn: 当前Turn的持久投影。
        model_step: 要查找的模型步骤序号。

    Returns:
        该步骤的最后一条记录；没有时返回None。
    """
    return next(
        (
            inspection
            for inspection in reversed(turn.model_history_inspections)
            if inspection.model_step == model_step
        ),
        None,
    )


def _context_inspection(turn: Turn, model_step: int) -> ContextInspectionRecord | None:
    """取某个模型步骤最近一次持久化的Context检查记录。

    Args:
        turn: 当前Turn的持久投影。
        model_step: 要查找的模型步骤序号。

    Returns:
        该步骤的最后一条记录；没有时（例如未配置Context Planner）返回None。
    """
    return next(
        (
            inspection
            for inspection in reversed(turn.context_inspections)
            if inspection.model_step == model_step
        ),
        None,
    )


def _instructions_unchanged(
    previous: ContextInspectionRecord | None,
    current: ContextInspectionRecord | None,
    instructions: str | None,
) -> bool:
    """判断本步指令与锚点步骤的指令能否被证明相同，相同时增量估算不再计入指令。

    Args:
        previous: 锚点步骤的Context检查记录；None表示该步骤没有记录。
        current: 本步的Context检查记录；None表示本步没有记录。
        instructions: 本步的指令正文；None表示没有指令。

    Returns:
        两条记录都存在且指令指纹相同时为True；两条记录都不存在且本步没有指令时为True；
        其他情况为False（指令按全额计入）。
    """
    if previous is None or current is None:
        return previous is None and current is None and instructions is None
    return previous.instruction_fingerprint == current.instruction_fingerprint
