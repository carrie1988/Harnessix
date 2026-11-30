"""Artifact manifest与Session权威引用的一致性校验。"""

from __future__ import annotations

from uuid import UUID

import aiosqlite

from harnessix.artifacts.action_output_store import validate_action_output_reference
from harnessix.artifacts.action_review_store import validate_action_review_reference
from harnessix.artifacts.contracts import ArtifactRef
from harnessix.domain.errors import KernelError
from harnessix.thread.models import ItemStatus, Thread, ToolResultContent, Turn
from harnessix.thread.reducer import get_turn

# 当前写入的Artifact行`purpose`取值：只读工具结果、Trusted Action的审阅材料与输出。迁移里的
# CHECK约束还允许已删除功能的`batch_plan`、`batch_effect`、`process_output`（迁移文件冻结，不能
# 修改）；这些行只由首个公开版本之前的版本写入，由启动前的旧数据检查拒绝（ADR 0200）。仍被读到时，
# 带来源认证的Store先在`ArtifactPublicationGuard.require_proof`报`artifact_publication_unproven`
# （Seal的用途不接受这些取值），其余情况在这里按`artifact_corrupt`拒绝。
_PURPOSES = frozenset({"tool_result", "action_review", "action_output"})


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
        return _validate_tool_result_reference(row, turn, ref)
    except KernelError as error:
        if error.code == "artifact_unreferenced":
            raise
        raise KernelError("artifact_corrupt", "Artifact manifest 或结果引用不一致") from None
    except (ValueError, StopIteration):
        raise KernelError("artifact_corrupt", "Artifact manifest 或结果引用不一致") from None


def _validate_tool_result_reference(
    row: aiosqlite.Row, turn: Turn, ref: ArtifactRef
) -> ArtifactRef:
    """证明只读工具结果Artifact被引用：同一调用恰有一个已完成且成功的结果，其`artifact`字段等于该Manifest。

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
        or not isinstance(results[0].output, dict)
        or results[0].output.get("artifact") != ref.model_dump(mode="json")
    ):
        raise ValueError("缺少结果引用")
    return ref
