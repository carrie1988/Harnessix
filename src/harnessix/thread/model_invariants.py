"""Thread合同的跨字段不变量：Fork继承历史、Compaction窗口链与Turn Retry来源。

由`thread.models`里对应合同的校验器在校验时调用（延迟导入，避免与`thread.models`循环导入）：
Fork快照的`safe_history`调用三个`validate_fork_*`函数，`Thread`的`linear_compaction_windows`调用
`validate_window_chain`与`validate_retry_sources`。每个函数在不变量不成立时抛出`ValueError`，在合同
校验中表现为`pydantic.ValidationError`。这些检查在用构造函数或`model_validate`创建Thread、Fork快照时
执行（`model_copy`不触发校验），与归约器的逐条检查互为补充：归约器逐条核对事件，这里核对成形对象的
整体结构。
"""

from __future__ import annotations

import hashlib
import json
from uuid import UUID

from harnessix.context.tool_result_contracts import ToolResultViewDecision
from harnessix.thread.models import (
    CompactionWindow,
    ForkArtifactOwner,
    Item,
    ItemStatus,
    TextContent,
    ToolCallContent,
    ToolCallRejectionContent,
    ToolResultContent,
    Turn,
    TurnStatus,
)


def validate_fork_call_results(items: tuple[Item, ...], allow_rejections: bool) -> set[UUID]:
    """校验继承历史只含已完成的模型历史Item，且每个调用恰好有一个后续结果；返回结果Item的ID。

    `allow_rejections`为真（v2快照）时另允许目录拒绝Item，它与Tool Call一样需要后续结果。

    Args:
        items: Fork快照继承的历史Item。
        allow_rejections: 是否允许目录拒绝Item（v2快照为True）。

    Returns:
        结果Item的ID集合，用于核对视图决定。

    Raises:
        ValueError: Item未完成或类型不允许、调用ID重复、结果没有唯一的前置调用，或有调用没有结果。
    """
    # 允许出现在继承历史里的Item内容类型：模型历史里的文本、调用与结果，v2快照另加目录拒绝。
    history_types: tuple[type, ...] = (
        (TextContent, ToolCallContent, ToolResultContent, ToolCallRejectionContent)
        if allow_rejections
        else (TextContent, ToolCallContent, ToolResultContent)
    )
    # 已出现的调用与目录拒绝的`call_id`。
    calls: set[UUID] = set()
    # 已出现结果的`call_id`；结果必须排在它的调用之后，且每个调用只有一个结果。
    settled: set[UUID] = set()
    # 结果Item的`item_id`，返回给调用方核对每个结果恰好有一个视图决定。
    result_ids: set[UUID] = set()
    for item in items:
        if item.status != ItemStatus.COMPLETED or not isinstance(item.content, history_types):
            raise ValueError("Fork只能继承已完成的模型历史Item")
        if isinstance(item.content, ToolCallContent | ToolCallRejectionContent):
            if item.content.call_id in calls:
                raise ValueError("Fork历史Tool Call身份重复")
            calls.add(item.content.call_id)
        elif isinstance(item.content, ToolResultContent):
            if item.content.call_id not in calls or item.content.call_id in settled:
                raise ValueError("Fork历史Tool Result缺少唯一前置调用")
            settled.add(item.content.call_id)
            result_ids.add(item.item_id)
    # 每个调用都必须有结果：子Thread只继承已闭合的历史，不继承待执行的调用。
    if calls != settled:
        raise ValueError("Fork历史不能继承未结算Tool Call")
    return result_ids


def validate_fork_artifact_owners(
    owners: tuple[ForkArtifactOwner, ...], decisions: tuple[ToolResultViewDecision, ...]
) -> None:
    """Artifact所有者记录与视图决定引用的Artifact一一对应：每个Artifact恰好一条，不多不少。

    Args:
        owners: 快照记录的Artifact所有者，每条给出Artifact ID与它所属的源Thread。
        decisions: 快照冻结的视图决定；每个决定的`references`列出它引用的Artifact。

    Raises:
        ValueError: 所有者记录重复、缺少或多出。
    """
    owner_ids = [owner.artifact_id for owner in owners]
    referenced_ids = {
        binding.artifact.artifact_id for decision in decisions for binding in decision.references
    }
    if len(set(owner_ids)) != len(owner_ids) or set(owner_ids) != referenced_ids:
        raise ValueError("Fork历史Artifact所有者必须完整且唯一")


# Fork快照里继承历史的规范JSON上限，单位是字节：8 MiB（8 × 1024 × 1024 = 8388608 字节）。
# 按`validate_fork_history_digest`的规范编码（键排序、无多余空白、保留非ASCII字符）计算UTF-8长度。
_MAX_FORK_HISTORY_BYTES = 8_388_608


def validate_fork_history_digest(items: tuple[Item, ...], expected_sha256: str) -> None:
    """继承历史的规范JSON（键排序、无多余空白）不超过 8 MiB，且SHA-256摘要等于快照记录的摘要。

    Args:
        items: Fork快照继承的历史Item，按顺序。
        expected_sha256: 快照记录的历史摘要（`source_history_sha256`），64 位小写十六进制。

    Raises:
        ValueError: 超过大小上限或摘要不一致。
    """
    encoded = json.dumps(
        [item.model_dump(mode="json") for item in items],
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    if len(encoded) > _MAX_FORK_HISTORY_BYTES:
        raise ValueError("Fork历史超过8 MiB持久化上限")
    if hashlib.sha256(encoded).hexdigest() != expected_sha256:
        raise ValueError("Fork历史摘要与Item不一致")


def validate_window_chain(
    windows: tuple[CompactionWindow, ...], active_window_id: UUID | None
) -> None:
    """Compaction窗口组成一条线性链：窗口ID与Compaction ID都唯一，每个窗口的`previous_window_id`
    指向前一个窗口（第一个为None），活动窗口是链尾（没有窗口时为None）。

    Args:
        windows: Thread的Compaction窗口，按发布顺序。
        active_window_id: 活动窗口ID；None表示没有活动窗口。

    Raises:
        ValueError: 身份重复、链路不连续，或活动窗口不是链尾。
    """
    # 已见过的窗口ID与Compaction ID，用于发现重复。
    ids: set[UUID] = set()
    compactions: set[UUID] = set()
    # 上一个窗口的ID；第一个窗口的`previous_window_id`必须为None。
    previous: UUID | None = None
    for window in windows:
        if (
            window.window_id in ids
            or window.compaction_id in compactions
            or window.previous_window_id != previous
        ):
            raise ValueError("Compaction窗口身份重复或链路不连续")
        ids.add(window.window_id)
        compactions.add(window.compaction_id)
        previous = window.window_id
    if active_window_id != previous:
        raise ValueError("活动Compaction窗口必须指向线性链尾")


def validate_retry_sources(turns: tuple[Turn, ...]) -> None:
    """每个重试Turn紧跟它的来源Turn；来源以失败、取消或中断结束，且没有效果未知的Tool Result。

    与`reducer._require_retry_source`的逐条检查规则相同，这里对已经成形的整个Thread再核对一次。

    Args:
        turns: Thread的全部Turn，按开始顺序。

    Raises:
        ValueError: 来源不是直接前序Turn，或来源状态、工具效果不允许重试。
    """
    for index, turn in enumerate(turns):
        if turn.retry_of_turn_id is None:
            continue
        if index == 0 or turns[index - 1].turn_id != turn.retry_of_turn_id:
            raise ValueError("Retry来源必须是直接前序Turn")
        source = turns[index - 1]
        has_unknown_effect = any(
            isinstance(item.content, ToolResultContent) and item.content.outcome == "unknown"
            for item in source.items
        )
        if source.status not in _RETRYABLE_SOURCE_STATUSES or has_unknown_effect:
            raise ValueError("Retry来源状态或工具效果不安全")


# 可以作为Turn Retry来源的终态：`FAILED`、`CANCELLED`与`INTERRUPTED`；`COMPLETED`的Turn不能重试。
# 与`reducer._RETRYABLE_TURN_STATUSES`取值相同。
_RETRYABLE_SOURCE_STATUSES = frozenset(
    {TurnStatus.FAILED, TurnStatus.CANCELLED, TurnStatus.INTERRUPTED}
)
