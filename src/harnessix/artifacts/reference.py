"""Artifact manifest与Session权威引用的一致性校验。"""

from __future__ import annotations

from uuid import UUID

import aiosqlite

from harnessix.artifacts.action_output_store import validate_action_output_reference
from harnessix.artifacts.action_review_store import validate_action_review_reference
from harnessix.artifacts.contracts import ArtifactRef
from harnessix.domain.errors import KernelError
from harnessix.thread.models import (
    Item,
    ItemStatus,
    PatchBatchApprovalRequestContent,
    ProcessApprovalRequestContent,
    Thread,
    ToolResultContent,
    Turn,
)
from harnessix.thread.reducer import get_turn

# Artifact行`purpose`列的全部合法取值。
_PURPOSES = frozenset(
    {
        "tool_result",
        "batch_plan",
        "batch_effect",
        "process_output",
        "action_review",
        "action_output",
    }
)


def validate_artifact_reference(row: aiosqlite.Row, thread: Thread) -> ArtifactRef:
    """解析manifest并按用途证明其由同一Session项目引用。

    Args:
        row: Artifact行（`ARTIFACT_READ_SELECT`的列）。
        thread: 该行所属Thread在同一事务内读到的投影。

    Returns:
        行内的Manifest。

    Raises:
        KernelError: `artifact_unreferenced`——Action的Review或输出已经入库，但Session里还没有
            引用它的审批或结果；`artifact_corrupt`——其余任何不一致。
    """

    try:
        # 先核对Manifest与行的索引列一致、用途合法，再按用途分派到各自的引用证明。
        ref = ArtifactRef.model_validate_json(row["manifest_json"])
        if (
            str(ref.artifact_id) != row["artifact_id"]
            or ref.size_bytes != row["size_bytes"]
            or ref.expires_at.isoformat() != row["expires_at"]
            or row["purpose"] not in _PURPOSES
        ):
            raise ValueError("Artifact索引或用途不匹配")
        turn = get_turn(thread, UUID(row["turn_id"]))
        purpose = row["purpose"]
        if purpose == "action_review":
            return validate_action_review_reference(row, turn, ref)
        if purpose == "action_output":
            return validate_action_output_reference(row, thread, turn, ref)
        if purpose == "process_output":
            return _validate_process_reference(row, turn, ref)
        if purpose != "tool_result":
            return _validate_batch_reference(row, turn, ref)
        return _validate_tool_result_reference(row, turn, ref)
    except KernelError as error:
        if error.code == "artifact_unreferenced":
            raise
        raise KernelError("artifact_corrupt", "Artifact manifest 或结果引用不一致") from None
    except (ValueError, StopIteration):
        raise KernelError("artifact_corrupt", "Artifact manifest 或结果引用不一致") from None


def _validate_process_reference(
    row: aiosqlite.Row,
    turn: Turn,
    ref: ArtifactRef,
) -> ArtifactRef:
    """证明Process输出Artifact被同一调用的Process结果引用，且结果绑定的是已批准的计划。

    同一调用必须恰好有一个已完成的Process结果和一个已完成的Process审批请求；结果的`artifact`
    字段等于该Manifest，结果里的动作身份与两个指纹等于审批计划里的值。只用于历史`process_output`。

    Args:
        row: 存档行，提供`call_id`。
        turn: 存档行所属的Turn。
        ref: 行内的Manifest。

    Returns:
        通过核对的`ref`。

    Raises:
        ValueError: 结果或审批请求不是恰好一个，或任一字段不相符。
    """
    results = _list_completed_process_results(turn, row)
    requests = _list_completed_process_requests(turn, row)
    if len(results) != 1 or len(requests) != 1:
        raise ValueError("Process输出引用数量不匹配")
    if not _is_process_result_bound_to_plan(results[0], requests[0], ref):
        raise ValueError("Process输出引用不匹配")
    return ref


def _list_completed_process_results(turn: Turn, row: aiosqlite.Row) -> list[ToolResultContent]:
    """列出Turn里属于该行调用、已完成且带Process信息的Tool Result。

    Args:
        turn: 存档行所属的Turn。
        row: 存档行，提供`call_id`。

    Returns:
        按Turn内顺序排列的结果；没有时为空列表。
    """
    return [
        item.content
        for item in turn.items
        if isinstance(item.content, ToolResultContent)
        and item.status == ItemStatus.COMPLETED
        and str(item.content.call_id) == row["call_id"]
        and item.content.process is not None
    ]


def _list_completed_process_requests(
    turn: Turn, row: aiosqlite.Row
) -> list[ProcessApprovalRequestContent]:
    """列出Turn里属于该行调用、已完成的Process审批请求。

    Args:
        turn: 存档行所属的Turn。
        row: 存档行，提供`call_id`。

    Returns:
        按Turn内顺序排列的审批请求；没有时为空列表。
    """
    return [
        item.content
        for item in turn.items
        if isinstance(item.content, ProcessApprovalRequestContent)
        and item.status == ItemStatus.COMPLETED
        and str(item.content.call_id) == row["call_id"]
    ]


def _is_process_result_bound_to_plan(
    result: ToolResultContent, request: ProcessApprovalRequestContent, ref: ArtifactRef
) -> bool:
    """判断Process结果是否引用`ref`，且动作身份、动作指纹与计划指纹都等于审批计划里的值。

    Args:
        result: 该调用唯一的Process结果。
        request: 该调用唯一的Process审批请求。
        ref: 存档的Manifest。

    Returns:
        全部条件成立时为True。
    """
    return (
        isinstance(result.output, dict)
        and result.output.get("artifact") == ref.model_dump(mode="json")
        and result.process is not None
        and result.action_id == request.plan.action_id
        and result.process.action_id == request.plan.action_id
        and result.process.action_fingerprint == request.plan.action_fingerprint
        and result.process.plan_fingerprint == request.plan.approval_fingerprint
    )


def _validate_batch_reference(row: aiosqlite.Row, turn: Turn, ref: ArtifactRef) -> ArtifactRef:
    """证明差异Artifact被同一调用引用，且存档行的Workspace作用域等于补丁批次审批计划里的作用域。

    `batch_plan`由补丁批次的审批请求引用，`batch_effect`由已完成的补丁批次结果引用；引用者必须
    恰好一个，且它记录的差异Artifact等于该Manifest。

    Args:
        row: 存档行，提供`call_id`、`purpose`与`workspace_scope`。
        turn: 存档行所属的Turn。
        ref: 行内的Manifest。

    Returns:
        通过核对的`ref`。

    Raises:
        ValueError: 引用者不是恰好一个、记录的Manifest不同，或Workspace作用域不同。
        StopIteration: 同一调用没有补丁批次审批请求。
    """
    candidates = [_pick_diff_reference_holder(item, row) for item in turn.items]
    holders = [holder for holder in candidates if holder is not None]
    if len(holders) != 1 or holders[0].diff_artifact != ref:
        raise ValueError("差异引用不匹配")
    request = next(
        item.content
        for item in turn.items
        if isinstance(item.content, PatchBatchApprovalRequestContent)
        and str(item.content.call_id) == row["call_id"]
    )
    if request.plan.backend.manifest.workspace_scope != row["workspace_scope"]:
        raise ValueError("差异工作区错绑")
    return ref


def _pick_diff_reference_holder(
    item: Item, row: aiosqlite.Row
) -> PatchBatchApprovalRequestContent | ToolResultContent | None:
    """若Item属于该行调用且按行的用途应当引用差异Artifact，则返回Item的内容，否则返回None。

    用途为`batch_plan`时只接受补丁批次的审批请求；其余用途（`batch_effect`）只接受已完成且带
    补丁批次的Tool Result。

    Args:
        item: Turn里的一个Item。
        row: 存档行，提供`call_id`与`purpose`。

    Returns:
        符合条件的审批请求或结果；不符合时为None。
    """
    content = item.content
    if row["purpose"] == "batch_plan":
        if not isinstance(content, PatchBatchApprovalRequestContent):
            return None
    elif not (
        isinstance(content, ToolResultContent)
        and item.status == ItemStatus.COMPLETED
        and content.patch_batch is not None
    ):
        return None
    return content if str(content.call_id) == row["call_id"] else None


def _validate_tool_result_reference(
    row: aiosqlite.Row, turn: Turn, ref: ArtifactRef
) -> ArtifactRef:
    """证明只读工具结果Artifact被引用：同一调用恰有一个已完成且成功的结果，其`artifact`字段等于该Manifest。

    结果还不能带Process信息：Process结果的存档走`process_output`或`action_output`用途。

    Args:
        row: 存档行，提供`call_id`。
        turn: 存档行所属的Turn。
        ref: 行内的Manifest。

    Returns:
        通过核对的`ref`。

    Raises:
        ValueError: 不满足上述条件。
    """
    results = [
        item.content
        for item in turn.items
        if isinstance(item.content, ToolResultContent)
        and str(item.content.call_id) == row["call_id"]
        and item.status == ItemStatus.COMPLETED
    ]
    if (
        len(results) != 1
        or results[0].outcome != "succeeded"
        or results[0].process is not None
        or not isinstance(results[0].output, dict)
        or results[0].output.get("artifact") != ref.model_dump(mode="json")
    ):
        raise ValueError("缺少结果引用")
    return ref
