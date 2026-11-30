"""Compaction的纯规划与候选核对：选出由摘要替代的历史前缀，并核对摘要候选满足预算。

历史按闭合组切分：用户消息单独成组；助手消息与它发出的工具调用及全部结果连成一组。保留首条用户
消息、当前Turn的全部用户消息、锚点所在的组与最近`retain_recent_groups`组，再从近到远回填更早的组，
直到第一个放不下的组；其余组由摘要替代。候选窗口依次是首条用户消息、摘要Item与其余保留Item。
大小一律按历史文档的UTF-8字节数估算。

同一套步骤既可取消地异步运行（`plan_compaction`、`validate_compaction`，步与步之间让出事件循环），
也在Reducer里同步重放（`replay_compaction_plan`、`replay_compaction_candidate`），两者结果相同。

不负责：调用摘要模型、核对Artifact、写入账本事件（`agent.runtime`、`thread.compaction_reducer`）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from typing import cast
from uuid import UUID

from harnessix.context.compaction_contracts import (
    CompactionAnchor,
    CompactionPlan,
    CompactionPolicy,
    CompactionSummary,
)
from harnessix.context.compaction_ledger_contracts import COMPACTION_OPEN
from harnessix.context.compaction_projection import compaction_summary_item
from harnessix.context.compaction_window import prepare_active_model_history
from harnessix.context.tool_result_contracts import ToolResultViewPolicy
from harnessix.context.tool_result_view import (
    PreparedModelHistory,
    history_document,
    history_items,
)
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.thread.models import (
    TERMINAL_TURNS,
    Item,
    ItemStatus,
    TextContent,
    Thread,
    ToolCallContent,
    ToolCallRejectionContent,
    ToolResultContent,
    Turn,
    TurnStatus,
)

# 优选历史预算的下限，单位是上下文估算器的UTF-8字节数；与`CompactionPolicy.target_history_tokens`
# （字段沿用旧名，存的是UTF-8字节数）的下限 512 相同。
_MIN_PREFERRED_HISTORY_UTF8_BYTES = 512
# 固定锚点数的上限，与`CompactionPlan.anchors`的长度上限 64 相同。
_MAX_ANCHOR_COUNT = 64


@dataclass(frozen=True, slots=True)
class PreparedCompaction:
    """只有规划证据；调用方仍须验证全部来源Artifact并持久化尝试。

    由`plan_compaction`与`replay_compaction_plan`创建，是进程内的不可变对象，不持久化；正文字段
    不出现在`repr`中。Agent Runtime拿它写入`CompactionPlanned`事件并发起摘要请求。

    Attributes:
        plan: 可持久化的压缩计划（分区、策略与各项SHA-256证据）。
        model_history: 规划所依据的活动模型历史；其`references`覆盖整个来源历史（包括将被摘要
            覆盖的部分）的Artifact验证义务，规划本身不读取Artifact。
        summary_source: 交给摘要Provider的`harnessix.compaction-source/v1`规范JSON正文，只含被
            覆盖Item的模型可见字段。
        retained_history: 保留的Item，按原顺序；第一项是历史首条用户消息。
    """

    plan: CompactionPlan
    model_history: PreparedModelHistory = field(repr=False)
    summary_source: str = field(repr=False)
    retained_history: tuple[Item, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class ValidatedCompaction:
    """内存中的候选投影，不表示摘要已计费结算或窗口已提交。

    由`validate_compaction`与`replay_compaction_candidate`创建，进程内不可变对象；Agent Runtime
    据此写入`CompactionSummarized`事件并发布活动窗口。

    Attributes:
        plan: 核对通过的计划副本。
        summary: 核对通过的摘要副本。
        history: 候选窗口：首条保留Item、摘要Item、其余保留Item，按此顺序。
        history_sha256: 候选窗口的历史摘要，算法见`_hash_history_sha256`。
        history_utf8_bytes: 候选窗口大小 = 摘要Item大小 + 保留大小，单位是上下文估算器的UTF-8
            字节数（`utf8-bytes/v1`）。Agent Runtime把它写入持久字段
            `CompactionSummarized.candidate_history_tokens`与`CompactionWindow.history_tokens`
            （字段沿用旧名，存的就是这个字节数）。
        summary_sha256: 摘要正文UTF-8编码的SHA-256十六进制摘要。
    """

    plan: CompactionPlan
    summary: CompactionSummary = field(repr=False)
    history: tuple[Item, ...] = field(repr=False)
    history_sha256: str
    history_utf8_bytes: int
    summary_sha256: str


def _dump_canonical_json(value: object) -> str:
    """把值写成规范JSON：键排序、无多余空白、保留非ASCII字符，非有限数字以`ValueError`拒绝。

    Args:
        value: 要序列化的JSON值。

    Returns:
        规范JSON文本。
    """
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    )


def _hash_text_sha256(text: str) -> str:
    """返回文本UTF-8编码的SHA-256十六进制摘要。

    Args:
        text: 任意文本。

    Returns:
        64 位小写十六进制摘要。
    """
    return hashlib.sha256(text.encode()).hexdigest()


def _hash_history_sha256(items: tuple[Item, ...]) -> str:
    """返回历史的SHA-256摘要：各Item的规范历史文档按顺序用逗号连接并放进方括号后求摘要。

    Args:
        items: 按顺序排列的历史Item。

    Returns:
        64 位小写十六进制摘要。
    """
    return _hash_text_sha256("[" + ",".join(history_document(item) for item in items) + "]")


async def _checkpoint(cancel: CancelToken) -> None:
    """检查取消、让出一次事件循环、再检查取消；已取消时由`cancel.checkpoint()`抛出。

    Args:
        cancel: 当前Turn的取消令牌。
    """
    cancel.checkpoint()
    await asyncio.sleep(0)
    cancel.checkpoint()


def _closed_group_steps(
    history: tuple[Item, ...],
) -> Generator[None, None, tuple[tuple[Item, ...], ...]]:
    """把模型历史切成闭合组，返回按原顺序排列的组；每处理一个Item前让出一次。

    切分规则见`_ClosedGroupSplitter`：保守合并连续助手块，只有用户边界或完整结果组结束才允许切分。

    Args:
        history: 要切分的模型历史，按顺序。

    Returns:
        生成器结束时返回按原顺序排列的闭合组；每次让出None作为取消点。
    """
    splitter = _ClosedGroupSplitter()
    for item in history:
        yield None
        splitter.add(item)
    return splitter.finish()


class _ClosedGroupSplitter:
    """按闭合组切分模型历史的状态机。

    闭合组是压缩时不可拆开的最小单位：
    - 每条用户消息单独成一组；
    - 助手消息、它发出的工具调用（含目录拒绝）与这些调用的全部结果连成一组：最后一个结果到达时
      组闭合；连续的多个助手块在闭合之前合并进同一组。

    以`KernelError("context_compaction_invalid_history")`拒绝的历史：Item重复或未完成；结果没有唯一的
    前置调用；结果组被其他消息打断；用户消息之前还有未配对结果的调用；工具调用ID重复；含不支持的
    消息类型；历史结束时还有未配对结果的调用。
    """

    def __init__(self) -> None:
        """建立空的切分状态。"""
        self._groups: list[tuple[Item, ...]] = []
        self._current: list[Item] = []
        self._pending_call_ids: set[UUID] = set()
        self._seen_call_ids: set[UUID] = set()
        self._item_ids: set[UUID] = set()
        self._is_taking_results = False

    def add(self, item: Item) -> None:
        """按Item类型把下一条历史Item放进当前组或新组。

        Args:
            item: 下一条历史Item。

        Raises:
            KernelError: `context_compaction_invalid_history`，Item重复或未完成、结果组被打断、
                消息类型不支持，以及`_add_result`、`_add_user_message`、`_add_call`的拒绝条件。
        """
        if item.item_id in self._item_ids or item.status != ItemStatus.COMPLETED:
            raise KernelError("context_compaction_invalid_history", "压缩来源Item重复或未完成")
        self._item_ids.add(item.item_id)
        content = item.content
        if isinstance(content, ToolResultContent):
            self._add_result(item, content.call_id)
            return
        # 结果组开始后，在全部调用配对结果之前不能插入其他消息。
        if self._is_taking_results:
            raise KernelError("context_compaction_invalid_history", "结果组被其他消息打断")
        if isinstance(content, TextContent) and content.kind == "user_message":
            self._add_user_message(item)
        elif isinstance(content, TextContent) and content.kind == "assistant_message":
            self._current.append(item)
        elif isinstance(content, ToolCallContent | ToolCallRejectionContent):
            self._add_call(item, content.call_id)
        else:
            raise KernelError("context_compaction_invalid_history", "压缩来源含未支持的消息类型")

    def finish(self) -> tuple[tuple[Item, ...], ...]:
        """结束切分：不能留下未配对结果的调用；最后一个未闭合的助手组照常成组。

        Returns:
            按原顺序排列的闭合组。

        Raises:
            KernelError: `context_compaction_invalid_history`，仍有调用没有配对结果。
        """
        if self._pending_call_ids:
            raise KernelError("context_compaction_invalid_history", "压缩来源存在未完成调用组")
        if self._current:
            self._groups.append(tuple(self._current))
        return tuple(self._groups)

    def _add_result(self, item: Item, call_id: UUID) -> None:
        """工具结果必须对应一个尚未配对的调用；最后一个结果到达时当前组闭合。

        Args:
            item: 工具结果Item。
            call_id: 结果对应的调用ID。

        Raises:
            KernelError: `context_compaction_invalid_history`，`call_id`不是尚未配对的调用
                （孤立结果或重复结果）。
        """
        if call_id not in self._pending_call_ids:
            raise KernelError("context_compaction_invalid_history", "结果缺少唯一前置调用")
        self._is_taking_results = True
        self._pending_call_ids.remove(call_id)
        self._current.append(item)
        if not self._pending_call_ids:
            self._groups.append(tuple(self._current))
            self._current = []
            self._is_taking_results = False

    def _add_user_message(self, item: Item) -> None:
        """用户消息先闭合之前的助手组，再单独成一组；之前不能有未配对结果的调用。

        Args:
            item: 用户消息Item。

        Raises:
            KernelError: `context_compaction_invalid_history`，之前还有未配对结果的调用。
        """
        if self._pending_call_ids:
            raise KernelError("context_compaction_invalid_history", "用户消息之前存在开放调用")
        if self._current:
            self._groups.append(tuple(self._current))
            self._current = []
        self._groups.append((item,))

    def _add_call(self, item: Item, call_id: UUID) -> None:
        """工具调用或目录拒绝加入当前组，并等待同一`call_id`的结果；调用ID在历史内唯一。

        Args:
            item: 工具调用或目录拒绝Item。
            call_id: 调用ID。

        Raises:
            KernelError: `context_compaction_invalid_history`，同一`call_id`在历史中出现过。
        """
        if call_id in self._seen_call_ids:
            raise KernelError("context_compaction_invalid_history", "工具调用身份重复")
        self._seen_call_ids.add(call_id)
        self._pending_call_ids.add(call_id)
        self._current.append(item)


def _current_users(thread: Thread, model_step: int) -> tuple[UUID, ...]:
    """返回当前Turn的全部用户消息ID：初始输入及其后的Steering（含宿主补发）都固定保留，不进摘要。

    Args:
        thread: 当前Thread，提供活跃Turn与Session事实。
        model_step: 要规划压缩的模型步骤。

    Returns:
        当前Turn已完成用户消息的Item ID，按顺序。

    Raises:
        KernelError: `context_compaction_unsafe_state`（见`_require_compactable_turn`）、
            `budget_exceeded`（Turn的模型步骤或已知Token预算已用完）或
            `context_compaction_invalid_history`（当前Turn没有已完成的用户消息）。
    """
    active = _require_compactable_turn(thread, model_step)
    if (
        active.model_steps >= active.budget.max_steps
        or active.usage.total_tokens >= active.budget.max_tokens
    ):
        raise KernelError("budget_exceeded", "压缩不能绕过Turn模型步骤或已知Token预算")
    users = [
        item.item_id
        for item in active.items
        if item.status == ItemStatus.COMPLETED
        and isinstance(item.content, TextContent)
        and item.content.kind == "user_message"
    ]
    if not users:
        raise KernelError("context_compaction_invalid_history", "当前Turn缺少用户消息")
    return tuple(users)


def _require_compactable_turn(thread: Thread, model_step: int) -> Turn:
    """返回可以为`model_step`规划压缩的活跃Turn。

    要求：Thread有活跃Turn且至少有一条事件；活跃Turn处于`PREPARING_CONTEXT`，`model_step`是它的下一
    模型步骤；其他Turn都已终结；整个Thread没有`STARTED`的Item、`running`的模型尝试或开放的
    Compaction。

    Args:
        thread: 当前Thread，提供活跃Turn与Session事实。
        model_step: 要规划压缩的模型步骤。

    Returns:
        活跃Turn。

    Raises:
        KernelError: `context_compaction_unsafe_state`，任一项不满足。
    """
    active = next((turn for turn in thread.turns if turn.turn_id == thread.active_turn_id), None)
    if (
        active is None
        or not _is_preparing_step(thread, active, model_step)
        or _has_unsettled_facts(thread, active)
    ):
        raise KernelError("context_compaction_unsafe_state", "压缩需要已结算、无开放Item的准备状态")
    return active


def _is_preparing_step(thread: Thread, active: Turn, model_step: int) -> bool:
    """Thread至少有一条事件，活跃Turn处于`PREPARING_CONTEXT`，且`model_step`是它的下一模型步骤。

    Args:
        thread: 当前Thread，提供活跃Turn与Session事实。
        active: 活跃Turn。
        model_step: 要规划压缩的模型步骤。

    Returns:
        满足条件时为True。
    """
    return (
        thread.sequence >= 1
        and active.status == TurnStatus.PREPARING_CONTEXT
        and model_step == active.model_steps + 1
    )


def _has_unsettled_facts(thread: Thread, active: Turn) -> bool:
    """除活跃Turn外是否有未终结的Turn，或Thread里是否有`STARTED`的Item、`running`的尝试、
    开放的压缩。

    Args:
        thread: 当前Thread，提供活跃Turn与Session事实。
        active: 活跃Turn。

    Returns:
        有任一未结算事实时为True。
    """
    return (
        any(turn.status not in TERMINAL_TURNS for turn in thread.turns if turn is not active)
        or any(item.status == ItemStatus.STARTED for turn in thread.turns for item in turn.items)
        or any(a.status == "running" for turn in thread.turns for a in turn.accounted_attempts)
        or any(c.status in COMPACTION_OPEN for turn in thread.turns for c in turn.compactions)
    )


def _summary_source(items: tuple[Item, ...]) -> str:
    """被覆盖Item的摘要来源文档：每种Item只取摘要需要的字段，并标明内容不可信、不授予权限。

    字段选择：文本消息取全部字段；工具调用只取`kind`、`call_id`、`tool`、`arguments`；目录拒绝
    只取`kind`、`call_id`、`reason`、`model_step`；工具结果只取`kind`、`call_id`、`outcome`、
    `output`、`error`、`diff_artifact`。其余字段不进入摘要请求：调用的`provider_call_id`、
    `tool_version`、`effect_class`、`requires_approval`、`tool_fingerprint`，结果的`action_id`与
    `patch`、`patch_batch`、`process`、`trusted_action`效果投影。

    Args:
        items: 被摘要替代的Item，按顺序。

    Returns:
        规范JSON格式的摘要来源文档。
    """
    documents = []
    # 逐个Item按类型取字段（字段清单见文档字符串）。
    for item in items:
        content = item.content
        if isinstance(content, TextContent):
            data = content.model_dump(mode="json")
        elif isinstance(content, ToolCallContent):
            data = content.model_dump(mode="json", include={"kind", "call_id", "tool", "arguments"})
        elif isinstance(content, ToolCallRejectionContent):
            data = content.model_dump(
                mode="json", include={"kind", "call_id", "reason", "model_step"}
            )
        else:
            assert isinstance(content, ToolResultContent)
            data = content.model_dump(
                mode="json",
                include={"kind", "call_id", "outcome", "output", "error", "diff_artifact"},
            )
        documents.append({"item_id": str(item.item_id), "content": data})
    # 封套标明内容是不可信历史、不授予任何权限。
    return _dump_canonical_json(
        {
            "schema": "harnessix.compaction-source/v1",
            "trust": "untrusted_history",
            "authority": "none",
            "items": documents,
        }
    )


def _fit_retained(
    policy: CompactionPolicy, retained_utf8_bytes: int, relaxed_target_limit_utf8_bytes: int | None
) -> CompactionPolicy:
    """固定项与近期完整组放不进目标时，在放宽上限内把目标放宽到恰好容纳它们；仍放不下则失败。

    公式：所需目标 = 初选保留大小 + 摘要预留。所需目标不超过原目标时策略不变；否则只有给出
    放宽上限且所需目标不超过它时，才把目标改为所需目标。放宽后可用预算（目标 − 摘要预留）
    正好等于保留量，规划不会再回填更早的组；放宽后的目标写入Plan并可重放。Agent Runtime传入的
    放宽上限是目标与触发点的中点（`agent.compaction_calibration.relaxed_target_limit_utf8_bytes`）。

    Args:
        policy: 已按优选预算调整过的压缩策略。
        retained_utf8_bytes: 初选组（近期组与含固定Item的组）的大小，单位是上下文估算器的
            UTF-8字节数（`utf8-bytes/v1`）。
        relaxed_target_limit_utf8_bytes: 目标允许放宽到的上限，单位同上；None表示不放宽。

    Returns:
        原策略，或目标改为所需目标的新策略（其余字段不变）。

    Raises:
        KernelError: `context_compaction_invalid_policy`，放宽上限不是整数（含布尔值）；
            `context_compaction_retained_overflow`，所需目标超过原目标且没有放宽上限或超过放宽上限。
    """
    if (
        relaxed_target_limit_utf8_bytes is not None
        and type(relaxed_target_limit_utf8_bytes) is not int
    ):
        raise KernelError("context_compaction_invalid_policy", "放宽目标上限必须是整数")
    needed = retained_utf8_bytes + policy.summary_reserve_tokens
    if needed <= policy.target_history_tokens:
        return policy
    if relaxed_target_limit_utf8_bytes is None or needed > relaxed_target_limit_utf8_bytes:
        raise KernelError("context_compaction_retained_overflow", "固定项和近期完整组超过保留预算")
    return CompactionPolicy.model_validate({**policy.model_dump(), "target_history_tokens": needed})


def _plan_steps(
    thread: Thread,
    model_step: int,
    view_policy: ToolResultViewPolicy,
    policy: CompactionPolicy,
    *,
    compaction_id: UUID,
    anchors: tuple[CompactionAnchor, ...] = (),
    preferred_history_utf8_bytes: int | None = None,
    relaxed_target_limit_utf8_bytes: int | None = None,
) -> Generator[None, None, PreparedCompaction]:
    """规划首个压缩窗口；不调用Provider、读取Artifact或修改Session。

    每个`yield None`是一个取消点：异步运行时在这里让出事件循环并检查取消，同步重放时直接继续。

    步骤：
    1. 复制并校验输入：优选历史预算、Tool Result视图策略、当前Turn的用户消息与固定锚点。
    2. 准备活动模型历史，确定固定Item：首条用户消息、当前Turn的全部用户消息与锚点Item。
    3. 把历史切成闭合组（`_closed_group_steps`），按UTF-8字节数统计每组大小。
    4. 初选：最近`retain_recent_groups`组加上含固定Item的组。按优选预算与放宽上限确定有效目标。
    5. 回填：可用预算 = 目标历史 − 摘要预留；从初选之前最近的组开始向更早回填，遇到第一个放不下的
       组就停止。
    6. 未选中的组由摘要替代；节省量 = 来源大小 − 保留大小 − 摘要预留，必须不小于
       `min_savings_tokens`。
    7. 生成摘要来源文档，大小不能超过`max_summary_input_tokens`；最后组装`CompactionPlan`。

    Args:
        thread: 当前Thread，提供活跃Turn与Session事实。
        model_step: 要规划压缩的模型步骤。
        view_policy: Tool Result视图策略。
        policy: 压缩策略；各预算单位是上下文估算器的Token（`utf8-bytes/v1`，1 Token = 1 个 UTF-8
            字节）。
        compaction_id: 新Compaction的ID。
        anchors: 必须保留的锚点Item，至多`_MAX_ANCHOR_COUNT`个。
        preferred_history_utf8_bytes: 优选的目标历史大小，单位是UTF-8字节数；None表示使用策略目标。
        relaxed_target_limit_utf8_bytes: 固定项放不进目标时允许放宽到的上限，单位是UTF-8字节数；
            None表示不放宽。

    Returns:
        生成器结束时返回规划结果（计划、模型历史、摘要来源与保留历史）；每次让出None作为取消点。

    Raises:
        KernelError: 各步骤的`context_compaction_*`错误或`budget_exceeded`；详见各辅助函数。
    """
    yield None
    # 1. 经JSON往返复制策略与锚点，调用方之后修改原对象不影响本次规划。
    policy = CompactionPolicy.model_validate_json(policy.model_dump_json())
    _require_preferred_history_utf8_bytes(preferred_history_utf8_bytes, policy)
    view_policy = ToolResultViewPolicy.model_validate_json(view_policy.model_dump_json())
    current_user_ids = _current_users(thread, model_step)
    anchors = _copy_anchors(anchors)
    # 2. 活动模型历史：有活动窗口时是“摘要 + 保留 + 原始增量”，否则是完整原始历史。
    prepared = prepare_active_model_history(thread, model_step, view_policy)
    pinned_ids = _pinned_item_ids(thread, prepared.history, current_user_ids, anchors)
    # 3～5. 切组、初选、确定有效目标与回填。
    groups = yield from _closed_group_steps(prepared.history)
    selection = yield from _select_groups_steps(
        groups, pinned_ids, policy, preferred_history_utf8_bytes, relaxed_target_limit_utf8_bytes
    )
    policy = selection.policy
    covered, retained = selection.covered, selection.retained
    # 6. 节省量检查。
    _require_progress(covered, selection.source_utf8_bytes, selection.retained_utf8_bytes, policy)
    yield None
    # 7. 摘要来源；summary_utf8_bytes是来源正文的UTF-8字节数，不截断。
    summary_source = _summary_source(covered)
    summary_utf8_bytes = len(summary_source.encode())
    if summary_utf8_bytes > policy.max_summary_input_tokens:
        raise KernelError(
            "context_compaction_source_overflow", "摘要来源超过有效输入预算，不截断重试"
        )
    assert thread.active_turn_id is not None
    plan = CompactionPlan(
        compaction_id=compaction_id,
        thread_id=thread.thread_id,
        turn_id=thread.active_turn_id,
        source_event_sequence=thread.sequence,
        model_step=model_step,
        policy=policy,
        tool_result_view_policy=view_policy,
        anchors=anchors,
        source_item_ids=tuple(item.item_id for item in prepared.history),
        covered_item_ids=tuple(item.item_id for item in covered),
        retained_item_ids=tuple(item.item_id for item in retained),
        pinned_item_ids=tuple(item.item_id for item in selection.pinned),
        source_history_sha256=prepared.inspection.source_history_sha256,
        model_history_sha256=prepared.inspection.view_history_sha256,
        decisions_sha256=prepared.inspection.decisions_sha256,
        summary_source_sha256=_hash_text_sha256(summary_source),
        retained_history_sha256=_hash_history_sha256(retained),
        # 计划里以`_tokens`结尾的三个持久字段沿用旧名（D1），存的是UTF-8字节数。
        source_history_tokens=selection.source_utf8_bytes,
        retained_history_tokens=selection.retained_utf8_bytes,
        summary_input_tokens=summary_utf8_bytes,
    )
    yield None
    return PreparedCompaction(plan, prepared, summary_source, retained)


@dataclass(frozen=True, slots=True)
class _GroupSelection:
    """闭合组的保留选择结果；大小都按历史文档的UTF-8字节数计。

    由`_select_groups_steps`创建，只在`_plan_steps`内使用。
    """

    # 按优选预算与放宽上限确定的有效策略，写入Plan。
    policy: CompactionPolicy
    # 由摘要替代的Item（未选中组里的Item），按原顺序排列。
    covered: tuple[Item, ...]
    # 保留的Item（初选与回填选中组里的Item），按原顺序排列；与`covered`无交且合起来是全部历史。
    retained: tuple[Item, ...]
    # 含固定Item的组里的全部Item，按原顺序排列；是`retained`的子集，写入Plan的`pinned_item_ids`。
    pinned: tuple[Item, ...]
    # 全部组的大小之和，单位是上下文估算器的UTF-8字节数（`utf8-bytes/v1`）。
    source_utf8_bytes: int
    # 保留组的大小之和（含回填），单位同上。
    retained_utf8_bytes: int


def _select_groups_steps(
    groups: tuple[tuple[Item, ...], ...],
    pinned_ids: set[UUID],
    policy: CompactionPolicy,
    preferred_history_utf8_bytes: int | None,
    relaxed_target_limit_utf8_bytes: int | None,
) -> Generator[None, None, _GroupSelection]:
    """选出保留的闭合组：初选近期组与含固定Item的组，确定有效目标，再向更早回填。

    1. 初选：下标不小于 tail = max(0, 组数 − `retain_recent_groups`) 的组，加上含固定Item的组。
    2. 有效目标：先按优选预算调整（`_apply_preferred_target`），再在放宽上限内容纳初选
       （`_fit_retained`）。
    3. 回填：可用预算 = 目标历史 − 摘要预留，按`_backfill_steps`向更早的组回填。

    Args:
        groups: 闭合组，按顺序。
        pinned_ids: 必须保留的Item ID。
        policy: 压缩策略。
        preferred_history_utf8_bytes: 优选的目标历史大小，单位是UTF-8字节数；None表示不调整。
        relaxed_target_limit_utf8_bytes: 放宽目标的上限，单位是UTF-8字节数；None表示不放宽。

    Returns:
        生成器结束时返回组选择结果；每次让出None作为取消点。

    Raises:
        KernelError: `context_compaction_retained_overflow`或`context_compaction_invalid_policy`，
            见`_apply_preferred_target`与`_fit_retained`。
    """
    # pinned_groups：含固定Item的组下标；sizes：每组历史文档的UTF-8字节数之和。
    pinned_groups = {
        index
        for index, group in enumerate(groups)
        if any(item.item_id in pinned_ids for item in group)
    }
    sizes = [sum(len(history_document(item).encode()) for item in group) for group in groups]
    # 1. 初选；tail是近期组的起始下标，组数不足`retain_recent_groups`时为0（全部保留）。
    tail = max(0, len(groups) - policy.retain_recent_groups)
    selected = set(range(tail, len(groups))) | pinned_groups
    retained_utf8_bytes = sum(sizes[index] for index in selected)
    # 2. 有效目标。
    policy = _apply_preferred_target(policy, preferred_history_utf8_bytes, retained_utf8_bytes)
    policy = _fit_retained(policy, retained_utf8_bytes, relaxed_target_limit_utf8_bytes)
    # 3. 回填；available是保留历史允许的最大大小，已扣除摘要预留。
    available = policy.target_history_tokens - policy.summary_reserve_tokens
    retained_utf8_bytes = yield from _backfill_steps(
        selected, sizes, tail, retained_utf8_bytes, available
    )
    return _GroupSelection(
        policy=policy,
        covered=_items_of_groups(groups, lambda index: index not in selected),
        retained=_items_of_groups(groups, lambda index: index in selected),
        pinned=_items_of_groups(groups, lambda index: index in pinned_groups),
        source_utf8_bytes=sum(sizes),
        retained_utf8_bytes=retained_utf8_bytes,
    )


def _require_preferred_history_utf8_bytes(
    preferred_history_utf8_bytes: int | None, policy: CompactionPolicy
) -> None:
    """优选历史预算为None，或是介于`_MIN_PREFERRED_HISTORY_UTF8_BYTES`与原目标之间的整数。

    Args:
        preferred_history_utf8_bytes: 优选的目标历史大小，单位是UTF-8字节数；None表示不使用。
        policy: 压缩策略。

    Raises:
        KernelError: `context_compaction_invalid_policy`，优选预算类型不对或超出边界。
    """
    if preferred_history_utf8_bytes is not None and (
        type(preferred_history_utf8_bytes) is not int
        or not _MIN_PREFERRED_HISTORY_UTF8_BYTES
        <= preferred_history_utf8_bytes
        <= policy.target_history_tokens
    ):
        raise KernelError("context_compaction_invalid_policy", "优选历史预算不属于原策略边界")


def _copy_anchors(anchors: tuple[CompactionAnchor, ...]) -> tuple[CompactionAnchor, ...]:
    """校验锚点数量与身份后返回独立副本：至多`_MAX_ANCHOR_COUNT`个，且Item ID两两不同。

    Args:
        anchors: 调用方给出的锚点。

    Returns:
        锚点的独立副本。

    Raises:
        KernelError: `context_compaction_anchor_mismatch`，锚点过多或身份重复。
    """
    if len(anchors) > _MAX_ANCHOR_COUNT or len({anchor.item_id for anchor in anchors}) != len(
        anchors
    ):
        raise KernelError("context_compaction_anchor_mismatch", "固定锚点超过上限或身份重复")
    return tuple(
        CompactionAnchor.model_validate_json(anchor.model_dump_json()) for anchor in anchors
    )


def _pinned_item_ids(
    thread: Thread,
    history: tuple[Item, ...],
    current_user_ids: tuple[UUID, ...],
    anchors: tuple[CompactionAnchor, ...],
) -> set[UUID]:
    """返回必须保留的Item ID：历史首条用户消息、当前Turn的全部用户消息与每个锚点Item。

    Args:
        thread: 当前Thread，提供活跃Turn与Session事实。
        history: 活动模型历史。
        current_user_ids: 当前Turn的用户消息ID。
        anchors: 锚点。

    Returns:
        必须保留的Item ID集合。

    Raises:
        KernelError: `context_compaction_invalid_history`（历史第一条不是用户消息）或
            `context_compaction_anchor_mismatch`（锚点Item不存在，或内容摘要与锚点记录不同）。
    """
    first = history[0]
    if not isinstance(first.content, TextContent) or first.content.kind != "user_message":
        raise KernelError("context_compaction_invalid_history", "历史缺少首条原用户消息")
    original = {item.item_id: item for item in history_items(thread)}
    # 现有Anthropic端口不接受assistant前缀；保留原消息而不伪造用户指令。
    pinned_ids = {first.item_id, *current_user_ids}
    for anchor in anchors:
        item = original.get(anchor.item_id)
        if item is None or _hash_text_sha256(history_document(item)) != anchor.source_sha256:
            raise KernelError(
                "context_compaction_anchor_mismatch", "固定锚点与原始Session事实不匹配"
            )
        pinned_ids.add(anchor.item_id)
    return pinned_ids


def _apply_preferred_target(
    policy: CompactionPolicy, preferred_history_utf8_bytes: int | None, retained_utf8_bytes: int
) -> CompactionPolicy:
    """有优选历史预算时把目标改为 max(优选预算, 初选大小 + 摘要预留)，且不超过原目标。

    Args:
        policy: 压缩策略。
        preferred_history_utf8_bytes: 优选的目标历史大小，单位是UTF-8字节数；None表示不调整。
        retained_utf8_bytes: 初选组的大小，单位是上下文估算器的UTF-8字节数（`utf8-bytes/v1`）。

    Returns:
        目标调整后的策略；没有优选预算时原样返回。

    Raises:
        KernelError: `context_compaction_retained_overflow`，初选加摘要预留已超过原目标。
    """
    if preferred_history_utf8_bytes is None:
        return policy
    # 均摊目标不能拆开近期工具组或删除用户锚点；最终有效目标进入原Plan并可重放。
    target = max(preferred_history_utf8_bytes, retained_utf8_bytes + policy.summary_reserve_tokens)
    if target > policy.target_history_tokens:
        raise KernelError("context_compaction_retained_overflow", "固定项和近期完整组超过保留预算")
    return CompactionPolicy.model_validate({**policy.model_dump(), "target_history_tokens": target})


def _backfill_steps(
    selected: set[int], sizes: list[int], tail: int, retained_utf8_bytes: int, available: int
) -> Generator[None, None, int]:
    """从下标`tail - 1`起向更早的组回填，直到第一个放不下的组；返回回填后的保留大小。

    回填的组下标加入`selected`（原地修改）。已经选中的组跳过；某组加入后保留大小会超过`available`时
    停止，更早的组即使放得下也不再回填。每检查一组前让出一次。

    Args:
        selected: 已选中的组下标，原地加入回填的组。
        sizes: 每组的大小，单位是上下文估算器的UTF-8字节数（`utf8-bytes/v1`）。
        tail: 近期组的起始下标。
        retained_utf8_bytes: 回填前的保留大小，单位同上。
        available: 可用预算（目标历史 − 摘要预留），单位同上。

    Returns:
        生成器结束时返回回填后的保留大小；每次让出None作为取消点。
    """
    for index in range(tail - 1, -1, -1):
        yield None
        if index in selected:
            continue
        if retained_utf8_bytes + sizes[index] > available:
            break
        selected.add(index)
        retained_utf8_bytes += sizes[index]
    return retained_utf8_bytes


def _items_of_groups(
    groups: tuple[tuple[Item, ...], ...], include: Callable[[int], bool]
) -> tuple[Item, ...]:
    """按原顺序展开`include(下标)`为真的那些组里的Item。

    Args:
        groups: 闭合组，按顺序。
        include: 按组下标判断是否展开的谓词。

    Returns:
        选中组里的Item，按原顺序。
    """
    return tuple(item for index, group in enumerate(groups) if include(index) for item in group)


def _require_progress(
    covered: tuple[Item, ...],
    source_utf8_bytes: int,
    retained_utf8_bytes: int,
    policy: CompactionPolicy,
) -> None:
    """要求有被替代的Item，且节省量 = 来源大小 − 保留大小 − 摘要预留 不小于`min_savings_tokens`。

    Args:
        covered: 被替代的Item。
        source_utf8_bytes: 来源大小，单位是UTF-8字节数。
        retained_utf8_bytes: 保留大小，单位是UTF-8字节数。
        policy: 有效压缩策略。

    Raises:
        KernelError: `context_compaction_no_progress`。
    """
    savings = source_utf8_bytes - retained_utf8_bytes - policy.summary_reserve_tokens
    if not covered or savings < policy.min_savings_tokens:
        raise KernelError("context_compaction_no_progress", "没有可压缩前缀或预留后不足最小缩减量")


def _validation_steps(
    thread: Thread,
    plan: CompactionPlan,
    summary: CompactionSummary,
) -> Generator[None, None, ValidatedCompaction]:
    """重新求证快照及预算并组装候选窗口；调用方仍须完成尝试绑定和Session CAS发布。

    步骤：
    1. 复制计划与摘要并按合同校验；摘要、Thread、活跃Turn与事件序号必须与计划记录的来源一致。
    2. 用计划自带的参数重新规划，结果必须与计划逐字相同。
    3. 把摘要投影成摘要Item：投影不能超过文本保护上限，Item ID不能与已有Item冲突，大小不能超过
       摘要预留。
    4. 候选窗口 = 首条保留Item、摘要Item、其余保留Item；候选大小 = 摘要Item大小 + 保留大小，必须
       不超过目标历史，且来源大小 − 候选大小 不小于`min_savings_tokens`。
    5. 候选窗口必须仍能切成闭合组。

    Args:
        thread: 当前Thread，提供活跃Turn与Session事实。
        plan: 规划时得到的计划。
        summary: 摘要模型返回的摘要。

    Returns:
        生成器结束时返回核对通过的候选窗口；每次让出None作为取消点。

    Raises:
        KernelError: `context_compaction_candidate_invalid`、`context_compaction_source_changed`、
            `context_compaction_summary_overflow`、`context_compaction_no_progress`、
            `context_compaction_invalid_history`，以及重新规划的错误。
    """
    yield None
    # 1. 复制并核对来源身份。
    plan, summary = _copy_plan_and_summary(plan, summary)
    _require_same_source(thread, plan, summary)
    prepared = yield from _plan_steps(
        thread,
        plan.model_step,
        plan.tool_result_view_policy,
        plan.policy,
        compaction_id=plan.compaction_id,
        anchors=plan.anchors,
    )
    # 2. 重算的计划必须与原计划逐字段相同，不信任计划自报的分区与计量。
    if prepared.plan != plan:
        raise KernelError("context_compaction_source_changed", "候选来源或选择证据发生变化")
    # 3. 摘要Item大小按完整投影（含低信任封套与转义）计算，而不只是摘要正文。
    summary_item = _project_summary_item(thread, summary)
    summary_utf8_bytes = len(history_document(summary_item).encode())
    if summary_utf8_bytes > plan.policy.summary_reserve_tokens:
        raise KernelError("context_compaction_summary_overflow", "摘要完整投影超过预留预算")
    # 4. 候选窗口与预算；candidate_history_utf8_bytes是候选窗口的估算大小（UTF-8字节）。
    history = (prepared.retained_history[0], summary_item, *prepared.retained_history[1:])
    candidate_history_utf8_bytes = summary_utf8_bytes + plan.retained_history_tokens
    if (
        candidate_history_utf8_bytes > plan.policy.target_history_tokens
        or plan.source_history_tokens - candidate_history_utf8_bytes
        < plan.policy.min_savings_tokens
    ):
        raise KernelError("context_compaction_no_progress", "候选窗口未达到目标预算和缩减量")
    # 5. 插入摘要Item后仍须能切成闭合组，保证不会拆开调用与结果。
    yield from _closed_group_steps(history)
    return ValidatedCompaction(
        plan=plan,
        summary=summary,
        history=history,
        history_sha256=_hash_history_sha256(history),
        history_utf8_bytes=candidate_history_utf8_bytes,
        summary_sha256=_hash_text_sha256(summary.text),
    )


def _copy_plan_and_summary(
    plan: CompactionPlan, summary: CompactionSummary
) -> tuple[CompactionPlan, CompactionSummary]:
    """按合同重新校验并复制计划与摘要，调用方之后的改动不影响核对结果。

    Args:
        plan: 压缩计划。
        summary: 摘要。

    Returns:
        (计划副本, 摘要副本)。

    Raises:
        KernelError: `context_compaction_candidate_invalid`，计划或摘要不符合合同。
    """
    try:
        return (
            CompactionPlan.model_validate_json(plan.model_dump_json()),
            CompactionSummary.model_validate_json(summary.model_dump_json()),
        )
    except ValueError:
        raise KernelError(
            "context_compaction_candidate_invalid", "压缩计划或摘要不符合契约"
        ) from None


def _require_same_source(thread: Thread, plan: CompactionPlan, summary: CompactionSummary) -> None:
    """摘要属于这份计划，且Thread、活跃Turn与事件序号仍是计划记录的来源快照。

    Args:
        thread: 当前Thread，提供活跃Turn与Session事实。
        plan: 压缩计划。
        summary: 摘要。

    Raises:
        KernelError: `context_compaction_source_changed`。
    """
    if (
        summary.compaction_id != plan.compaction_id
        or thread.thread_id != plan.thread_id
        or thread.active_turn_id != plan.turn_id
        or thread.sequence != plan.source_event_sequence
    ):
        raise KernelError("context_compaction_source_changed", "候选与来源快照身份不一致")


def _project_summary_item(thread: Thread, summary: CompactionSummary) -> Item:
    """把摘要投影成摘要Item；它的Item ID不能与Thread里任何已有Item相同。

    Args:
        thread: 当前Thread，提供活跃Turn与Session事实。
        summary: 摘要。

    Returns:
        摘要Item。

    Raises:
        KernelError: `context_compaction_summary_overflow`（投影超过文本保护上限）或
            `context_compaction_candidate_invalid`（Item ID冲突）。
    """
    try:
        summary_item = compaction_summary_item(summary)
    except ValueError:
        raise KernelError(
            "context_compaction_summary_overflow", "摘要完整投影超过文本保护上限"
        ) from None
    if any(summary_item.item_id == item.item_id for turn in thread.turns for item in turn.items):
        raise KernelError("context_compaction_candidate_invalid", "摘要投影身份与原Item冲突")
    return summary_item


def _collect[T](steps: Generator[None, None, T]) -> T:
    """同步跑完一个步骤生成器并返回它的结果；供Reducer重放使用，不检查取消。

    无论正常结束还是抛错，最后都关闭生成器。

    Args:
        steps: `_plan_steps`或`_validation_steps`返回的步骤生成器。

    Returns:
        生成器结束时的返回值。

    Raises:
        KernelError: 生成器内部抛出的错误，原样上抛。
    """
    try:
        while True:
            try:
                next(steps)
            except StopIteration as finished:
                return cast(T, finished.value)
    finally:
        steps.close()


async def _iterate[T](steps: Generator[None, None, T], cancel: CancelToken) -> T:
    """逐步运行步骤生成器，每步之前检查取消并让出事件循环。

    无论正常结束、抛错还是被取消，最后都关闭生成器。

    Args:
        steps: `_plan_steps`或`_validation_steps`返回的步骤生成器。
        cancel: 当前Turn的取消令牌。

    Returns:
        生成器结束时的返回值。

    Raises:
        KernelError: 生成器内部抛出的错误，原样上抛。
        TurnCancelled: 取消令牌在某一步之前已触发。
    """
    try:
        while True:
            await _checkpoint(cancel)
            try:
                next(steps)
            except StopIteration as finished:
                return cast(T, finished.value)
    finally:
        steps.close()


def replay_compaction_plan(thread: Thread, plan: CompactionPlan) -> PreparedCompaction:
    """在Reducer里同步重算计划：用计划自带的参数重新规划，结果必须与计划逐字相同。

    重算不传优选预算与放宽上限：计划里的`policy`已经是放宽或调整后的有效策略，按它重算得到
    同样的分区。

    Args:
        thread: 写入计划事件之前的Thread状态，即计划的来源快照。
        plan: 账本中记录的压缩计划。

    Returns:
        重算得到的规划结果，其`plan`与传入的计划相同。

    Raises:
        KernelError: `context_compaction_source_changed`，重算结果与计划不同；以及规划本身的错误
            （见`plan_compaction`）。
    """
    prepared = _collect(
        _plan_steps(
            thread,
            plan.model_step,
            plan.tool_result_view_policy,
            plan.policy,
            compaction_id=plan.compaction_id,
            anchors=plan.anchors,
        )
    )
    if prepared.plan != plan:
        raise KernelError("context_compaction_source_changed", "压缩计划与原快照重算不一致")
    return prepared


def replay_compaction_candidate(
    thread: Thread,
    plan: CompactionPlan,
    summary: CompactionSummary,
) -> ValidatedCompaction:
    """在Reducer里同步核对摘要候选并返回候选窗口；规则与错误同`validate_compaction`。

    Args:
        thread: 计划的来源快照（事件序号必须等于计划的`source_event_sequence`）。
        plan: 账本中记录的压缩计划。
        summary: 账本中记录的摘要。

    Returns:
        核对通过的候选窗口。

    Raises:
        KernelError: 同`validate_compaction`。
    """
    return _collect(_validation_steps(thread, plan, summary))


async def plan_compaction(
    thread: Thread,
    model_step: int,
    view_policy: ToolResultViewPolicy,
    policy: CompactionPolicy,
    cancel: CancelToken,
    *,
    compaction_id: UUID,
    anchors: tuple[CompactionAnchor, ...] = (),
    preferred_history_utf8_bytes: int | None = None,
    relaxed_target_limit_utf8_bytes: int | None = None,
) -> PreparedCompaction:
    """可取消纯规划；可选紧凑目标不突破原上限及完整组保留边界。

    给出`relaxed_target_limit_utf8_bytes`时，固定项与近期完整组超过目标的情况下，目标可放宽到恰好
    容纳它们，但不超过该上限；超过上限仍以context_compaction_retained_overflow失败。
    算法步骤见`_plan_steps`；必须同时满足：
    保留大小 + 摘要预留 ≤ 有效目标；来源大小 − 保留大小 − 摘要预留 ≥ `min_savings_tokens`；
    摘要来源字节数 ≤ `max_summary_input_tokens`。不调用Provider、不读取Artifact、不写Session。

    Args:
        thread: 当前Thread快照；活跃Turn必须处于准备Context状态且没有未结算的事实。
        model_step: 要规划压缩的模型步骤，必须等于活跃Turn已用步骤数 + 1。
        view_policy: Tool Result视图策略，写入计划供重放使用。
        policy: 压缩策略；各预算单位是上下文估算器的Token（`utf8-bytes/v1`，1 Token = 1 个
            UTF-8 字节）。
        cancel: 当前Turn的取消令牌；每一步之前检查。
        compaction_id: 新Compaction的ID，写入计划。
        anchors: 宿主固定的锚点，至多64个，Item ID互不相同；锚点所在的整个闭合组被保留。
        preferred_history_utf8_bytes: 优选的紧凑目标，单位是UTF-8字节数，介于512与原目标之间；
            None表示使用原目标。
        relaxed_target_limit_utf8_bytes: 目标允许放宽到的上限，单位同上；None表示不放宽。

    Returns:
        规划结果：计划、活动模型历史、摘要来源正文与保留历史。

    Raises:
        KernelError: `context_compaction_unsafe_state`，Thread不在可压缩的准备状态；
            `budget_exceeded`，Turn的步骤或Token预算已耗尽；`context_compaction_invalid_policy`、
            `context_compaction_anchor_mismatch`、`context_compaction_invalid_history`，参数、锚点或
            历史不合规；`context_compaction_retained_overflow`，必须保留的部分放不进目标；
            `context_compaction_no_progress`，没有可压缩前缀或省不下最小缩减量；
            `context_compaction_source_overflow`，摘要来源超过输入预算；以及准备模型历史的错误。
        TurnCancelled: 规划期间被取消。
    """
    return await _iterate(
        _plan_steps(
            thread,
            model_step,
            view_policy,
            policy,
            compaction_id=compaction_id,
            anchors=anchors,
            preferred_history_utf8_bytes=preferred_history_utf8_bytes,
            relaxed_target_limit_utf8_bytes=relaxed_target_limit_utf8_bytes,
        ),
        cancel,
    )


async def validate_compaction(
    thread: Thread,
    plan: CompactionPlan,
    summary: CompactionSummary,
    cancel: CancelToken,
) -> ValidatedCompaction:
    """可取消地核对摘要候选，返回候选窗口；候选尚未计费结算，也尚未发布。

    重新规划必须得出同一计划；摘要的完整投影不超过预留；候选窗口不超过目标且达到最小缩减量。
    算法步骤见`_validation_steps`。

    Args:
        thread: 当前Thread；身份、活跃Turn与事件序号必须仍是计划的来源快照。
        plan: 规划时得到的计划。
        summary: 摘要Provider返回的低信任摘要，`compaction_id`必须与计划相同。
        cancel: 当前Turn的取消令牌；每一步之前检查。

    Returns:
        核对通过的候选窗口。

    Raises:
        KernelError: `context_compaction_candidate_invalid`，计划或摘要不符合合同，或摘要身份与已有
            Item冲突；`context_compaction_source_changed`，来源快照或选择已变化；
            `context_compaction_summary_overflow`，摘要超过预留；`context_compaction_no_progress`，
            候选未达到目标或缩减量；以及重新规划的错误。
        TurnCancelled: 核对期间被取消。
    """
    return await _iterate(_validation_steps(thread, plan, summary), cancel)
