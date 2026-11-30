"""持久Agent状态机：把Agent生命周期映射为稳定Trace与指标属性。

`KernelTelemetry`是内核唯一的遥测出口：操作区间（Span加操作计数与耗时指标）、Token用量、Context与
模型历史的大小、Turn终态与Thread生命周期。标签只取有限集合（操作名、结果、失败类别、组件名），
不写Prompt、工具正文或异常原文。导出端任何一次失败都让本实例永久降级为不导出，遥测失败从不改变
业务结果，也不回滚已提交的事实。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from time import monotonic
from typing import Literal
from uuid import UUID

from harnessix.context.contracts import (
    ContextInspectionRecord,
    ContextInspectionV2,
    ContextInspectionV3,
)
from harnessix.context.tool_result_contracts import ModelHistoryInspectionRecord
from harnessix.domain.cancellation import TurnCancelled
from harnessix.domain.errors import AgentFailure, FailureCategory, KernelError
from harnessix.domain.models import TraceContext
from harnessix.observability.core import Observability, ObservabilitySpan
from harnessix.thread.models import Turn, Usage

# 本模块的日志器，只用于记录“可观测性输出失败、已降级”这一条警告。
_LOGGER = logging.getLogger(__name__)
# 内核操作区间的名字：Span名是`harnessix.agent.<名字>`，也是指标标签`operation`的取值。
# `turn`：`run_turn`、`resume_turn`驱动一个Turn；`model`：一次模型采样；`tool`：一次工具调用；
# `approval`：答复审批；`cancel`：取消；`recovery`：启动时恢复一个Thread；`context`：准备Context；
# `history`：准备模型历史；`compaction`：一次压缩；`retry`：Retry一个Turn。
OperationName = Literal[
    "turn",
    "model",
    "tool",
    "approval",
    "cancel",
    "recovery",
    "context",
    "history",
    "compaction",
    "retry",
]
# Thread生命周期指标的动作标签：恢复（`resume_thread`）、Fork（`fork_thread`）、
# 归档（`archive_thread`）。
ThreadLifecycleAction = Literal["resume", "fork", "archive"]
# Thread生命周期指标的结果标签：`completed`成功执行；`idempotent`重复请求返回了已有结果；
# `rejected`请求被拒绝（抛出了`KernelError`）。
ThreadLifecycleOutcome = Literal["completed", "idempotent", "rejected"]
# 操作结果标签允许的取值；`Operation.finish`收到集合以外的值时一律记为`failed`，保证标签基数有界。
_OUTCOMES = frozenset(
    {
        "ok",
        "completed",
        "failed",
        "cancelled",
        "interrupted",
        "waiting_approval",
        "approved",
        "rejected",
        "succeeded",
        "unknown",
        "cancelling",
    }
)


class Operation:
    """一个操作区间的结果记录，由`KernelTelemetry.operation`创建并交给区间内的代码。

    区间内的代码调用`finish`写下结果；区间结束时`KernelTelemetry.operation`读取`outcome`与`category`
    作为Span属性与指标标签。区间内没有调用`finish`且正常退出时结果是`ok`；异常退出时由
    `_finish_on_exception`按异常类型写入。只在创建它的那个Task里使用。

    Attributes:
        bind_turn: 把操作关联到一个Turn身份的回调；接纳Turn后调用，把Span属性`turn_id`改为
            实际的Turn身份。没有Span时什么都不做。
        outcome: 结果标签，取值属于`_OUTCOMES`；初始为`ok`。
        category: 失败类别；成功、取消中或没有失败时为None。
    """

    def __init__(self, bind_turn: Callable[[UUID], None]) -> None:
        """创建初始结果为`ok`、没有失败类别的记录。

        Args:
            bind_turn: 把Span属性`turn_id`改为给定Turn身份的回调。
        """
        self.bind_turn = bind_turn
        self.outcome = "ok"
        self.category: FailureCategory | None = None

    def finish(self, outcome: str, failure: AgentFailure | None = None) -> None:
        """写下操作结果与失败类别；可以多次调用，以最后一次为准。

        Args:
            outcome: 结果标签；不在`_OUTCOMES`里的值记为`failed`。
            failure: 失败；提供时失败类别取`failure.category`。没有提供时，`outcome`为`unknown`
                记为`interrupted`类别，为`failed`记为`internal`类别，其余没有类别。
        """
        self.outcome = outcome if outcome in _OUTCOMES else "failed"
        self.category = (
            failure.category
            if failure
            else (
                FailureCategory.INTERRUPTED
                if outcome == "unknown"
                else FailureCategory.INTERNAL
                if outcome == "failed"
                else None
            )
        )


def _finish_on_exception(result: Operation, error: BaseException) -> None:
    """按离开操作区间的异常记录操作结果。

    `TurnCancelled`与`asyncio.CancelledError`记为`cancelled`；`KernelError`记为`failed`并带上它的
    失败；其余`Exception`记为`failed`（`runtime_error`，不记录异常正文）；不是`Exception`的
    `BaseException`（例如`KeyboardInterrupt`）记为`interrupted`。

    Args:
        result: 要写入结果的操作记录。
        error: 离开操作区间的异常；本函数不处理、不吞掉它，调用方随后原样重新抛出。
    """
    if isinstance(error, TurnCancelled | asyncio.CancelledError):
        result.finish("cancelled", AgentFailure(code="cancelled", message="操作被取消"))
    elif isinstance(error, KernelError):
        result.finish("failed", error.to_failure())
    elif isinstance(error, Exception):
        result.finish("failed", AgentFailure(code="runtime_error", message="操作失败"))
    else:
        result.finish("interrupted", AgentFailure(code="process_interrupted", message="操作中断"))


class KernelTelemetry:
    """有限标签、无业务异常泄漏、导出失败不干扰执行。

    `AgentRuntime.__init__`用宿主注入的`Observability`创建一个实例，经`KernelServices.telemetry`
    交给全部协作者。每次导出都包在`try`里：导出端第一次抛出异常时实例进入降级状态，记一条警告，
    此后的全部导出调用直接跳过；降级不可恢复，直到Runtime重建。

    Attributes:
        observability: 宿主注入的可观测性端口（Trace与指标）。
    """

    def __init__(self, observability: Observability) -> None:
        """记下可观测性端口，初始为未降级。

        Args:
            observability: 宿主注入的可观测性端口；宿主未配置时`AgentRuntime`传入不导出的
                `NoOpObservability`。
        """
        self.observability = observability
        # 为真表示导出端已失败过一次，此后不再调用`observability`。
        self._broken = False

    def _degrade(self) -> None:
        """把实例切到降级状态并记一条警告；已降级时什么都不做。日志本身失败也被忽略。"""
        if not self._broken:
            self._broken = True
            try:
                _LOGGER.warning("Agent 可观测性输出失败，当前宿主已降级为无导出")
            except Exception:
                pass  # 日志 Handler 本身失败也不能改变业务结果。

    def _send(self, operation: Callable[[], None]) -> None:
        """在未降级时执行一次导出；导出抛出任何`Exception`都转为降级，不向调用方传播。

        Args:
            operation: 执行一次导出的无参函数。
        """
        if not self._broken:
            try:
                operation()
            except Exception:
                self._degrade()

    def trace_context(self) -> TraceContext | None:
        """读取当前Span的W3C Trace Context，转换为领域模型，供随`TurnStarted`持久化。

        Returns:
            当前Trace Context的独立副本；没有当前Span、已降级或读取失败（随即降级）时为None。
        """
        if not self._broken:
            try:
                context = self.observability.current_trace_context()
                return (
                    TraceContext.model_validate_json(context.model_dump_json()) if context else None
                )
            except Exception:
                self._degrade()
        return None

    @contextmanager
    def operation(
        self,
        name: OperationName,
        *,
        thread_id: UUID,
        turn_id: UUID,
        trace_context: TraceContext | None = None,
        call_id: UUID | None = None,
        step: int | None = None,
    ) -> Iterator[Operation]:
        """以上下文管理器包住一个内核操作：开启Span，结束时记录结果、操作计数与耗时。

        流程：
        1. 用Thread、Turn、调用身份与模型步骤号组成Span属性，开启名为`harnessix.agent.<name>`的
           Span；开启失败时降级，操作照常执行；
        2. 交出`Operation`；区间内抛出的任何`BaseException`先经`_finish_on_exception`写入结果，
           再原样上抛；
        3. 无论正常或异常退出：写Span属性`outcome`，有失败类别且结果不是取消类时把Span标为错误；
           以无异常的方式关闭Span（不把业务异常交给第三方的异常采集）；计数指标
           `harnessix.agent.operations`加1，记录耗时指标`harnessix.agent.operation.duration`（单位秒）。
        每一次导出失败都只导致降级，不改变区间内代码的结果或异常。

        Args:
            name: 操作名，见`OperationName`。
            thread_id: 操作所属Thread的身份。
            turn_id: 操作所属Turn的身份；接纳Turn之前可以是预先生成的身份，之后用`bind_turn`改正。
            trace_context: 要接续的上游Trace Context；None表示以当前上下文为父。
            call_id: 工具调用的身份；不是工具操作时为None，不写这个属性。
            step: 模型步骤号；None时不写`model_step`属性。

        Yields:
            本次操作的结果记录。
        """
        # 第1步：组装Span属性并开启Span。
        attributes: dict[str, str | int] = {
            "thread_id": str(thread_id),
            "turn_id": str(turn_id),
        }
        if call_id is not None:
            attributes["call_id"] = str(call_id)
        if step is not None:
            attributes["model_step"] = step
        scope = None
        span: ObservabilitySpan | None = None
        if not self._broken:
            try:
                candidate = self.observability.span(
                    f"harnessix.agent.{name}",
                    trace_context=trace_context,
                    attributes=attributes,
                )
                span = candidate.__enter__()
                scope = candidate
            except Exception:
                self._degrade()

        def bind_turn(turn: UUID) -> None:
            """把Span属性`turn_id`改为`turn`；没有Span时什么都不做。

            Args:
                turn: 实际的Turn身份。
            """
            if span is not None:
                self._send(lambda: span.set_attribute("turn_id", str(turn)))

        result = Operation(bind_turn)
        # 操作开始时刻，单调时钟，单位秒。
        started = monotonic()
        # 第2步：交出结果记录；异常先记结果再原样上抛。
        try:
            yield result
        except BaseException as error:
            _finish_on_exception(result, error)
            raise
        finally:
            # 第3步：写Span结果、关闭Span并导出两个指标。
            labels = {"operation": name, "outcome": result.outcome}
            if result.category is not None:
                labels["category"] = result.category.value
            if span is not None:
                self._send(lambda: span.set_attribute("outcome", result.outcome))
                if result.category is not None and result.outcome not in {
                    "cancelled",
                    "cancelling",
                }:
                    category = result.category.value
                    self._send(lambda: span.set_error(category))
            if scope is not None:
                try:
                    # 不把任何业务异常交给第三方自动 exception/stacktrace 采集逻辑。
                    scope.__exit__(None, None, None)
                except Exception:
                    self._degrade()
            self._send(
                lambda: self.observability.increment(
                    "harnessix.agent.operations", attributes=labels
                )
            )
            self._send(
                lambda: self.observability.record(
                    "harnessix.agent.operation.duration",
                    monotonic() - started,
                    attributes=labels,
                )
            )

    def usage(self, usage: Usage) -> None:
        """把一段Token用量累加到计数指标`harnessix.agent.tokens.input`与`.output`。

        Args:
            usage: 要累加的用量增量，单位是Provider报告的Token数（由`AccountedUsage.record`算出）。
        """
        self._send(
            lambda: self.observability.increment("harnessix.agent.tokens.input", usage.input_tokens)
        )
        self._send(
            lambda: self.observability.increment(
                "harnessix.agent.tokens.output", usage.output_tokens
            )
        )

    def context(self, inspection: ContextInspectionRecord) -> None:
        """导出一次Context准备的大小与组成。

        记录指标`harnessix.agent.context.tokens`（按组件：可用输入、历史、工具、指令、估算输入），
        单位是上下文估算器的Token（`utf8-bytes/v1`，1 Token = 1 个 UTF-8 字节）；按片段的种类与处理
        方式计数`harnessix.agent.context.fragments`；v2与v3记录按来源计数`.context.sources`；
        v3记录另计一次`.context.consistency`。

        Args:
            inspection: 已提交的Context检查记录。
        """
        values = {
            "available": inspection.available_input_tokens,
            "history": inspection.history_tokens,
            "tools": inspection.tool_tokens,
            "instructions": inspection.instruction_tokens,
            "estimated_input": inspection.estimated_input_tokens,
        }
        for component, value in values.items():
            self._send(
                partial(
                    self.observability.record,
                    "harnessix.agent.context.tokens",
                    value,
                    attributes={"component": component},
                )
            )
        for fragment in inspection.fragments:
            self._send(
                partial(
                    self.observability.increment,
                    "harnessix.agent.context.fragments",
                    attributes={
                        "kind": fragment.kind.value,
                        "disposition": fragment.disposition,
                    },
                )
            )
        if isinstance(inspection, ContextInspectionV2 | ContextInspectionV3):
            for source in inspection.sources:
                self._send(
                    partial(
                        self.observability.increment,
                        "harnessix.agent.context.sources",
                        attributes={"kind": source.kind.value, "status": source.status},
                    )
                )
        if isinstance(inspection, ContextInspectionV3):
            self._send(
                partial(
                    self.observability.increment,
                    "harnessix.agent.context.consistency",
                    attributes={
                        "strategy": inspection.consistency.strategy,
                        "result": "stable",
                    },
                )
            )

    def model_history(self, inspection: ModelHistoryInspectionRecord) -> None:
        """导出一次模型历史准备中工具结果的大小与处理方式。

        记录指标`harnessix.agent.model_history.tool_result_bytes`（按组件：原始结果与模型视图，
        单位是UTF-8字节）；按内联与Artifact引用两种方式累加工具结果数；记录Artifact绑定数。

        Args:
            inspection: 已提交的模型历史检查记录。
        """
        values = {
            "source": inspection.source_tool_result_utf8_bytes,
            "view": inspection.view_tool_result_utf8_bytes,
        }
        for component, value in values.items():
            self._send(
                partial(
                    self.observability.record,
                    "harnessix.agent.model_history.tool_result_bytes",
                    value,
                    attributes={"component": component},
                )
            )
        for strategy, count in (
            ("inline", inspection.inline_results),
            ("artifact_reference", inspection.artifact_reference_results),
        ):
            self._send(
                partial(
                    self.observability.increment,
                    "harnessix.agent.model_history.tool_results",
                    count,
                    attributes={"strategy": strategy},
                )
            )
        self._send(
            partial(
                self.observability.record,
                "harnessix.agent.model_history.artifact_bindings",
                inspection.artifact_bindings,
            )
        )

    def finished(self, turn: Turn) -> None:
        """Turn进入终态后计数指标`harnessix.agent.turns.finished`，标签是终态与失败类别。

        Args:
            turn: 刚提交终态的Turn；带失败时附加`category`标签。
        """
        labels = {"status": turn.status.value}
        if turn.error is not None:
            labels["category"] = turn.error.category.value
        self._send(
            lambda: self.observability.increment(
                "harnessix.agent.turns.finished", attributes=labels
            )
        )

    def thread_lifecycle(
        self,
        action: ThreadLifecycleAction,
        outcome: ThreadLifecycleOutcome,
        *,
        inherited_items: int = 0,
    ) -> None:
        """计数一次Thread生命周期操作；Fork时另记录继承的Item数。

        Args:
            action: 生命周期动作。
            outcome: 动作结果。
            inherited_items: Fork快照继承的Item数，只在`action`为`fork`时记录到指标
                `harnessix.agent.thread.fork.inherited_items`；其他动作忽略。
        """
        labels = {"action": action, "outcome": outcome}
        self._send(
            lambda: self.observability.increment(
                "harnessix.agent.thread.lifecycle", attributes=labels
            )
        )
        if action == "fork":
            self._send(
                lambda: self.observability.record(
                    "harnessix.agent.thread.fork.inherited_items",
                    inherited_items,
                )
            )


class AccountedUsage:
    """已上报遥测的Turn用量：record按新提交的Turn把用量增量上报，再记下新的已上报用量。

    一次模型采样（`ModelSampler`）或一次摘要读取（`SummaryReader`）开始时，用当时Turn的累计用量创建
    一个实例；每次提交用量事实后调用`record`，遥测只收到增量，同一份用量不会重复计入。采样代码还用
    `total_tokens`与Turn的Token预算比较。只在创建它的那次调用里使用，不跨Task共享。

    Attributes:
        usage: 已上报到遥测的Turn累计用量，单位是Provider报告的Token数。
    """

    def __init__(self, telemetry: KernelTelemetry, usage: Usage) -> None:
        """以当前Turn累计用量为起点创建记录。

        Args:
            telemetry: 内核遥测出口。
            usage: 创建时Turn已记账的累计用量；它之前的用量视为已上报。
        """
        self._telemetry = telemetry
        self.usage = usage

    @property
    def total_tokens(self) -> int:
        """已上报的输入加输出Token总数，单位是Provider报告的Token数。"""
        return self.usage.total_tokens

    def record(self, turn: Turn) -> None:
        """把`turn`的累计用量相对已上报用量的增量上报给遥测，并把已上报用量更新为它。

        Args:
            turn: 刚提交了用量事实的Turn（锁内或提交后读回的投影）。
        """
        current = turn.usage
        self._telemetry.usage(
            Usage(
                input_tokens=current.input_tokens - self.usage.input_tokens,
                output_tokens=current.output_tokens - self.usage.output_tokens,
            )
        )
        self.usage = current
