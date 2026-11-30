"""只读结果随存档提交的事件批次：带存档引用，或按原因不带存档（ADR 0163、0174）。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from uuid import UUID

from pydantic import JsonValue

from harnessix.artifacts.contracts import ARTIFACT_OMISSIONS, ARTIFACT_OMITTED_KEY, ArtifactRef
from harnessix.domain.errors import KernelError
from harnessix.domain.ids import new_id
from harnessix.thread.models import (
    EventDraft,
    ItemFinished,
    ItemStarted,
    ItemStatus,
    ToolResultContent,
)

# 一次追加的事件草稿：同一个结果Item的开始与完成两条事件。
type ResultBatch = tuple[EventDraft, ...]
# Session提供的冻结函数：把事件草稿规范化为可直接追加的批次。
type BatchFreezer = Callable[[Sequence[EventDraft]], ResultBatch]


def result_batches(
    freeze: BatchFreezer,
    turn_id: UUID,
    result: ToolResultContent,
    ref: ArtifactRef,
    max_output_chars: int,
) -> tuple[ResultBatch, dict[str, ResultBatch]]:
    """带存档引用的结果，以及每种不保存原因下照常提交的结果；都在事务前核对输出上限。

    结果输出被包装为`{"preview": 原输出, "artifact": 引用}`，或以`artifact_omitted`代替`artifact`。
    三种结果都事先构造，发布事务内只需按存档结果选用，不再做可能失败的检查。

    Args:
        freeze: Session的批次冻结函数。
        turn_id: 结果所属的Turn。
        result: 只读调用的原结果（带有界预览）。
        ref: 本次存档的Manifest。
        max_output_chars: 包装后结果JSON允许的最大Unicode字符数。

    Returns:
        (带引用的批次, 未存档原因到批次的映射)，映射的键是`storage_full`与`protection_limit`。

    Raises:
        KernelError: `tool_output_too_large`，任一种包装后的结果超过`max_output_chars`。
    """

    def batch(archive: dict[str, JsonValue]) -> ResultBatch:
        """把存档字段并入结果输出，生成结果Item的开始与完成两条事件。

        Args:
            archive: `{"artifact": 引用}`或`{"artifact_omitted": 原因}`。

        Returns:
            冻结后的事件批次；Item ID每次新生成。

        Raises:
            KernelError: `tool_output_too_large`，包装后的结果JSON超过`max_output_chars`。
        """
        content = result.model_copy(update={"output": {"preview": result.output, **archive}})
        if len(content.model_dump_json()) > max_output_chars:
            raise KernelError("tool_output_too_large", "Artifact 引用与预览超过 Kernel 上限")
        item_id = new_id()
        started = ItemStarted(item_id=item_id, content=content)
        finished = ItemFinished(item_id=item_id, content=content, status=ItemStatus.COMPLETED)
        return freeze(
            (
                EventDraft(turn_id=turn_id, payload=started),
                EventDraft(turn_id=turn_id, payload=finished),
            )
        )

    omitted = {reason: batch({ARTIFACT_OMITTED_KEY: reason}) for reason in ARTIFACT_OMISSIONS}
    return batch({"artifact": ref.model_dump(mode="json")}), omitted
