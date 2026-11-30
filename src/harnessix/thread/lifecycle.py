"""Thread Fork快照的构造与核对，以及Thread投影的规范摘要。

`prepare_fork_snapshot`从来源Thread冻结一段只读模型历史，连同每个Tool Result的模型视图决定与
Artifact所有者；`validate_fork_snapshot`在写入子Thread前从来源重新求得快照并要求逐字相同，所以
快照只能由来源Session事实确定性地得出。

不负责：分配子Thread身份、写入ThreadForked事件（`agent.runtime`、`session`），也不核对引用的
Artifact是否仍然存在（由调用方用返回的模型历史核对）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from harnessix.context.compaction_window import active_model_history_source
from harnessix.context.tool_result_contracts import ToolResultViewDecision, ToolResultViewPolicy
from harnessix.context.tool_result_view import (
    PreparedModelHistory,
    history_items,
    prepare_model_history_items,
)
from harnessix.domain.errors import KernelError
from harnessix.thread.models import (
    TERMINAL_TURNS,
    ForkArtifactOwner,
    Item,
    Thread,
    ThreadForkSnapshot,
    ThreadForkSnapshotRecord,
    ThreadForkSnapshotV2,
    ToolResultContent,
)


@dataclass(frozen=True, slots=True)
class PreparedForkSnapshot:
    """`prepare_fork_snapshot`的结果。

    Attributes:
        snapshot: 待写入ThreadForked事件的快照。
        model_history: 构造快照时得到的模型历史视图，调用方据此核对引用的Artifact；来源历史为空时
            为None。
    """

    snapshot: ThreadForkSnapshotRecord
    model_history: PreparedModelHistory | None


def thread_sha256(thread: Thread) -> str:
    """计算Thread投影的规范JSON摘要；Fork快照用它确认来源Thread在快照之后没有变化。

    Args:
        thread: 要摘要的Thread投影，按`model_dump(mode="json")`转成JSON值。

    Returns:
        规范JSON（键排序、紧凑分隔、保留非ASCII）UTF-8字节的SHA-256，64位小写十六进制。

    Raises:
        KernelError: `thread_fork_invalid`，Thread不能规范化为有限值UTF-8 JSON。
    """
    return hashlib.sha256(_canonical(thread.model_dump(mode="json"))).hexdigest()


def _canonical(value: object) -> bytes:
    """把JSON值编码为规范JSON的UTF-8字节：键排序、紧凑分隔、保留非ASCII、拒绝NaN与无穷。

    Args:
        value: 要编码的JSON值。

    Returns:
        规范JSON的UTF-8字节；同一值总是得到同一字节串。

    Raises:
        KernelError: `thread_fork_invalid`，值含NaN、无穷、不能序列化的对象，或不能编码为UTF-8
            （例如含孤立代理字符）。
    """
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    except (TypeError, ValueError, UnicodeError):
        raise KernelError("thread_fork_invalid", "Fork来源不能规范化为有限值UTF-8 JSON") from None


def _history_sha256(items: tuple[Item, ...]) -> str:
    """计算一段模型历史的摘要：各Item的JSON组成的数组的规范JSON的SHA-256。

    Args:
        items: 按顺序排列的历史Item；空元组也有确定的摘要。

    Returns:
        64位小写十六进制的SHA-256摘要。

    Raises:
        KernelError: `thread_fork_invalid`，历史不能规范化为有限值UTF-8 JSON。
    """
    return hashlib.sha256(_canonical([item.model_dump(mode="json") for item in items])).hexdigest()


def _source_history(thread: Thread, through_turn_id: UUID | None) -> tuple[Item, ...]:
    """Fork边界之前的来源模型历史。

    through_turn_id为空时取最后一个Turn，没有Turn时取继承的快照历史。边界是最后一个Turn时沿用活动
    Compaction窗口的历史；更早的边界取截至该Turn的原始历史（不套用之后才发布的窗口）。

    Args:
        thread: Fork来源Thread。
        through_turn_id: Fork边界Turn；None表示最后一个Turn。

    Returns:
        边界之前的来源模型历史；没有任何Turn与快照时为空元组。

    Raises:
        KernelError: `thread_busy`，有活跃Turn或边界Turn未终结；`thread_archived`；
            `turn_not_found`，边界Turn不存在。
    """
    # 1. 来源必须空闲且未归档：活跃Turn的历史还在变化，归档Thread不再提供历史。
    if thread.active_turn_id is not None:
        raise KernelError("thread_busy", "活跃Turn结束前不能Fork Thread")
    if thread.archive is not None:
        raise KernelError("thread_archived", "归档Thread不能作为Fork来源")
    # 2. 未指定边界时取最后一个Turn；没有Turn时整段继承历史就是来源历史。
    if through_turn_id is None:
        if not thread.turns:
            return thread.fork_snapshot.items if thread.fork_snapshot is not None else ()
        through_turn_id = thread.turns[-1].turn_id
    # 3. 定位边界Turn：不在本Thread里时只能是继承快照的边界；边界Turn必须已终结。
    index = next(
        (index for index, turn in enumerate(thread.turns) if turn.turn_id == through_turn_id),
        None,
    )
    if index is None:
        return _inherited_history_through(thread, through_turn_id)
    if thread.turns[index].status not in TERMINAL_TURNS:
        raise KernelError("thread_busy", "Fork边界Turn尚未终结")
    # 4. 边界是最后一个Turn时沿用活动Compaction窗口；更早的边界取截至该Turn的原始历史。
    if index == len(thread.turns) - 1:
        return active_model_history_source(thread)
    return _raw_history_through(thread, index)


def _inherited_history_through(thread: Thread, through_turn_id: UUID) -> tuple[Item, ...]:
    """边界Turn不在本Thread里时，只能是继承快照的边界Turn，返回快照历史。

    Args:
        thread: Fork来源Thread。
        through_turn_id: Fork边界Turn。

    Returns:
        继承快照的历史。

    Raises:
        KernelError: `turn_not_found`，边界Turn既不在本Thread里，也不是继承快照的边界。
    """
    inherited = thread.fork_snapshot
    if inherited is not None and through_turn_id == inherited.through_turn_id:
        return inherited.items
    raise KernelError("turn_not_found", "Fork边界Turn不存在")


def _raw_history_through(thread: Thread, index: int) -> tuple[Item, ...]:
    """截至第`index`个Turn（含）的原始模型历史，不套用之后才发布的Compaction窗口。

    Args:
        thread: Fork来源Thread。
        index: 边界Turn在`thread.turns`里的下标。

    Returns:
        截至该Turn的原始模型历史。
    """
    prefix = thread.model_copy(
        update={
            "turns": thread.turns[: index + 1],
            "compaction_windows": (),
            "active_compaction_window_id": None,
        },
        deep=True,
    )
    return history_items(prefix)


def _existing_decisions(thread: Thread) -> dict[UUID, ToolResultViewDecision]:
    """收集来源Thread已冻结的全部模型视图决定（含Fork继承的），按Item ID索引。

    Args:
        thread: Fork来源Thread。

    Returns:
        Tool Result的Item ID到其视图决定的映射。

    Raises:
        KernelError: `thread_fork_invalid`，同一Item ID出现多个视图决定。
    """
    decisions = [
        *(thread.fork_snapshot.tool_result_view_decisions if thread.fork_snapshot else ()),
        *(decision for turn in thread.turns for decision in turn.tool_result_view_decisions),
    ]
    by_item = {decision.item_id: decision for decision in decisions}
    if len(by_item) != len(decisions):
        raise KernelError("thread_fork_invalid", "Fork来源模型视图决定身份重复")
    return by_item


def _ordered_decisions(
    thread: Thread,
    source: tuple[Item, ...],
    created: tuple[ToolResultViewDecision, ...],
) -> tuple[ToolResultViewDecision, ...]:
    """按来源历史中Tool Result的顺序给出各自的视图决定：已有的沿用，缺的取本次新建的。

    Args:
        thread: Fork来源Thread，提供已冻结的决定。
        source: Fork边界之前的来源模型历史。
        created: 本次准备模型历史时新建的视图决定。

    Returns:
        与`source`里Tool Result一一对应、顺序相同的视图决定。

    Raises:
        KernelError: `thread_fork_invalid`，有Tool Result既没有已冻结的决定也没有新建的决定，
            或已冻结的决定ID重复。
    """
    by_item = _existing_decisions(thread) | {decision.item_id: decision for decision in created}
    result_ids = [item.item_id for item in source if isinstance(item.content, ToolResultContent)]
    try:
        return tuple(by_item[item_id] for item_id in result_ids)
    except KeyError:
        raise KernelError("thread_fork_invalid", "Fork来源Tool Result缺少冻结模型视图") from None


def _owner_by_artifact(thread: Thread) -> dict[UUID, UUID]:
    """读出来源Thread从更早的Fork继承的Artifact所有者。

    Args:
        thread: Fork来源Thread。

    Returns:
        Artifact ID到所有者Thread ID的映射；来源不是Fork得到的Thread时为空字典。
    """
    if thread.fork_snapshot is None:
        return {}
    return {
        owner.artifact_id: owner.owner_thread_id for owner in thread.fork_snapshot.artifact_owners
    }


def _artifact_owners(
    thread: Thread, prepared: PreparedModelHistory
) -> tuple[ForkArtifactOwner, ...]:
    """确定视图引用的每个Artifact的历史所有者：继承来的沿用原所有者，其余属于来源Thread。

    每个引用的所有者按以下顺序取第一个非空值：引用自带的`owner_thread_id`、来源继承快照里记录的
    所有者、来源Thread自己。

    Args:
        thread: Fork来源Thread。
        prepared: 构造快照时得到的模型历史视图，提供视图引用的Artifact。

    Returns:
        每个Artifact一条所有者记录，按第一次被引用的顺序排列。

    Raises:
        KernelError: `thread_fork_invalid`，同一Artifact被判出两个不同的所有者。
    """
    inherited = _owner_by_artifact(thread)
    found: dict[UUID, UUID] = {}
    for reference in prepared.references:
        artifact_id = reference.binding.artifact.artifact_id
        owner = reference.owner_thread_id or inherited.get(artifact_id) or thread.thread_id
        if artifact_id in found and found[artifact_id] != owner:
            raise KernelError("thread_fork_invalid", "同一Artifact出现多个历史所有者")
        found[artifact_id] = owner
    return tuple(
        ForkArtifactOwner(artifact_id=artifact_id, owner_thread_id=owner)
        for artifact_id, owner in found.items()
    )


def prepare_fork_snapshot(
    thread: Thread,
    *,
    request_id: str,
    through_turn_id: UUID | None,
    policy: ToolResultViewPolicy,
    spec_version: Literal["harnessix.thread-fork/v1", "harnessix.thread-fork/v2"] = (
        "harnessix.thread-fork/v2"
    ),
) -> PreparedForkSnapshot:
    """从来源Thread构造截至through_turn_id的Fork快照。

    快照冻结来源历史、每个Tool Result的模型视图决定（已有的沿用，缺的按policy新建）与Artifact
    所有者，并记录来源Thread与历史的摘要；边界是最后一个Turn时同时记下活动Compaction窗口。同一来源
    与参数总是得出同一快照，`validate_fork_snapshot`依赖这一点。

    流程：
    1. 按`spec_version`选快照合同，用`_source_history`取边界之前的来源历史（边界检查失败即抛错）。
    2. 确定写入快照的边界Turn。
    3. 来源历史为空时，直接返回不含Item的快照，模型历史视图为None。
    4. 否则准备模型视图、补齐视图决定与Artifact所有者，组装快照；合同校验失败时抛出
       `pydantic.ValidationError`。

    Args:
        thread: 来源Thread，不能有活跃Turn，也不能已归档。
        request_id: Fork请求ID，原样写入快照。
        through_turn_id: 历史边界Turn；None表示最后一个Turn。
        policy: Tool Result模型视图策略。
        spec_version: 快照格式；v1不能继承目录拒绝历史。

    Returns:
        快照及构造它时的模型历史视图。

    Raises:
        KernelError: `thread_busy`、`thread_archived`、`turn_not_found`（见边界选择）；
            `thread_fork_invalid`，来源不能规范化或缺少冻结视图；以及模型历史准备的`context_*`错误。
        pydantic.ValidationError: 快照不满足合同，例如v1遇到目录拒绝历史或历史超过8 MiB。
    """
    # 1. 按格式版本选快照合同，并取出边界之前的来源历史。
    snapshot_type = (
        ThreadForkSnapshot if spec_version == "harnessix.thread-fork/v1" else ThreadForkSnapshotV2
    )
    source = _source_history(thread, through_turn_id)
    # 2. 写入快照的边界Turn：请求未指定时取最后一个Turn；没有Turn时沿用继承快照的边界，
    #    继承快照也没有边界时为None。
    effective_turn_id = through_turn_id
    if effective_turn_id is None:
        if thread.turns:
            effective_turn_id = thread.turns[-1].turn_id
        elif thread.fork_snapshot is not None:
            effective_turn_id = thread.fork_snapshot.through_turn_id
    # 3. 来源历史为空：快照不含Item，来源历史与视图历史的摘要都是空历史的摘要。
    if not source:
        digest = _history_sha256(())
        snapshot = snapshot_type(
            request_id=request_id,
            source_thread_id=thread.thread_id,
            source_sequence=thread.sequence,
            through_turn_id=effective_turn_id,
            source_compaction_window_id=None,
            source_thread_sha256=thread_sha256(thread),
            source_history_sha256=digest,
            view_history_sha256=digest,
            tool_result_view_policy=policy,
        )
        return PreparedForkSnapshot(snapshot=snapshot, model_history=None)
    # 4. 准备来源历史的模型视图，为缺少视图决定的Tool Result按`policy`新建决定，再组装快照；
    #    边界是最后一个Turn时同时记下活动Compaction窗口。
    prepared = prepare_model_history_items(thread, source, 1, policy)
    decisions = _ordered_decisions(thread, source, prepared.new_decisions)
    snapshot = snapshot_type(
        request_id=request_id,
        source_thread_id=thread.thread_id,
        source_sequence=thread.sequence,
        through_turn_id=effective_turn_id,
        source_compaction_window_id=(
            thread.active_compaction_window_id
            if thread.turns and effective_turn_id == thread.turns[-1].turn_id
            else None
        ),
        source_thread_sha256=thread_sha256(thread),
        source_history_sha256=_history_sha256(source),
        view_history_sha256=prepared.inspection.view_history_sha256,
        tool_result_view_policy=policy,
        items=source,
        tool_result_view_decisions=decisions,
        artifact_owners=_artifact_owners(thread, prepared),
    )
    return PreparedForkSnapshot(snapshot=snapshot, model_history=prepared)


def validate_fork_snapshot(
    source: Thread, snapshot: ThreadForkSnapshotRecord
) -> PreparedModelHistory | None:
    """核对Fork快照能由来源Thread的当前状态确定性重建，返回重建时的模型历史视图。

    流程：
    1. 快照记录的来源Thread ID、序号与Thread摘要必须都等于来源的当前值，否则来源已变化。
    2. 用快照里的`request_id`、边界Turn、视图策略与格式版本重新调用`prepare_fork_snapshot`。
    3. 重建结果必须与快照逐字段相等。

    Args:
        source: Fork来源Thread的当前投影。
        snapshot: 待写入ThreadForked事件的快照。

    Returns:
        重建快照时得到的模型历史视图，调用方据此核对引用的Artifact；来源历史为空时为None。

    Raises:
        KernelError: `sequence_conflict`，来源Thread在快照之后有变化；`thread_fork_invalid`，快照
            与重建结果不同；以及`prepare_fork_snapshot`的其他错误。
        pydantic.ValidationError: 重建的快照不满足合同（见`prepare_fork_snapshot`）。
    """
    # 1. 来源的身份、序号与摘要必须与快照记录的相同。
    if (
        snapshot.source_thread_id != source.thread_id
        or snapshot.source_sequence != source.sequence
        or snapshot.source_thread_sha256 != thread_sha256(source)
    ):
        raise KernelError("sequence_conflict", "Fork来源Thread已变化")
    # 2. 用快照记录的参数重建快照，3. 并要求与原快照逐字段相等。
    expected = prepare_fork_snapshot(
        source,
        request_id=snapshot.request_id,
        through_turn_id=snapshot.through_turn_id,
        policy=snapshot.tool_result_view_policy,
        spec_version=snapshot.spec_version,
    )
    if expected.snapshot != snapshot:
        raise KernelError("thread_fork_invalid", "Fork快照不能由来源Thread确定性重建")
    return expected.model_history
