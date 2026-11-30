"""活动Compaction窗口：构造待发布的窗口，并据已发布的窗口准备此后的模型历史。

窗口发布后，模型历史 = 窗口记录的Item（首条用户消息、摘要与保留Item）+ 发布后新增的原始Item。每次
使用前都核对原始历史的前缀没有变化，且窗口与摘要候选的证据一致。

不负责：规划或核对摘要候选（`context.compaction`）、发布窗口事件（`thread.compaction_reducer`）。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from harnessix.context.compaction_ledger_contracts import CompactionRecord
from harnessix.context.compaction_projection import compaction_summary_item
from harnessix.context.tool_result_contracts import (
    ModelHistoryInspectionV2,
    ToolResultViewDecision,
    ToolResultViewPolicy,
)
from harnessix.context.tool_result_view import (
    PreparedModelHistory,
    history_document,
    history_items,
    prepare_model_history_items,
)
from harnessix.domain.errors import KernelError
from harnessix.thread.models import CompactionWindow, Item, Thread

if TYPE_CHECKING:
    from harnessix.context.compaction import ValidatedCompaction


def _digest_ids(items: tuple[Item, ...]) -> str:
    """计算Item ID序列的摘要，用于证明原始历史前缀的身份与顺序没有变化。

    Args:
        items: 按顺序排列的Item。

    Returns:
        各Item ID字符串组成的紧凑JSON数组的SHA-256十六进制摘要；只覆盖身份与顺序，不覆盖内容。
    """
    body = json.dumps(
        [str(item.item_id) for item in items],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(body.encode()).hexdigest()


def _history_digest(items: tuple[Item, ...]) -> str:
    """计算历史内容摘要，算法与`compaction._hash_history_sha256`相同，可与候选的`history_sha256`比对。

    Args:
        items: 按顺序排列的Item。

    Returns:
        各Item规范历史文档以逗号连接、放进方括号后的SHA-256十六进制摘要。

    Raises:
        KernelError: `context_tool_result_invalid`，某个Item不能规范化。
    """
    body = "[" + ",".join(history_document(item) for item in items) + "]"
    return hashlib.sha256(body.encode()).hexdigest()


def compaction_record(thread: Thread, compaction_id: UUID) -> CompactionRecord:
    """返回Thread里该Compaction的唯一账本记录。

    Args:
        thread: 要查找的Thread，在其全部Turn的账本里查找。
        compaction_id: 压缩计划的ID。

    Returns:
        计划ID等于`compaction_id`的那条账本记录。

    Raises:
        KernelError: `context_compaction_window_invalid`，记录不存在或不唯一。
    """
    records = [
        record
        for turn in thread.turns
        for record in turn.compactions
        if record.plan.compaction_id == compaction_id
    ]
    if len(records) != 1:
        raise KernelError("context_compaction_window_invalid", "窗口缺少唯一摘要账本")
    return records[0]


def active_window(thread: Thread) -> CompactionWindow | None:
    """返回当前活动窗口；没有时返回None。

    窗口按发布顺序组成线性链（`previous_window_id`指向前一个窗口），活动窗口必须是链尾，
    防止回退到旧窗口的前缀。

    Args:
        thread: 当前Thread。

    Returns:
        `thread.active_compaction_window_id`指向的窗口；Thread没有活动窗口时为None。

    Raises:
        KernelError: `context_compaction_window_invalid`，活动窗口不是窗口链的链尾。
    """
    identity = thread.active_compaction_window_id
    if identity is None:
        return None
    matches = [window for window in thread.compaction_windows if window.window_id == identity]
    if len(matches) != 1 or thread.compaction_windows[-1] != matches[0]:
        raise KernelError("context_compaction_window_invalid", "活动窗口不属于线性链尾")
    return matches[0]


def build_compaction_window(
    thread: Thread,
    record: CompactionRecord,
    candidate: ValidatedCompaction,
    *,
    window_id: UUID,
    activated_event_sequence: int,
    activated_at: datetime,
) -> CompactionWindow:
    """用已摘要的账本记录与核对过的候选构造待发布窗口，并记下此刻原始历史的长度、末项与身份摘要。

    Agent Runtime用它生成要发布的窗口；Reducer在重放`CompactionWindowActivated`时用同样的参数
    重建并逐字比对。本函数不写Session。

    Args:
        thread: 发布前的Thread（摘要账本已结束，活动窗口仍是前一个或没有）。
        record: 状态为`summarized`的账本记录，提供计划与结束事件序号。
        candidate: 由该记录的计划与摘要核对得到的候选窗口。
        window_id: 新窗口的ID。
        activated_event_sequence: 发布事件的序号，合同要求等于记录结束序号 + 1。
        activated_at: 发布时间，必须带时区。

    Returns:
        新窗口：`previous_window_id`取当前活动窗口（没有时为None），历史取候选窗口，原始历史
        前缀证据取此刻的`history_items(thread)`。

    Raises:
        KernelError: `context_compaction_window_invalid`，没有原始历史或记录尚未结束。
    """
    raw = history_items(thread)
    if not raw or record.finished_event_sequence is None:
        raise KernelError("context_compaction_window_invalid", "窗口缺少原历史或候选序号")
    return CompactionWindow(
        window_id=window_id,
        compaction_id=record.plan.compaction_id,
        previous_window_id=thread.active_compaction_window_id,
        source_finished_event_sequence=record.finished_event_sequence,
        activated_event_sequence=activated_event_sequence,
        model_step=record.plan.model_step,
        history_item_ids=tuple(item.item_id for item in candidate.history),
        history_sha256=candidate.history_sha256,
        # 持久字段沿用旧名`history_tokens`（产品负责人决定D1），存的是候选窗口的UTF-8字节数。
        history_tokens=candidate.history_utf8_bytes,
        raw_history_items=len(raw),
        raw_history_last_item_id=raw[-1].item_id,
        raw_history_ids_sha256=_digest_ids(raw),
        activated_at=activated_at,
    )


def _window_source(thread: Thread, window: CompactionWindow) -> tuple[Item, ...]:
    """活动窗口生效后的模型历史来源：窗口Item加上发布后新增的原始Item。

    先核对原始历史前缀未变，再按窗口记录的身份取出Item（摘要Item由账本重建），并核对它们的视图
    摘要与大小与窗口一致。

    Args:
        thread: 当前Thread，提供活跃Turn与Session事实。
        window: 活动Compaction窗口。

    Returns:
        窗口Item加上发布后新增的原始Item。

    Raises:
        KernelError: `context_compaction_window_source_changed`，原始前缀变化；
            `context_compaction_window_invalid`，窗口与证据不一致。
    """
    # 1. 原始历史前缀未变，才能用“窗口 + 增量”代替完整历史。
    raw = history_items(thread)
    _require_unchanged_raw_prefix(raw, window)
    # 2. 按窗口记录的身份取出Item；摘要Item不在原始历史里，由账本重建。
    by_id = _items_with_summaries(thread, raw)
    try:
        base = tuple(by_id[item_id] for item_id in window.history_item_ids)
    except KeyError:
        raise KernelError("context_compaction_window_invalid", "窗口引用不存在的Item") from None
    if len({item.item_id for item in base}) != len(base):
        raise KernelError("context_compaction_window_invalid", "窗口Item身份重复")
    # 3. 用计划的视图策略重新准备窗口Item的视图，摘要与大小必须与窗口记录相同，且不需要新决定。
    record = compaction_record(thread, window.compaction_id)
    prepared = prepare_model_history_items(
        thread,
        base,
        window.model_step,
        record.plan.tool_result_view_policy,
        require_all_prior_decisions=False,
        # 这份视图只用来核对窗口摘要，核对完即丢弃。
        detached=False,
    )
    if (
        prepared.new_decisions
        or _history_digest(prepared.history) != window.history_sha256
        or sum(len(history_document(item).encode()) for item in prepared.history)
        != window.history_tokens
    ):
        raise KernelError("context_compaction_window_invalid", "活动窗口与摘要候选证据不一致")
    # 4. 窗口Item之后接上发布后新增的原始Item（原始历史中下标不小于发布时项数的部分）。
    return (*base, *raw[window.raw_history_items :])


def _require_unchanged_raw_prefix(raw: tuple[Item, ...], window: CompactionWindow) -> None:
    """窗口发布时的原始历史前缀必须原样仍在：项数够、最后一项相同、全部Item ID的摘要相同。

    Args:
        raw: 当前的原始模型历史。
        window: 活动窗口，记录了发布时原始历史的项数、最后一项与ID摘要。

    Raises:
        KernelError: `context_compaction_window_source_changed`，前缀发生变化。
    """
    if (
        len(raw) < window.raw_history_items
        or raw[window.raw_history_items - 1].item_id != window.raw_history_last_item_id
        or _digest_ids(raw[: window.raw_history_items]) != window.raw_history_ids_sha256
    ):
        raise KernelError("context_compaction_window_source_changed", "活动窗口原历史前缀发生变化")


def _items_with_summaries(thread: Thread, raw: tuple[Item, ...]) -> dict[UUID, Item]:
    """按Item ID索引原始历史，并加入由各条`summarized`账本记录重建的摘要Item。

    Args:
        thread: 提供Compaction账本的Thread。
        raw: 当前的原始模型历史。

    Returns:
        Item ID到Item的映射。

    Raises:
        KernelError: `context_compaction_window_invalid`，摘要Item的ID与已有Item相同。
    """
    by_id = {item.item_id: item for item in raw}
    for turn in thread.turns:
        for record in turn.compactions:
            if record.status != "summarized" or record.summary is None:
                continue
            item = compaction_summary_item(record.summary)
            if item.item_id in by_id:
                raise KernelError("context_compaction_window_invalid", "摘要身份与原Item冲突")
            by_id[item.item_id] = item
    return by_id


def prepare_active_model_history(
    thread: Thread,
    model_step: int,
    policy: ToolResultViewPolicy,
    *,
    decisions: tuple[ToolResultViewDecision, ...] | None = None,
    detached: bool = True,
) -> PreparedModelHistory:
    """为下一模型步骤准备模型历史视图。

    没有活动窗口时用完整原始历史（检查记录v1）；有活动窗口时用窗口来源，检查记录为v2并绑定窗口。
    decisions与detached的含义同`tool_result_view.prepare_model_history_items`。

    Args:
        thread: 当前Thread。
        model_step: 写入检查记录的模型步骤。
        policy: Tool Result视图策略。
        decisions: None表示为没有决定的结果新建决定；给出时是随事件提交的新决定。
        detached: 为假时未改写的视图Item就是原Item本身，只能读完即弃。

    Returns:
        准备好的模型历史视图；有活动窗口时检查记录为`ModelHistoryInspectionV2`，其
        `raw_history_items`是此刻原始历史的项数。

    Raises:
        KernelError: 窗口核对失败的`context_compaction_window_*`错误，以及准备模型历史的错误。
    """
    window = active_window(thread)
    # 没有活动窗口：完整原始历史，检查记录v1。
    if window is None:
        from harnessix.context.tool_result_view import prepare_model_history

        return prepare_model_history(
            thread, model_step, policy, decisions=decisions, detached=detached
        )
    # 有活动窗口：先核对窗口并取得“窗口Item + 增量”，再准备视图，检查记录升级为v2。
    source = _window_source(thread, window)
    prepared = prepare_model_history_items(
        thread,
        source,
        model_step,
        policy,
        decisions=decisions,
        require_all_prior_decisions=False,
        detached=detached,
    )
    inspection = ModelHistoryInspectionV2(
        **prepared.inspection.model_dump(exclude={"spec_version"}),
        window_id=window.window_id,
        window_history_sha256=window.history_sha256,
        raw_history_items=len(history_items(thread)),
    )
    return PreparedModelHistory(
        history=prepared.history,
        inspection=inspection,
        new_decisions=prepared.new_decisions,
        references=prepared.references,
    )


def active_model_history_source(thread: Thread) -> tuple[Item, ...]:
    """返回当前模型历史的来源Item；供Fork冻结历史边界，不复制Turn的私有状态。

    没有活动窗口时是完整原始历史；有活动窗口时是窗口Item加发布后新增的原始Item。

    Args:
        thread: 当前Thread。

    Returns:
        模型历史的来源Item，按顺序，未套用Tool Result视图。

    Raises:
        KernelError: 活动窗口核对失败时的`context_compaction_window_*`错误。
    """
    window = active_window(thread)
    return history_items(thread) if window is None else _window_source(thread, window)
